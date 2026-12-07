"""
Asyncio client for one BTS82 controller: listener, status cache, serialized control and
history delivery.

    async with Client(host=..., controller_host=..., history=sink) as client:
        await client.wait_ready()
        test = await client.start(recipe, address)

The controller connects to us. One exchange runs at a time; a write whose reply does not
arrive is never retried: the connection is closed and the caller gets OperationUncertain.
History is acknowledged only after the application's `HistorySink` committed it; the client
keeps no measurement data of its own.
"""

import asyncio
import ipaddress
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import datetime
from types import MappingProxyType
from uuid import uuid4

from . import messages as msg
from .alarms import alarm_info, overloaded_energy
from .controller import ControllerInfo, UnitInfo
from .errors import ConnectionLost, OperationRejected, OperationUncertain, ProtocolError, StateError
from .history import HistorySink, StartedTest
from .measurements import readings
from .profiles import derive_profiles
from .models import (
    ChannelAddress,
    ChannelProfile,
    ChannelState,
    ChannelStatus,
    Control,
    StatusSnapshot,
    StepType,
    bounded_integer,
)
from .protocol import CONTROLLER_UNIT, Extended, Frame, FrameReader, Short, channel_mask
from .recipe import Recipe
from .session import ACKNOWLEDGED_UNHANDLED, Session
from .steps import split_records

logger = logging.getLogger(__name__)
wire_logger = logging.getLogger("neware8.wire")
wire_logger.setLevel(logging.WARNING)
wire_logger.addHandler(logging.NullHandler())
wire_logger.propagate = False

REPLY_TIMEOUT = 20  # seconds for any controller reply
CONFIRM_TIMEOUT = 20  # seconds for a control's effect to show in the status
SAME_UNIT = -1  # _exchange: the reply must come from the request's unit

# Controls: command and the state each requires before / shows after.
CONTROLS = {
    Control.STOP: (Short.STOP, False),
    Control.CONTINUE: (Short.CONTINUE, False),
    Control.CLEAR_FLAG: (Extended.RESET_CHANNEL, True),
    Control.JUMP: (Short.JUMP, False),
}
# The manufacturer client's WorkType.AllowContinue: Continue resumes a test in these states.
CONTINUABLE = {
    ChannelState.STOPPED,
    ChannelState.PROTECTED,
    ChannelState.PAUSED,
    ChannelState.BEEP,
    ChannelState.RESERVED_PAUSE,
}
CLEARABLE_STATES = frozenset(
    {
        ChannelState.STOPPED,
        ChannelState.PROTECTED,
        ChannelState.PAUSED,
        ChannelState.BEEP,
        ChannelState.WAIT_TIMEOUT,
        ChannelState.RESERVED_PAUSE,
    }
)
"""The states Clear Flag ends a test in (WorkType.AllowClearFlag); never a finished channel."""
FINISHED_STATES = frozenset({ChannelState.FINISHED, ChannelState.FINISHED_PROTECTED})
"""The states a test has ended in; a start applies to both (WorkType.AllowStart), so a test that
ended on a protection (finish_protect) leaves the channel startable, like a plain finish."""


class Client:
    """One controller per listener; use separate clients for other controllers.

    `history` receives every history batch and must store it durably before the client
    acknowledges it (see `neware8.history.HistorySink`). Channel profiles (physical ID,
    ratings, current scale) come from the controller's metadata (`neware8.profiles`);
    `profiles` override them for channels whose site map or ratings differ.
    """

    def __init__(
        self,
        *,
        host: str,
        controller_host: str,
        history: HistorySink,
        port: int = 8001,
        profiles: tuple[ChannelProfile, ...] = (),
        upload_interval_raw: int = 5,
        missed_upload_intervals: float = 3,
        receive_timeout_s: float = 60,
    ) -> None:
        ipaddress.ip_address(host)
        ipaddress.ip_address(controller_host)
        bounded_integer("port", port, 65535)
        bounded_integer("upload_interval_raw", upload_interval_raw, 255, 1)
        if len({p.address for p in profiles}) != len(profiles) or len(
            {p.physical_id for p in profiles}
        ) != len(profiles):
            raise ValueError("configured channel addresses and physical IDs must be unique")
        for name, value in (
            ("missed_upload_intervals", missed_upload_intervals),
            ("receive_timeout_s", receive_timeout_s),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive")
        self.host, self.controller_host, self.port = host, controller_host, port
        self.upload_interval_raw = upload_interval_raw
        self.missed_upload_intervals = missed_upload_intervals
        # The controller sends a heartbeat about every 17 s; like the manufacturer server we
        # drop a silent connection so that the controller's reconnect is not refused.
        self.receive_timeout_s = receive_timeout_s
        self.history = history
        self._configured = {p.address: p for p in profiles}
        self._profiles: dict[ChannelAddress, ChannelProfile] = dict(self._configured)

        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._peer_task: asyncio.Task[None] | None = None
        self._session = Session()
        self._bound = False  # controller identity verified and accepted by the sink
        self._closed = False
        self._error: BaseException | None = None
        self._ready = asyncio.Event()
        self._discovered = asyncio.Event()
        self._operation = asyncio.Lock()  # one exchange-driven operation at a time
        self._pending: tuple[tuple[bool, int, bool], int | None, asyncio.Future[Frame]] | None = (
            None
        )
        self._on_reply: Callable[[Frame], Awaitable[None]] | None = None
        self._warned: set[tuple[bool, int, bool]] = set()

        self._statuses: dict[ChannelAddress, ChannelStatus] = {}
        self._records: dict[ChannelAddress, msg.StatusRecord] = {}
        self._snapshot = StatusSnapshot(0, time.time_ns(), False, ())
        self._updated = asyncio.Condition()

        self._tests: dict[ChannelAddress, StartedTest] = {}  # started by this client
        self._charge_ranges: dict[ChannelAddress, int | None] = {}  # of tests started here
        self._starting: set[ChannelAddress] = set()  # start in progress
        self._awaiting: dict[ChannelAddress, StartedTest] = {}  # started, not yet observed
        self._confirming: set[ChannelAddress] = set()  # controls sent, effect not yet observed
        self._resume_token: int | None = None
        self._resume_acknowledged = False
        self._resume_strict = True  # explicit resume: only the requested batch is accepted
        self._resume_first: asyncio.Future[None] | None = None
        self._history_next: int | None = None  # expected position of the next batch

    # ------------------------------------------------------------------ #
    # Properties and waiting
    # ------------------------------------------------------------------ #
    @property
    def connected(self) -> bool:
        return self._bound and self._writer is not None and not self._writer.is_closing()

    @property
    def error(self) -> BaseException | None:
        return self._error

    @property
    def snapshot(self) -> StatusSnapshot:
        """The current immutable snapshot, without copying its channel records."""
        return self._snapshot

    @property
    def statuses(self) -> Mapping[ChannelAddress, ChannelStatus]:
        return MappingProxyType(dict(self._statuses))

    @property
    def channels(self) -> tuple[ChannelAddress, ...]:
        """Main channels listed in the controller's metadata."""
        return tuple(sorted(ChannelAddress(*key) for key in self._session.channels))

    @property
    def profiles(self) -> Mapping[ChannelAddress, ChannelProfile]:
        """Profiles of the advertised channels and configured overrides.

        Derived from the latest controller metadata; empty until the first discovery.
        """
        return MappingProxyType(self._profiles)

    def profile(self, address: ChannelAddress) -> ChannelProfile:
        """The profile used to compile and start programs on a channel."""
        profile = self._profiles.get(address)
        if profile is None:
            raise StateError(
                f"channel {address.unit}-{address.channel} has no profile: it is not in the "
                "controller metadata with usable ratings, and none is configured"
            )
        if sum(p.physical_id == profile.physical_id for p in self._profiles.values()) > 1:
            raise StateError(
                f"physical ID {profile.physical_id} of channel {address.unit}-{address.channel} "
                "is shared with another channel; configure distinct physical IDs"
            )
        return profile

    @property
    def maximum_status_age(self) -> float:
        return self.upload_interval_raw * self.missed_upload_intervals

    @property
    def listening_port(self) -> int:
        if self._server is None or not self._server.sockets:
            raise StateError("listener is not running")
        return int(self._server.sockets[0].getsockname()[1])

    async def wait_ready(self, timeout: float = 30) -> None:
        await asyncio.wait_for(self._ready.wait(), timeout)
        if not self.connected:
            raise ConnectionLost(
                "controller initialization failed or connection ended"
            ) from self._error

    async def wait_snapshot(
        self, *, after_revision: int = 0, timeout: float = 20
    ) -> StatusSnapshot:
        """Wait for a newer snapshot, coalescing updates for slow consumers."""
        bounded_integer("after_revision", after_revision, 2**63 - 1)
        async with asyncio.timeout(timeout), self._updated:
            while self._snapshot.revision <= after_revision:
                if self._closed:
                    raise ConnectionLost("client is closed")
                await self._updated.wait()
            return self._snapshot

    async def wait_status(
        self, address: ChannelAddress, *, after_ns: int = 0, timeout: float = 20
    ) -> ChannelStatus:
        async with asyncio.timeout(timeout), self._updated:
            while True:
                status = self._statuses.get(address)
                if status is not None and status.received_at_ns > after_ns:
                    return status
                if self._writer is None or self._writer.is_closing():
                    raise ConnectionLost("controller is disconnected")
                await self._updated.wait()

    async def _notify(self) -> None:
        async with self._updated:
            self._updated.notify_all()

    def _publish_snapshot(self) -> None:
        self._snapshot = StatusSnapshot(
            self._snapshot.revision + 1,
            time.time_ns(),
            self.connected,
            tuple(self._statuses[address] for address in sorted(self._statuses)),
        )

    # ------------------------------------------------------------------ #
    # Connection
    # ------------------------------------------------------------------ #
    async def __aenter__(self) -> "Client":
        await self.listen()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def listen(self) -> None:
        if self._closed or self._server is not None:
            raise StateError("client is closed or already listening")
        self._server = await asyncio.start_server(self._accept, self.host, self.port)
        logger.info(
            "Native listener started host=%s port=%d controller=%s",
            self.host,
            self.listening_port,
            self.controller_host,
        )

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        if self._closed or peer[0] != self.controller_host or self._writer is not None:
            logger.warning(
                "Controller connection rejected peer=%s closed=%s session_active=%s "
                "expected_host=%s",
                peer,
                self._closed,
                self._writer is not None,
                self.controller_host,
            )
            writer.close()
            return
        logger.info("Controller connected peer=%s", peer)
        self._writer = writer
        self._session = Session()
        self._statuses.clear()
        self._records.clear()
        self._ready.clear()
        self._discovered.clear()
        self._bound = False
        self._error = None
        self._history_next = None
        self._publish_snapshot()
        self._peer_task = asyncio.create_task(self._serve(reader, writer))

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks = (asyncio.create_task(self._read(reader)), asyncio.create_task(self._initialize()))
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._error = error
            logger.exception("Controller session failed controller=%s", self.controller_host)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self._pending is not None and not self._pending[2].done():
                self._pending[2].set_exception(ConnectionLost("controller disconnected"))
            if self._resume_first is not None and not self._resume_first.done():
                self._resume_first.set_exception(
                    ConnectionLost("controller disconnected during history recovery")
                )
            logger.info("Controller disconnected controller=%s", self.controller_host)
            self._bound = False
            self._publish_snapshot()
            self._ready.set()
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            if self._writer is writer:
                self._writer = None
            await self._notify()

    def _adopt_profiles(self, info: msg.DeviceInfo) -> None:
        derived, problems = derive_profiles(info)
        for problem in problems:
            logger.warning("No profile from controller metadata: %s", problem)
        for address, configured in self._configured.items():
            advertised = derived.get(address)
            if advertised is not None and advertised != configured:
                logger.warning(
                    "Configured profile differs from controller metadata channel=%s "
                    "configured=%s advertised=%s",
                    address,
                    configured,
                    advertised,
                )
        self._profiles = derived | self._configured
        logger.info(
            "Channel profiles channels=%d derived=%d configured=%d",
            len(info.main_channels()),
            len(derived),
            len(self._configured),
        )

    async def _initialize(self) -> None:
        """After metadata: read the controller GUID, let the sink accept it, resend history."""
        await asyncio.wait_for(self._discovered.wait(), 30)
        async with self._operation:
            reply = await self._exchange(
                self._session.request(Extended.GET_CONTROLLER_SERIAL, extended=True),
                write=False,
                reply_unit=None,
            )
            serial = msg.ControllerSerial.from_payload(self._payload(reply))
            await self.history.bind(serial.guid)
            self._bound = True
            logger.info(
                "Controller ready controller=%s serial=%s channels=%d",
                self.controller_host,
                serial.serial_number,
                len(self.channels),
            )
            for status in tuple(self._statuses.values()):
                self._reconcile(status)
            self._ready.set()
            self._publish_snapshot()
            await self._notify()
        await self._recover_history()

    async def _recover_history(self) -> None:
        """After (re)connecting, resend history from the sink's checkpoint, as the manufacturer
        server does.

        The controller resumes after the last batch it *sent*; batches in flight when the
        connection dropped are skipped unless the host asks for them (observed).
        """
        checkpoint = await self.history.checkpoint()
        if checkpoint is None:
            return
        async with self._operation:
            if not self.connected:
                return
            logger.info(
                "History recovery controller=%s checkpoint=%#x", self.controller_host, checkpoint
            )
            try:
                await self._resend(checkpoint, strict=False)
            except OperationRejected as error:
                logger.warning(
                    "History recovery rejected controller=%s: %s", self.controller_host, error
                )

    async def close(self) -> None:
        """Close local resources. This does not stop any controller measurement."""
        if self._closed:
            return
        self._closed = True
        if self._server is not None:
            self._server.close()
        # The session goes before `wait_closed`, which (from Python 3.12) waits for the controller's connection to close.
        if self._peer_task is not None:
            self._peer_task.cancel()
            await asyncio.gather(self._peer_task, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
        self._bound = False
        self._publish_snapshot()
        await self._notify()

    # ------------------------------------------------------------------ #
    # Frames in and out
    # ------------------------------------------------------------------ #
    async def _send(self, frame: Frame) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise ConnectionLost("controller is not connected")
        raw = frame.to_bytes()
        if wire_logger.isEnabledFor(logging.DEBUG):
            wire_logger.debug("tx %s %s", self.controller_host, raw.hex())
        logger.debug("tx %s", frame)
        writer.write(raw)
        await writer.drain()

    async def _read(self, reader: asyncio.StreamReader) -> None:
        stream = FrameReader()
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(65536), self.receive_timeout_s)
            except TimeoutError:
                raise ConnectionLost(
                    f"nothing received from the controller for {self.receive_timeout_s:g} s"
                ) from None
            if not chunk:
                break
            for frame in stream.feed(chunk):
                await self._receive(frame)
        stream.finish()
        raise ConnectionLost("controller closed the TCP connection")

    async def _receive(self, frame: Frame) -> None:
        if wire_logger.isEnabledFor(logging.DEBUG):
            wire_logger.debug("rx %s %s", self.controller_host, frame.to_bytes().hex())
        for reply in self._session.receive(frame):
            await self._send(reply)
        if self._session.info is not None and not self._discovered.is_set():
            self._adopt_profiles(self._session.info)
            self._discovered.set()
        if frame.reply:
            await self._receive_reply(frame)
        elif frame.key == (True, Extended.HISTORY, False):
            await self._receive_history(frame)
        elif frame.key == (True, Extended.STATUS, False):
            await self._receive_status(frame)
        elif (
            frame.extended,
            frame.command,
        ) in ACKNOWLEDGED_UNHANDLED and frame.key not in self._warned:
            self._warned.add(frame.key)
            logger.warning(
                "Unacknowledged controller upload %s; the manufacturer host replies "
                "to it but this library does not",
                frame.name,
            )
        await self._notify()

    async def _receive_reply(self, frame: Frame) -> None:
        pending = self._pending
        if pending is None or frame.key != pending[0] or pending[2].done():
            raise ProtocolError(f"unsolicited or duplicate reply: {frame}")
        if pending[1] is not None and frame.unit != pending[1]:
            raise ProtocolError(f"reply from unit {frame.unit}, expected {pending[1]}: {frame}")
        try:
            if self._on_reply is not None:
                await self._on_reply(frame)
        except Exception as error:  # fail the exchange, not the connection's reader
            pending[2].set_exception(error)
            return
        pending[2].set_result(frame)

    async def _exchange(
        self,
        request: Frame,
        *,
        write: bool = True,
        reply_unit: int | None = SAME_UNIT,
        on_reply: Callable[[Frame], Awaitable[None]] | None = None,
    ) -> Frame:
        """Send one request and wait for its reply.

        `reply_unit` None accepts a reply from any unit. `on_reply` runs before the reply is
        delivered, while no other frame is processed.
        """
        if self._pending is not None:
            raise StateError("another exchange is pending")
        future: asyncio.Future[Frame] = asyncio.get_running_loop().create_future()
        expected_unit = request.unit if reply_unit == SAME_UNIT else reply_unit
        self._pending = (request.extended, request.command, True), expected_unit, future
        self._on_reply = on_reply
        try:
            await self._send(request)
            return await asyncio.wait_for(future, REPLY_TIMEOUT)
        except BaseException as error:
            logger.warning(
                "Exchange failed controller=%s request=%s outcome=%s error=%s",
                self.controller_host,
                request.name,
                "uncertain" if write else "read_failed",
                type(error).__name__,
                exc_info=not isinstance(error, asyncio.CancelledError),
            )
            self._disconnect()
            if isinstance(error, asyncio.CancelledError):
                raise
            if write:
                raise OperationUncertain(
                    "write outcome is uncertain; no automatic retry"
                ) from error
            raise ConnectionLost("read-only exchange failed") from error
        finally:
            if not future.done():
                future.cancel()
            self._pending = None
            self._on_reply = None

    def _disconnect(self) -> None:
        if self._writer is not None:
            self._writer.close()

    @staticmethod
    def _payload(reply: Frame, size: int | None = None) -> bytes:
        if reply.result:
            raise OperationRejected(f"controller rejected {reply.name}: result {reply.result}")
        if size is not None and len(reply.payload) != size:
            raise ProtocolError(f"{reply.name}: expected {size} bytes, got {len(reply.payload)}")
        return reply.payload

    # ------------------------------------------------------------------ #
    # Status and history uploads
    # ------------------------------------------------------------------ #
    async def _receive_status(self, frame: Frame) -> None:
        upload = msg.StatusUpload.from_payload(frame.payload)
        for record in upload.records:
            if record.aux:
                continue
            address = ChannelAddress(frame.unit, record.channel)
            profile = self._profiles.get(address)
            charge_range = self._charge_ranges.get(
                address, profile.charge_range_raw if profile is not None else None
            )
            values = readings(record, charge_range, overloaded_energy(record.alarm_code))
            status = ChannelStatus(
                address,
                record.test_id,
                values.state,
                record.work_type,
                record.step_type,
                record.step_id,
                record.cycle,
                record.alarm_code,
                values.voltage_v,
                values.current_a,
                values.temperature_c,
                values.total_elapsed_s,
                values.step_elapsed_s,
                time.time_ns(),
                time.monotonic(),
                record.raw,
            )
            previous = self._statuses.get(address)
            if previous is None or (previous.state, previous.test_id, previous.alarm_code) != (
                status.state,
                status.test_id,
                status.alarm_code,
            ):
                logger.log(
                    logging.WARNING if status.alarm_code else logging.INFO,
                    "Channel status changed channel=%s test_id=%d state=%s alarm=%d",
                    address,
                    status.test_id,
                    status.state,
                    status.alarm_code,
                )
            self._statuses[address] = status
            self._records[address] = record
            if self._bound:
                self._reconcile(status)
        self._publish_snapshot()

    async def _receive_history(self, frame: Frame) -> None:
        """Let the sink commit the batch durably, then ACK. Batches before binding are not ACKed."""
        batch = msg.HistoryBatch.from_payload(frame.payload)
        if not self._bound:
            return  # not ACKed: the controller resends it later
        if self._resume_token is not None:
            if not self._resume_acknowledged:
                return  # sent before the controller moved to the resend position
            if batch.token != self._resume_token:
                if self._resume_strict:
                    return
                # Simulator: an expired position restarts from the oldest retained history.
                logger.error(
                    "History resend started at %#x instead of %#x controller=%s; the "
                    "controller no longer holds the requested position, records in between "
                    "may be lost",
                    batch.token,
                    self._resume_token,
                    self.controller_host,
                )
        await self.history.commit(batch)
        await self._send(frame.answer(msg.HistoryBatch.ack_payload(batch.token), unit=0))
        self._track_position(batch)
        if self._resume_token is not None:
            self._resume_token = None
            if self._resume_first is not None and not self._resume_first.done():
                self._resume_first.set_result(None)

    def _track_position(self, batch: msg.HistoryBatch) -> None:
        """Log history the controller skipped within this session (observability only)."""
        expected = self._history_next
        skipped = None if expected is None else msg.history_gap(expected, batch.token)
        if skipped is not None and skipped < 0:
            return  # an earlier batch again: retransmission or replay
        self._history_next = batch.end_token
        if expected is None:
            return
        if skipped is None:
            logger.info(
                "History position moved from %#x to %#x controller=%s",
                expected,
                batch.token,
                self.controller_host,
            )
        elif skipped:
            logger.warning(
                "History gap of %d records between %#x and %#x controller=%s",
                skipped,
                expected,
                batch.token,
                self.controller_host,
            )

    def _reconcile(self, status: ChannelStatus) -> None:
        """Confirm a start once the channel reports its new TestID after the start completed."""
        awaiting = self._awaiting.get(status.address)
        if awaiting is None or status.test_id != awaiting.test_id:
            return
        if status.address in self._starting:
            # Armed by Start but not yet confirmed: the channel still reports its idle state
            # with the new TestID, which says nothing about the test. Frames are handled in
            # arrival order, so every status sent before the controller confirmed is handled
            # while still starting.
            return
        del self._awaiting[status.address]

    # ------------------------------------------------------------------ #
    # Preconditions
    # ------------------------------------------------------------------ #
    def _latest(self, address: ChannelAddress) -> ChannelStatus:
        if not self.connected:
            raise ConnectionLost("no ready controller session")
        status = self._statuses.get(address)
        if status is None:
            raise StateError("channel has not reported in this controller session")
        return status

    def _fresh(self, address: ChannelAddress) -> ChannelStatus:
        status = self._latest(address)
        if status.age_s > self.maximum_status_age:
            raise StateError(
                f"channel has missed {self.missed_upload_intervals:g} upload intervals"
            )
        return status

    def check_start(self, address: ChannelAddress) -> None:
        """Check start preconditions without sending anything."""
        profile = self.profile(address)
        if profile.address in self._awaiting:
            raise StateError("channel start is awaiting status confirmation")
        if profile.address in self._confirming:
            raise StateError("a control of this channel is awaiting status confirmation")
        if any(p.physical_id == profile.physical_id for p in self._awaiting.values()):
            raise StateError("physical channel is reserved by a start awaiting confirmation")
        if profile.address not in self.channels:
            raise StateError("channel is not in the controller's channel metadata")
        if self._fresh(profile.address).state not in FINISHED_STATES:
            raise StateError("start requires a finished channel")
        # The start sequence addresses only the target channels, and the manufacturer client's
        # `WorkType.AllowStart` looks only at the target (code-derived), so the state, alarm or
        # status age of other channels does not matter: only that no active test already uses
        # the target's physical channel.
        for address, other in self._statuses.items():
            if address == profile.address or other.state in FINISHED_STATES:
                continue
            test = self._tests.get(address)
            configured = self._profiles.get(address)
            physical = (
                test.physical_id
                if test is not None and test.test_id == other.test_id
                else configured.physical_id
                if configured is not None
                else None
            )
            if physical is None:
                raise StateError("physical mapping of another active channel is not known")
            if physical == profile.physical_id:
                raise StateError("physical channel is already assigned to another active run")

    def _check_idle(self) -> None:
        """All discovered channels freshly observed finished.

        A finished channel keeps reporting the alarm its test ended on, and nothing clears it
        short of a new test, so a retained alarm code does not count against the channel.
        """
        self._check_bound()
        if self._awaiting or self._confirming:
            raise StateError("channel starts or controls are awaiting status confirmation")
        if not self.channels:
            raise StateError("complete channel discovery is required")
        for address in self.channels:
            if self._fresh(address).state not in FINISHED_STATES:
                raise StateError("all discovered channels must be finished")

    def _check_bound(self) -> None:
        if not self.connected:
            raise ConnectionLost("no ready controller session")
        if self._error is not None:
            raise StateError("resolve the session error before controller operations")

    # ------------------------------------------------------------------ #
    # Starting tests
    # ------------------------------------------------------------------ #
    async def start(
        self,
        recipe: Recipe,
        address: ChannelAddress,
        *,
        on_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> StartedTest:
        """Start one channel. See start_many."""
        (test,) = await self.start_many(recipe, (address,), on_attempt=on_attempt)
        return test

    async def start_many(
        self,
        recipe: Recipe,
        addresses: tuple[ChannelAddress, ...],
        *,
        on_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[StartedTest, ...]:
        """Start channels of one unit with one identical program.

        Sequence (all replies checked before the next step): channel map, aux init, program
        download, per-test protections, global protections, Start (arms channels and assigns
        TestIDs), StartConfirm (starts them). The assigned TestIDs reach the history sink in
        the Start reply, before any of their history can arrive, and are returned in input
        order; confirming the running state from status uploads is the caller's
        responsibility. `on_attempt` runs once, after the readiness checks and before the
        first write, for durable application bookkeeping; it must not call this client.
        Each channel's program is compiled with `profile(address)`.
        """
        profiles = tuple(self.profile(address) for address in addresses)
        if not profiles or len({p.address for p in profiles}) != len(profiles):
            raise ValueError("batch requires distinct channel addresses")
        if len({p.address.unit for p in profiles}) != 1:
            raise ValueError("a masked start requires channels in the same unit")
        if len({p.physical_id for p in profiles}) != len(profiles):
            raise StateError("batch channels must have distinct physical mappings")
        programs = await asyncio.gather(*(asyncio.to_thread(recipe.compile, p) for p in profiles))
        if any(program.native != programs[0].native for program in programs[1:]):
            raise ValueError("masked starts require identical compiled programs")

        def check() -> None:
            for profile in profiles:
                if self.profile(profile.address) != profile:
                    raise StateError("channel profile changed during the start")
                self.check_start(profile.address)

        async with self._operation:
            check()
            if on_attempt is not None:
                await on_attempt()
            for profile in profiles:
                self._awaiting.pop(profile.address, None)
            self._starting = {p.address for p in profiles}
            sent: list[bool] = []  # appended to before the first frame goes out
            try:
                tests = await self._start_sequence(
                    programs[0].native, programs[0].step_count, profiles, check, sent
                )
                logger.info(
                    "Native start acknowledged channel=%s test_id=%s",
                    profiles[0].address,
                    tuple(t.test_id for t in tests),
                )
                return tests
            except BaseException as error:
                logger.warning(
                    "Native start failed channel=%s error=%s",
                    profiles[0].address,
                    type(error).__name__,
                )
                if isinstance(error, OperationRejected):
                    for profile in profiles:
                        self._awaiting.pop(profile.address, None)
                if sent:
                    self._disconnect()
                if not sent or isinstance(
                    error, (asyncio.CancelledError, OperationRejected, OperationUncertain)
                ):
                    raise
                raise OperationUncertain(
                    "start did not complete; reconcile before another operation"
                ) from error
            finally:
                self._starting = set()

    async def _start_sequence(
        self,
        program: bytes,
        step_count: int,
        profiles: tuple[ChannelProfile, ...],
        check: Callable[[], None],
        sent: list[bool],
    ) -> tuple[StartedTest, ...]:
        session = self._session
        unit = profiles[0].address.unit
        guid = uuid4().bytes_le
        targets = (msg.Target.of(unit, [p.address.channel for p in profiles]),)
        wanted = sorted((unit, p.address.channel) for p in profiles)

        async def exchange(
            command: int,
            payload: bytes,
            *,
            extended: bool = True,
            to: int = unit,
            on_reply: Callable[[Frame], Awaitable[None]] | None = None,
        ) -> bytes:
            check()
            logger.debug("Start phase channel=%s command=0x%04x", profiles[0].address, command)
            sent.append(True)
            reply = await self._exchange(
                session.request(command, payload, unit=to, extended=extended), on_reply=on_reply
            )
            return self._payload(reply)

        entries = tuple(msg.MapEntry(unit, p.address.channel, 0, p.physical_id) for p in profiles)
        if (
            await exchange(
                Short.SET_CHANNEL_MAP, msg.ChannelMap(guid, entries).to_payload(), extended=False
            )
            != guid
        ):
            raise ProtocolError("channel map reply does not echo the GUID")
        self._payload_empty(
            await exchange(Short.SET_AUX, msg.AuxInit().to_payload(), extended=False), "SetBgsAux"
        )

        fragments = msg.split_program(program, split_records(program))
        for index, fragment in enumerate(fragments, 1):
            request = msg.StepDownload(
                guid, targets, len(program), step_count, index == len(fragments), index, fragment
            )
            reply = msg.StepDownloadReply.from_payload(
                await exchange(Extended.DOWNLOAD_STEPS, request.to_payload())
            )
            if (reply.guid, reply.targets, reply.final, reply.index) != (
                guid,
                targets,
                request.final,
                index,
            ):
                raise ProtocolError(f"download fragment {index} acknowledged incorrectly")

        test_protection = msg.TestProtection(guid, targets)
        if (
            await exchange(Extended.SET_TEST_PROTECTION, test_protection.to_payload())
            != test_protection.reply_payload()
        ):
            raise ProtocolError("test protection reply does not echo GUID and targets")
        self._payload_empty(
            await exchange(
                Extended.SET_GLOBAL_PROTECTION,
                msg.GlobalProtection.pan_error_protection().to_payload(),
                to=0,
            ),
            "SetGrobalProtect82",
        )

        tests: list[StartedTest] = []

        async def register_tests(reply: Frame) -> None:
            # The sink knows the TestIDs before any later frame (status or history) is read.
            if reply.result:
                return
            started = msg.StartReply.from_payload(reply.payload, reply.result)
            if (
                started.guid != guid
                or sorted((c.unit, c.channel) for c in started.channels) != wanted
            ):
                raise ProtocolError("Start reply does not match the requested channels")
            assigned = {(c.unit, c.channel): c.test_id for c in started.channels}
            now = time.time_ns()
            started_tests = tuple(
                StartedTest(
                    profile.address,
                    assigned[profile.address.unit, profile.address.channel],
                    profile.physical_id,
                    profile.charge_range_raw,
                    now,
                )
                for profile in profiles
            )
            await self.history.register(started_tests)
            for test in started_tests:
                tests.append(test)
                self._tests[test.address] = test
                self._awaiting[test.address] = test
                self._charge_ranges[test.address] = test.charge_range_raw

        await exchange(
            Extended.START, msg.Start(guid, targets).to_payload(), on_reply=register_tests
        )
        assigned = tuple(
            msg.ChannelTestId(t.address.unit, t.address.channel, t.test_id) for t in tests
        )
        confirm = msg.ConfirmStartReply.from_payload(
            await self._payload_after(
                Extended.CONFIRM_START, msg.ConfirmStart(guid, assigned).to_payload(), unit
            )
        )
        if confirm.guid != guid or sorted((c.unit, c.channel) for c in confirm.channels) != wanted:
            raise ProtocolError("StartConfirm reply does not match the requested channels")
        failed = [c for c in confirm.channels if c.result]
        if failed:
            raise OperationRejected(f"StartConfirm rejected channels: {failed}")
        return tuple(tests)

    async def _payload_after(self, command: int, payload: bytes, unit: int) -> bytes:
        """Exchange without re-checking start preconditions (the channel is now armed)."""
        reply = await self._exchange(
            self._session.request(command, payload, unit=unit, extended=True)
        )
        return self._payload(reply)

    @staticmethod
    def _payload_empty(payload: bytes, what: str) -> None:
        if payload:
            raise ProtocolError(f"{what} reply has an unexpected payload")

    # ------------------------------------------------------------------ #
    # Channel control
    # ------------------------------------------------------------------ #
    async def control(
        self,
        address: ChannelAddress,
        operation: Control,
        *,
        expected_test_id: int,
        destination_step: int | None = None,
        acknowledged_alarm: int | None = None,
    ) -> None:
        """Stop, Continue, Clear Flag (reset) or Jump one channel.

        Continue resumes a stopped, protected, paused or beeping test on the same channel,
        keeping its TestID, step, cycle and counters. A channel showing an alarm (a protection
        stop) is only continued if `acknowledged_alarm` names that alarm code.

        Completes when the controller acknowledges and a later status of the same TestID shows
        the effect: stopped, running, the jump's step, or finished after Clear Flag (whose
        alarm code may stay reported). If a continued test runs and is stopped again by
        a protection before a running status arrives, StateError names the new alarm. A
        missing acknowledgement or effect raises OperationUncertain and closes the connection.

        Only the request and its acknowledgement hold the client's operation lock. The wait
        for the effect, up to an upload interval, does not, so controls of other channels
        proceed meanwhile; this channel refuses other operations until its effect is seen.
        """
        operation = Control(operation)
        logger.info(
            "Control requested channel=%s test_id=%d operation=%s destination_step=%s "
            "acknowledged_alarm=%s",
            address,
            expected_test_id,
            operation,
            destination_step,
            acknowledged_alarm,
        )
        if operation == Control.JUMP:
            if destination_step is None:
                raise ValueError("Jump requires a destination step")
            bounded_integer("destination_step", destination_step, 255, 1)
        elif destination_step is not None:
            raise ValueError("destination step only applies to Jump")
        if acknowledged_alarm is not None:
            if operation != Control.CONTINUE:
                raise ValueError("acknowledged_alarm only applies to Continue")
            bounded_integer("acknowledged_alarm", acknowledged_alarm, 2**32 - 1, 1)
        async with self._operation:
            if address in self._awaiting:
                raise StateError("channel start is awaiting status confirmation")
            if address in self._confirming:
                raise StateError("a control of this channel is awaiting status confirmation")
            status = self._latest(address)
            if status.test_id != expected_test_id:
                raise StateError("channel TestID changed")
            self._check_control(operation, status, destination_step)
            if operation == Control.CONTINUE and status.alarm_code != (acknowledged_alarm or 0):
                if status.alarm_code:
                    raise StateError(
                        f"channel stopped on alarm {status.alarm_code} "
                        f"({alarm_info(status.alarm_code).message}); pass "
                        f"acknowledged_alarm={status.alarm_code} to continue"
                    )
                raise StateError(f"channel shows no alarm {acknowledged_alarm}")
            command, extended = CONTROLS[operation]
            selection = msg.Selection(channel_mask([address.channel]), destination_step)
            reply = await self._exchange(
                self._session.request(
                    command, selection.to_payload(), unit=address.unit, extended=extended
                )
            )
            self._confirming.add(address)
        try:
            await self._confirm_control(
                address, operation, status, reply, selection, expected_test_id, destination_step
            )
        finally:
            self._confirming.discard(address)

    async def _confirm_control(  # noqa: PLR0913, PLR0917  # the state of one control
        self,
        address: ChannelAddress,
        operation: Control,
        status: ChannelStatus,
        reply: Frame,
        selection: msg.Selection,
        expected_test_id: int,
        destination_step: int | None,
    ) -> None:
        """Check a control's acknowledgement and wait, without the operation lock, for its effect."""
        observed = status
        try:
            if reply.result:
                if reply.payload not in (b"", selection.to_payload()[:8]):
                    raise ProtocolError(f"rejection names other channels: {reply}")
                raise OperationRejected(f"{operation.value} rejected: result {reply.result}")
            if reply.payload != selection.to_payload()[:8]:
                raise ProtocolError(f"control reply names other channels: {reply}")
            async with asyncio.timeout(CONFIRM_TIMEOUT):
                while True:
                    observed = await self.wait_status(address, after_ns=observed.received_at_ns)
                    if observed.test_id != expected_test_id:
                        raise StateError("TestID changed during control")
                    if self._control_done(operation, observed, destination_step):
                        logger.info(
                            "Control confirmed channel=%s operation=%s state=%s",
                            address,
                            operation,
                            observed.state,
                        )
                        return
                    if self._continued_then_stopped(operation, status, observed):
                        break
        except OperationRejected:
            logger.warning(
                "Control rejected controller=%s channel=%s operation=%s",
                self.controller_host,
                address,
                operation,
            )
            raise
        except BaseException as error:
            logger.error(
                "Control outcome uncertain controller=%s channel=%s operation=%s "
                "last_state_raw=%d last_alarm=%d",
                self.controller_host,
                address,
                operation,
                observed.state_raw,
                observed.alarm_code,
                exc_info=True,
            )
            self._disconnect()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise OperationUncertain("control effect could not be confirmed") from error
        # Certain outcome: the test ran after Continue and stopped again.
        logger.warning(
            "Continued test stopped again channel=%s test_id=%d state=%s alarm=%d",
            address,
            expected_test_id,
            observed.state,
            observed.alarm_code,
        )
        reason = (
            f" on alarm {observed.alarm_code} ({alarm_info(observed.alarm_code).message})"
            if observed.alarm_code
            else ""
        )
        raise StateError(f"test continued, then stopped again ({observed.state}){reason}")

    @staticmethod
    def _continued_then_stopped(
        operation: Control, before: ChannelStatus, observed: ChannelStatus
    ) -> bool:
        """Test time only advances while a channel runs (observed), so a later non-running
        status with more elapsed time means Continue took effect and the test stopped again."""
        return (
            operation == Control.CONTINUE
            and observed.state != ChannelState.RUNNING
            and observed.elapsed_s > before.elapsed_s
        )

    @staticmethod
    def _check_control(operation: Control, status: ChannelStatus, step: int | None) -> None:
        if operation == Control.CLEAR_FLAG:
            if status.state not in CLEARABLE_STATES:
                raise StateError(f"Clear Flag does not apply to a {status.state} channel")
            return
        if operation == Control.CONTINUE:
            if status.state not in CONTINUABLE:
                raise StateError(f"Continue does not apply to a {status.state} channel")
            return
        if status.state != ChannelState.RUNNING or status.alarm_code:
            raise StateError(f"{operation.value} requires a running channel without alarm")
        if operation == Control.JUMP and status.step_id == step:
            raise StateError("Jump destination is already active; the jump cannot be confirmed")

    @staticmethod
    def _control_done(operation: Control, status: ChannelStatus, step: int | None) -> bool:
        if operation == Control.CLEAR_FLAG:  # the finished channel keeps reporting its alarm
            return status.state == ChannelState.FINISHED
        if status.alarm_code:
            return False
        if operation == Control.JUMP:
            return status.step_id == step and (
                status.state == ChannelState.RUNNING
                or (status.state == ChannelState.FINISHED and status.step_type == StepType.END)
            )
        target = ChannelState.STOPPED if operation == Control.STOP else ChannelState.RUNNING
        return status.state == target

    # ------------------------------------------------------------------ #
    # History recovery
    # ------------------------------------------------------------------ #
    async def resume_history(self, *, index: int | None = None) -> None:
        """Ask the controller to resend history from the sink's checkpoint (or `index`).

        The client already does this from the checkpoint after every (re)connect; call it
        to resend from an independently established position. The token is used as is: the
        controller resends that batch again and duplicates are dropped by sequence. The first
        accepted batch must carry the token; otherwise the session is closed. No retries.
        """
        logger.info(
            "History resumption requested controller=%s index=%s", self.controller_host, index
        )
        async with self._operation:
            if not self.connected:
                raise ConnectionLost("no ready controller")
            selected = await self.history.checkpoint() if index is None else index
            if selected is None:
                raise StateError("no saved history token; supply an index")
            bounded_integer("history index", selected, 2**32 - 1)
            await self._resend(selected, strict=True)

    async def _resend(self, token: int, *, strict: bool) -> None:
        """Send SetReSendDfData and wait until the first resent batch is committed. Holds no lock
        itself; callers hold `_operation`.

        `strict` accepts only a batch at `token` and closes the session otherwise. Automatic
        recovery is not strict: whatever the controller resends first is stored, and an
        unexpected position is logged.
        """
        self._resume_token, self._resume_acknowledged = token, False
        self._resume_strict = strict
        self._history_next = None
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._resume_first = future

        async def accepted(reply: Frame) -> None:
            self._resume_acknowledged = reply.result == 0

        try:
            reply = await self._exchange(
                self._session.request(
                    Extended.RESEND_HISTORY, token.to_bytes(4, "little"), extended=True
                ),
                reply_unit=None,
                on_reply=accepted,
            )
            self._payload(reply, 0)
            await asyncio.wait_for(future, REPLY_TIMEOUT)
        except TimeoutError:
            if strict:
                self._disconnect()
                raise
            logger.warning(
                "No history resent from %#x within %g s controller=%s",
                token,
                REPLY_TIMEOUT,
                self.controller_host,
            )
        except OperationRejected:
            raise  # the controller kept its position; the session is intact
        except BaseException:
            self._disconnect()
            raise
        finally:
            if not future.done():
                future.cancel()
            self._resume_first = None
            self._resume_token = None
            self._resume_acknowledged = False
            self._resume_strict = True

    async def history_minimum_index(self) -> int:
        """The oldest history position the controller can still resend (GetDfMinIndex)."""
        async with self._operation:
            self._check_bound()
            reply = await self._exchange(
                self._session.request(Extended.GET_HISTORY_MIN_INDEX, extended=True),
                write=False,
                reply_unit=None,
            )
            return int.from_bytes(self._payload(reply, 4), "little")

    # ------------------------------------------------------------------ #
    # Controller information and settings
    # ------------------------------------------------------------------ #
    async def _query(
        self, command: int, unit: int, *, extended: bool, reply_unit: int | None = SAME_UNIT
    ) -> bytes:
        reply = await self._exchange(
            self._session.request(command, unit=unit, extended=extended),
            write=False,
            reply_unit=reply_unit,
        )
        return self._payload(reply)

    async def controller_info(self) -> ControllerInfo:
        """Read the controller's serial number, firmware version and RTC status."""
        async with self._operation:
            self._check_bound()
            serial = msg.ControllerSerial.from_payload(
                await self._query(Extended.GET_CONTROLLER_SERIAL, 0, extended=True, reply_unit=None)
            )
            version = await self._query(
                Short.GET_CONTROLLER_VERSION, CONTROLLER_UNIT, extended=False
            )
            rtc = await self._query(Extended.GET_RTC_STATUS, 0, extended=True)
            if len(rtc) != 1:
                raise ProtocolError("RTC status reply must be one byte")
            return ControllerInfo(
                serial.guid,
                serial.serial_number,
                serial.production_time.to_datetime(),
                _controller_version(version),
                rtc[0],
                serial.raw,
                version,
            )

    async def unit_info(self, unit: int) -> UnitInfo:
        """Read the serial number and firmware version of a lower unit."""
        bounded_integer("unit", unit, 32, 1)
        async with self._operation:
            self._check_bound()
            if not any(address.unit == unit for address in self.channels):
                raise StateError("unit is not in the controller's channel metadata")
            serial = msg.UnitSerial.from_payload(
                await self._query(Extended.GET_UNIT_SERIAL, unit, extended=True)
            )
            version = await self._query(Short.GET_UNIT_VERSION, unit, extended=False)
            if len(version) != 30:
                raise ProtocolError("unit version reply must be 30 bytes")
            return UnitInfo(
                unit,
                serial.guid,
                serial.serial_number,
                serial.production_time.to_datetime(),
                serial.valid_until.to_datetime(),
                serial.latest_calibration.to_datetime(),
                msg.version_text(version),
                serial.raw,
                version,
            )

    async def _setting(
        self, command: int, payload: bytes, reply_unit: int | None, reply_size: int
    ) -> bytes:
        reply = await self._exchange(self._session.request(command, payload), reply_unit=reply_unit)
        if reply.result:
            raise OperationRejected(f"controller rejected {reply.name}: result {reply.result}")
        if len(reply.payload) != reply_size:
            self._disconnect()
            raise OperationUncertain(f"invalid {reply.name}; no automatic retry")
        return reply.payload

    async def set_upload_interval(self, interval_raw: int) -> None:
        """Set the controller-wide status upload interval in seconds (1..255).

        This does not change recipe recording. Freshness checks use it after the ACK.
        """
        bounded_integer("interval_raw", interval_raw, 255, 1)
        logger.info(
            "Upload interval requested controller=%s interval_raw=%d",
            self.controller_host,
            interval_raw,
        )
        async with self._operation:
            self._check_bound()
            await self._setting(
                Short.SET_UPLOAD_INTERVAL, bytes([interval_raw]), CONTROLLER_UNIT, 0
            )
            self.upload_interval_raw = interval_raw

    async def set_clock(self, local_time: datetime) -> None:
        """Set the controller clock to a naive local time (2000..2099, ms resolution).

        All discovered channels must be freshly observed finished; retained alarm codes are allowed.
        """
        payload = msg.rtc_payload(local_time)
        logger.info(
            "Clock setting requested controller=%s local_time=%s", self.controller_host, local_time
        )
        async with self._operation:
            self._check_idle()
            await self._setting(Short.SET_RTC, payload, CONTROLLER_UNIT, 0)

    async def initialize_test_id(self, seed: int, *, source: str) -> int:
        """Set the device-wide TestID counter; all discovered channels must be idle.

        `source` must describe the complete device-wide inventory establishing the maximum.
        """
        bounded_integer("seed", seed, 0xFFFFFFFF)
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must describe the verified device-wide maximum TestID")
        async with self._operation:
            self._check_idle()
            known = [s.test_id for s in self._statuses.values()]
            known += [test.test_id for test in self._tests.values()]
            if known and seed < max(known):
                raise ValueError("seed is below a known TestID")
            logger.info("Explicit TestID initialization seed=%d source=%s", seed, source)
            payload = await self._setting(Short.SET_TEST_ID, seed.to_bytes(4, "little"), None, 4)
            reported = int.from_bytes(payload, "little")
            if reported != seed:
                self._disconnect()
                raise OperationUncertain("reported TestID differs from the requested seed")
            return reported


def _controller_version(payload: bytes) -> str:
    """The controller's version reply may append a length-prefixed trailer after 30 bytes."""
    if len(payload) != 30 and not (len(payload) >= 31 and len(payload) == 31 + payload[30]):
        raise ProtocolError("unexpected controller version reply length")
    return msg.version_text(payload)
