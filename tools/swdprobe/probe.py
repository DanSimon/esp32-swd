"""The public API: finding probes, and `Probe`, which reads a probe's status and current monitor,
switches its background polling, routes an interface to a target port for probe-rs and reboots
the probe into update mode. A `Probe` is an identity rather than an open device, so each call
claims a USB interface and releases it, and probe-rs can run straight after."""

from __future__ import annotations

import fcntl
import os
import statistics
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from . import device
from .device import Session, UpdateDevice, claimed
from .errors import (
    AmbiguousProbe,
    FirmwareTooOld,
    InvalidPort,
    NoCurrentMonitor,
    NoPortSwitching,
    NotRouted,
    PortHeld,
    PortInUse,
    ProbeBusy,
    ProbeNotFound,
    ProbeTimeout,
    ProtocolError,
    TargetNotFound,
)
from .protocol import (
    INFO_FIRMWARE_VERSION,
    STATUS_OK,
    STATUS_PORT_HELD,
    CurrentReading,
    MonitorState,
    PollAction,
    PortInfo,
    StatusReport,
    TargetState,
    decode_current,
    decode_enter_bootloader,
    decode_info_string,
    decode_polling,
    decode_port_info,
    decode_port_select,
    decode_status,
    encode_current,
    encode_enter_bootloader,
    encode_info,
    encode_polling,
    encode_port_info,
    encode_port_select,
    encode_status,
)

# Environment variable naming the probe to use when none is passed.
SERIAL_ENV = "SWDPROBE_SERIAL"

# How often to look again while waiting for a lock, a target or a USB device.
POLL_S = 0.05
# How long after enumerating Linux may take to bind the tty.
TTY_TIMEOUT_S = 1.0
# Wait after a port switch before handing the port to probe-rs: ≥20 ms, since a switched wire can
# take that long to settle and an earlier first transfer can fail with a parity error.
PORT_SETTLE_S = 0.1
# How often `select_port` reads the routes again when an interface moves under it.
ROUTE_ATTEMPTS = 3


@dataclass(frozen=True)
class Status:
    """A probe's build, its ports and routes, and what it currently knows about the target on
    one port: the asking interface's (`selected_port`). `dpidr` is set only when `target` is
    `TargetState.PRESENT`."""

    firmware_version: str
    # Polling is on at boot (the build's `poll` feature).
    poll: bool
    current_monitor: bool
    led: bool
    # Deprecated aliases of `port_switching` and `multi_interface`, kept for one release.
    multiport_lines: bool
    multiprobe: bool
    # A status LED per port, on a strip beside the onboard one.
    port_leds: bool
    port_count: int
    selected_port: int
    target: TargetState
    dpidr: int | None
    # The background poll runs on this port. With it off the target reads unknown.
    polling: bool
    # More ports than interfaces, so an interface can be moved to another port.
    port_switching: bool
    # More than one CMSIS-DAP interface, each usable at once.
    multi_interface: bool
    interfaces: int
    # Each interface's port: `routes[n]` is interface n's.
    routes: tuple[int, ...]


@dataclass(frozen=True)
class Summary:
    """Mean, extremes and sample standard deviation (0 for a single value) of one quantity."""

    mean: float
    min: float
    max: float
    stddev: float

    @classmethod
    def of(cls, values: list[float]) -> Summary:
        """Summarize `values`, which must not be empty."""
        return cls(
            mean=statistics.fmean(values),
            min=min(values),
            max=max(values),
            stddev=statistics.stdev(values) if len(values) > 1 else 0.0,
        )


@dataclass(frozen=True)
class CurrentStats:
    """Distinct current-monitor readings taken by `Probe.sample_current`, and their summaries.
    `duration_s` runs from the first request to the last reading taken."""

    readings: list[CurrentReading]
    duration_s: float
    current_ma: Summary
    bus_voltage_mv: Summary
    power_mw: Summary


def _no_monitor(serial: str, monitor: MonitorState) -> NoCurrentMonitor:
    """Return the error for a reading without values."""
    if monitor is MonitorState.NONE:
        return NoCurrentMonitor(f"probe {serial} has no current monitor in this build", False)
    return NoCurrentMonitor(f"the current monitor's chip on probe {serial} isn't answering", True)


def _bits(mask: int, count: int) -> list[bool]:
    """Return bits 0 to `count - 1` of `mask`."""
    return [bool(mask >> n & 1) for n in range(count)]


def _lock_dir() -> Path:
    """Return the lock-file directory, creating it if need be."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        path = Path(runtime) / "swdprobe"
    else:
        path = Path(tempfile.gettempdir()) / f"swdprobe-{os.getuid()}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


class _ProbeLock:
    """An advisory `flock` held across processes: on a probe with one interface, on the probe;
    with several, on one interface or one port. It nests within its `Probe`, so the holder of
    `use_port` can still call `select_port`. It keeps a second client of this library from
    moving a port's interface (or starting on the same port) under a running `probe-rs`; it only
    protects callers that use it, so a bare `probe-rs` or the port button still gets through."""

    def __init__(self, name: str, what: str) -> None:
        self.name = name
        self.what = what
        self.file: IO[str] | None = None
        self.depth = 0

    def try_acquire(self, nest: bool = True) -> bool:
        """Take the lock without waiting, returning whether it was taken. With `nest` false, a
        lock this `Probe` already holds counts as taken."""
        if self.depth:
            if not nest:
                return False
            self.depth += 1
            return True
        file = open(_lock_dir() / f"{self.name}.lock", "a")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            return False
        self.file = file
        self.depth = 1
        return True

    def release(self) -> None:
        """Drop one level of the lock, closing the file (which unlocks it) at the last."""
        self.depth -= 1
        if self.depth == 0 and self.file is not None:
            self.file.close()
            self.file = None


def _take_all(locks: Sequence[_ProbeLock], nest: bool = True) -> _ProbeLock | None:
    """Take every one of `locks` without waiting, or none of them. Returns None when they were
    taken, else the first that wasn't."""
    taken: list[_ProbeLock] = []
    for lock in locks:
        if not lock.try_acquire(nest):
            for t in reversed(taken):
                t.release()
            return lock
        taken.append(lock)
    return None


@contextmanager
def _all_locked(locks: Sequence[_ProbeLock], timeout: float) -> Iterator[None]:
    """Hold every one of `locks` for the block, waiting up to `timeout` seconds for all of them
    at once, or raise `PortInUse`. Never waits on one lock while holding another, so no order of
    taking them deadlocks."""
    deadline = time.monotonic() + timeout
    while (busy := _take_all(locks)) is not None:
        if time.monotonic() >= deadline:
            raise PortInUse(f"{busy.what} is locked by another process")
        time.sleep(POLL_S)
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


class Probe:
    """One esp32-swd probe in CMSIS-DAP mode, with `interfaces` CMSIS-DAP interfaces, each
    routed to one of its target ports (see docs/multiport.md).

    `selector` is the probe-rs selector for `--probe` or `$PROBE_RS_PROBE`: with one interface
    it reaches whichever port that interface is routed to; with several it is interface 0's,
    and `interface_selector` names the others. A selector reaches whatever port its interface
    is routed to when probe-rs runs, so on a probe that can switch ports it stays on one board
    only inside `use_port`."""

    def __init__(self, serial: str, usb_path: str, interfaces: int = 1) -> None:
        """Describe a probe found on the bus; this opens nothing."""
        self.serial = serial
        self.usb_path = usb_path
        self.interfaces = interfaces
        self.selector = self.interface_selector(0)
        self._lock = _ProbeLock(serial, f"probe {serial}")
        # With one interface its lock is the probe's.
        self._interface_locks = (
            [
                _ProbeLock(f"{serial}-if{n}", f"interface {n} of probe {serial}")
                for n in range(interfaces)
            ]
            if interfaces > 1
            else [self._lock]
        )
        self._port_locks: dict[int, _ProbeLock] = {}
        # The routes as last read, interface n on port n until then.
        self._seen: tuple[int, ...] = tuple(range(interfaces))

    def __repr__(self) -> str:
        """Show the probe's serial, USB path and interface count."""
        return (
            f"Probe(serial={self.serial!r}, usb_path={self.usb_path!r}, "
            f"interfaces={self.interfaces})"
        )

    @property
    def multi_interface(self) -> bool:
        """Whether the probe has more than one CMSIS-DAP interface, each usable at once."""
        return self.interfaces > 1

    @property
    def multiprobe(self) -> bool:
        """Deprecated alias of `multi_interface`, kept for one release."""
        return self.multi_interface

    def interface_selector(self, interface: int) -> str:
        """Return the probe-rs selector of `interface`: `1209:0001-<n>:<serial>` on a probe
        with several interfaces (a bare selector would make probe-rs prompt for one), else
        `1209:0001:<serial>`. Raises `InvalidPort` past the last interface."""
        self._check_interface(interface)
        ids = f"{device.USB_VID:04x}:{device.USB_PID:04x}"
        if self.multi_interface:
            return f"{ids}-{interface}:{self.serial}"
        return f"{ids}:{self.serial}"

    def port_selector(self, port: int) -> str:
        """Return the probe-rs selector of the interface routed to `port` now. With one
        interface that's the bare selector, which reaches whichever port is selected. With
        several it asks the probe, and raises `NotRouted` if no interface is routed to `port`
        and `InvalidPort` past the last port. It holds only while the route does, which
        `use_port` guarantees for its block."""
        if not self.multi_interface:
            return self.selector
        return self.interface_selector(self._interface_for(port, self.ports()))

    def _check_interface(self, interface: int) -> None:
        """Raise `InvalidPort` unless the probe has `interface`."""
        if not 0 <= interface < self.interfaces:
            raise InvalidPort(
                f"invalid interface {interface}: probe has {self.interfaces} interface(s)"
            )

    def _check_port(self, port: int, info: PortInfo) -> None:
        """Raise `InvalidPort` unless the probe has `port`."""
        if not 0 <= port < info.count:
            raise InvalidPort(f"invalid port {port}: probe has {info.count} port(s)")

    def _routes(self, info: PortInfo) -> tuple[int, ...]:
        """Return every interface's port as `info` reports it. Firmware without routes has
        interface n on port n with several interfaces, and its one interface on the selected
        port."""
        if info.routes is not None:
            return info.routes
        if self.multi_interface:
            return tuple(range(self.interfaces))
        return (info.selected,)

    def _interface_for(self, port: int, info: PortInfo) -> int:
        """Return the interface `info` has routed to `port`. Raises `InvalidPort` past the last
        port and `NotRouted` if no interface is routed there."""
        self._check_port(port, info)
        routes = self._routes(info)
        if port not in routes:
            raise NotRouted(f"no interface of probe {self.serial} is routed to port {port}")
        return routes.index(port)

    def _port_lock(self, port: int) -> _ProbeLock:
        """Return the lock on `port` of a probe with several interfaces."""
        lock = self._port_locks.get(port)
        if lock is None:
            lock = _ProbeLock(f"{self.serial}-{port}", f"port {port} of probe {self.serial}")
            self._port_locks[port] = lock
        return lock

    @contextmanager
    def _locked(self, timeout: float = 0) -> Iterator[None]:
        """Hold the probe's lock for the block."""
        with _all_locked([self._lock], timeout):
            yield

    @contextmanager
    def _session(self, port: int | None) -> Iterator[Session]:
        """Yield a claimed session for a call about `port`: through the interface routed to it,
        or any free interface for None. Raises `NotRouted` if no interface is routed to `port`,
        since the answer would be about another board, and `InvalidPort` past the last port."""
        session = self._open_for(port)
        try:
            yield session
        finally:
            session.close()

    def _open(self, interfaces: Sequence[int]) -> Session:
        """Return a session on the first free one of `interfaces`."""
        session = Session(self.serial, self.usb_path, interfaces)
        session.open()
        return session

    def _reads_port(self, session: Session, port: int) -> bool:
        """Return whether `session`'s interface is routed to `port`, closing it on an error."""
        try:
            info = self._note(decode_port_info(session.command(encode_port_info())))
        except BaseException:
            session.close()
            raise
        return info.selected == port

    def _open_for(self, port: int | None) -> Session:
        """Return an open session for `_session`. With several interfaces it first tries the
        one last seen routed to `port`, so a call about one port leaves the others' interfaces
        alone unless the routes have moved."""
        everything = range(self.interfaces)
        if port is None:
            return self._open(everything)
        guess = self._seen.index(port) if port in self._seen else None
        busy: ProbeBusy | None = None
        if guess is not None:
            try:
                session = self._open((guess,))
            except ProbeBusy as e:
                busy = e
            else:
                if self._reads_port(session, port):
                    return session
                session.close()
        info = self._read_info(everything)
        if not self.multi_interface and info.selected != port:
            self._check_port(port, info)
            raise NotRouted(f"port {port} isn't selected: port {info.selected} is")
        interface = self._interface_for(port, info)
        if busy is not None and interface == guess:
            raise busy
        session = self._open((interface,))
        if self._reads_port(session, port):
            return session
        session.close()
        raise NotRouted(f"interface {interface} of probe {self.serial} moved off port {port}")

    def _read_info(self, interfaces: Sequence[int]) -> PortInfo:
        """Return `DAP_Vendor1`'s answer through the first free one of `interfaces`."""
        with claimed(self.serial, self.usb_path, interfaces) as session:
            return self._note(decode_port_info(session.command(encode_port_info())))

    def _note(self, info: PortInfo) -> PortInfo:
        """Remember the routes `info` reports, for `_open_for`, and return it."""
        self._seen = self._routes(info)
        return info

    def status(self, port: int | None = None) -> Status:
        """Return the probe's build, ports and routes, and the target on `port`, asking through
        the interface routed to it; None asks through any free interface, and the target is that
        interface's port. Raises `NotRouted` if no interface is routed to `port`."""
        with self._session(port) as session:
            report = decode_status(session.command(encode_status()))
            version = decode_info_string(session.command(encode_info(INFO_FIRMWARE_VERSION)))
            ports = decode_port_info(session.command(encode_port_info()))
            polling = self._port_polled(session, ports.selected, report)
        return Status(
            firmware_version=version,
            poll=report.poll,
            current_monitor=report.current_monitor,
            led=report.led,
            multiport_lines=report.port_switching,
            multiprobe=report.multi_interface,
            port_leds=report.port_leds,
            port_count=ports.count,
            selected_port=ports.selected,
            target=report.target,
            dpidr=report.dpidr,
            polling=polling,
            port_switching=report.port_switching,
            multi_interface=report.multi_interface,
            interfaces=ports.interfaces or self.interfaces,
            routes=self._routes(ports),
        )

    def _polled_mask(self, session: Session) -> int:
        """Return which ports are polled, as a bit mask. Raises `FirmwareTooOld` on firmware
        without `DAP_Vendor5`."""
        mask = decode_polling(session.command(encode_polling(None, PollAction.REPORT)))
        if mask is None:
            raise self._no_polling_command()
        return mask

    def _no_polling_command(self) -> FirmwareTooOld:
        return FirmwareTooOld(
            f"probe {self.serial}'s firmware can't switch polling (DAP_Vendor5): "
            "update the firmware"
        )

    def _port_polled(self, session: Session, port: int, report: StatusReport) -> bool:
        """Return whether `port` is polled. Firmware without `DAP_Vendor5` polls exactly when its
        build has `poll`."""
        try:
            return bool(self._polled_mask(session) >> port & 1)
        except FirmwareTooOld:
            return report.poll

    def polling(self) -> list[bool]:
        """Return whether each port is polled, asking through any free interface. Raises
        `FirmwareTooOld` on firmware that can't switch polling."""
        with self._session(None) as session:
            count = decode_port_info(session.command(encode_port_info())).count
            return _bits(self._polled_mask(session), count)

    def set_polling(self, on: bool, port: int | None = None) -> list[bool]:
        """Turn the background poll on or off for `port`, or for every port with None, and
        return whether each port is polled afterwards. Takes no lock and goes through any free
        interface, since a debugger's session keeps the poll off its port anyway. A port no
        interface is routed to is polled once one is. The setting lasts until the probe reboots.
        Raises `InvalidPort` past the last port and `FirmwareTooOld` on firmware that can't
        switch polling."""
        action = PollAction.ON if on else PollAction.OFF
        with self._session(None) as session:
            count = decode_port_info(session.command(encode_port_info())).count
            if port is not None and not 0 <= port < count:
                raise InvalidPort(f"invalid port {port}: probe has {count} port(s)")
            mask = decode_polling(session.command(encode_polling(port, action)))
        if mask is None:
            raise self._no_polling_command()
        return _bits(mask, count)

    def ports(self) -> PortInfo:
        """Return the number of target ports and the routes, asking through any free interface
        (whose port is `selected`)."""
        return self._read_info(range(self.interfaces))

    def routes(self) -> tuple[int, ...]:
        """Return each interface's port (`routes()[n]` is interface n's), asking through any
        free interface."""
        return self._routes(self.ports())

    def select_port(self, port: int, interface: int = 0) -> None:
        """Route `interface` to `port`, ending that interface's host session on its old port.
        Its own port changes nothing; port 0 works on a single-port probe. Raises
        `InvalidPort` past the last port or interface, `PortHeld` if another interface is
        routed to `port`, `PortInUse` if another process holds the lock on the interface or
        either port (with one interface, the probe's), and `NoPortSwitching` on a probe with
        one interface per port, whose ports need no selecting (see `use_port`)."""
        self._check_interface(interface)
        if not self.multi_interface:
            with self._locked():
                self._select(port)
            return
        for _ in range(ROUTE_ATTEMPTS):
            info = self.ports()
            self._check_port(port, info)
            routes = self._routes(info)
            if info.count <= self.interfaces:
                raise NoPortSwitching(
                    f"probe {self.serial} has one interface per port, so there's nothing to "
                    f"select: use port {port}'s selector, {self.interface_selector(routes.index(port))}"
                )
            old = routes[interface]
            if old == port:
                return
            if port in routes:
                raise self._held(port, routes.index(port))
            locks = [self._interface_locks[interface], self._port_lock(old), self._port_lock(port)]
            with _all_locked(locks, 0):
                if self._move(interface, old, port):
                    return
        raise PortInUse(f"interface {interface} of probe {self.serial} kept moving")

    def _held(self, port: int, holder: int | None) -> PortHeld:
        """Return the error for a port another interface is routed to."""
        by = "another interface" if holder is None else f"interface {holder}"
        return PortHeld(f"port {port} of probe {self.serial} is held by {by}", holder)

    def _move(self, interface: int, old: int, port: int) -> bool:
        """Route `interface`, through itself, from `old` to `port`. Returns False, changing
        nothing, if the probe reports it on another port than `old` once claimed. The caller holds the interface's lock and both
        ports'. Raises `PortHeld` if another interface is routed to `port` and `ProbeBusy` if
        another client holds the interface."""
        with claimed(self.serial, self.usb_path, (interface,)) as session:
            info = decode_port_info(session.command(encode_port_info()))
            if info.selected != old:
                return False
            status = decode_port_select(session.command(encode_port_select(port)))
            if status == STATUS_PORT_HELD:
                routes = info.routes
                raise self._held(port, routes.index(port) if routes and port in routes else None)
            if status != STATUS_OK:
                raise InvalidPort(f"probe refused port {port}")
            selected = decode_port_info(session.command(encode_port_info())).selected
            if selected != port:
                raise ProtocolError(f"routed to port {port} but the probe reports {selected}")
        time.sleep(PORT_SETTLE_S)
        return True

    def _select(self, port: int) -> None:
        """Select `port` on a probe with one interface and read the selection back."""
        with claimed(self.serial, self.usb_path) as session:
            info = decode_port_info(session.command(encode_port_info()))
            self._check_port(port, info)
            if port == info.selected:
                return
            if decode_port_select(session.command(encode_port_select(port))) != STATUS_OK:
                raise InvalidPort(f"probe refused port {port}")
            selected = decode_port_info(session.command(encode_port_info())).selected
            if selected != port:
                raise ProtocolError(f"selected port {port} but the probe reports {selected}")
        time.sleep(PORT_SETTLE_S)

    @contextmanager
    def use_port(self, port: int, timeout: float = 60) -> Iterator[str]:
        """Get `port` ready for probe-rs and keep it for the block, which gets the probe-rs
        selector reaching it. Waits up to `timeout` seconds for the locks and holds them, so no
        other client of this library can take the port away.

        With one interface that's the probe's lock, and the port is selected and stays selected
        after the block. With several it's the port's lock and the lock of the interface routed
        to it: one already there, or else a free one, which is moved to the port (ending its
        session on the port it leaves, whose lock it takes for the move). Other ports and
        interfaces stay free. Raises `PortInUse` if the port, or every interface that could
        reach it, stays taken, and `InvalidPort` past the last port."""
        if not self.multi_interface:
            with self._locked(timeout):
                self._select(port)
                yield self.selector
            return
        deadline = time.monotonic() + timeout
        with _all_locked([self._port_lock(port)], timeout):
            interface = self._take_interface(port, deadline)
            try:
                yield self.interface_selector(interface)
            finally:
                self._interface_locks[interface].release()

    def _take_interface(self, port: int, deadline: float) -> int:
        """Return an interface routed to `port`, holding its lock, moving a free one there if
        none is. The caller holds `port`'s lock. Retries until `deadline`, then raises
        `PortInUse`."""
        while True:
            # Through the interface last seen on `port` if it's free, so an interface-per-port
            # probe's other interfaces are left alone.
            seen = [self._seen.index(port)] if port in self._seen else []
            try:
                info: PortInfo | None = self._read_info([*seen, *range(self.interfaces)])
            except ProbeBusy:
                info = None
            if info is not None:
                self._check_port(port, info)
                interface = self._reach(port, self._routes(info))
                if interface is not None:
                    return interface
            if time.monotonic() >= deadline:
                raise PortInUse(
                    f"no interface of probe {self.serial} could be routed to port {port}: "
                    "every one is in use"
                )
            time.sleep(POLL_S)

    def _reach(self, port: int, routes: tuple[int, ...]) -> int | None:
        """Take the lock of the interface `routes` has on `port`, or else of a free interface,
        and move it there; return that interface, or None if none could be had now."""
        if port in routes:
            interface = routes.index(port)
            return interface if self._interface_locks[interface].try_acquire() else None
        for interface, old in enumerate(routes):
            locks = [self._interface_locks[interface], self._port_lock(old)]
            # Not nested: an interface or port this `Probe` holds is some block's.
            if _take_all(locks, nest=False) is not None:
                continue
            moved = False
            try:
                moved = self._move(interface, old, port)
            except (ProbeBusy, PortHeld):
                pass
            finally:
                locks[1].release()
                if not moved:
                    locks[0].release()
            if moved:
                return interface
        return None

    def wait_for_target(self, timeout: float = 2.0, port: int | None = None) -> int:
        """Wait for the poll task to see a target on `port` and return its DPIDR. `port` is as
        for `status`, except that None means interface 0's port on a probe with several
        interfaces. Raises `TargetNotFound` on timeout, or at once on a port with polling off.
        Multidrop targets the poll task doesn't know never read present (see
        docs/known-issues.md)."""
        if self.multi_interface and port is None:
            port = self.routes()[0]
        deadline = time.monotonic() + timeout
        while True:
            with self._session(port) as session:
                report = decode_status(session.command(encode_status()))
                if report.target is TargetState.UNKNOWN:
                    n = decode_port_info(session.command(encode_port_info())).selected
                    if not self._port_polled(session, n, report):
                        raise TargetNotFound(
                            f"polling is off on port {n} of probe {self.serial}: turn it on "
                            f"with `swdprobe poll on --port {n}`"
                        )
            if report.dpidr is not None:
                return report.dpidr
            if time.monotonic() >= deadline:
                where = "" if port is None else f" port {port} of"
                raise TargetNotFound(f"no target on{where} probe {self.serial} after {timeout:g} s")
            time.sleep(POLL_S)

    def current(self) -> CurrentReading:
        """Return the current monitor's latest reading, asking through any free interface. A
        missing or silent monitor reads as such (see `CurrentReading`) rather than raising. On a
        probe with one interface, raises `ProbeBusy` while a debugger holds it."""
        with self._session(None) as session:
            return decode_current(session.command(encode_current()))

    def sample_current(
        self, samples: int = 1, interval: float = 0.0, timeout: float = 3.0
    ) -> CurrentStats:
        """Take `samples` distinct readings, each at least `interval` seconds after the one
        before (0 takes every reading the probe makes), and summarize them. The first may be up
        to one reading period old. Claims the interface for each read only, so a debugger can
        take it in between. Raises `NoCurrentMonitor` when the probe has no reading, at the
        start or during the run, and `ProbeTimeout` when no new reading turns up within
        `timeout` seconds."""
        if samples < 1:
            raise ValueError(f"samples must be at least 1, not {samples}")
        readings: list[CurrentReading] = []
        start = time.monotonic()
        taken = start
        while len(readings) < samples:
            if readings:
                time.sleep(max(0.0, taken + interval - time.monotonic()))
            deadline = time.monotonic() + timeout
            while True:
                reading = self.current()
                if reading.monitor is not MonitorState.OK:
                    raise _no_monitor(self.serial, reading.monitor)
                if not readings or reading.sample != readings[-1].sample:
                    break
                if time.monotonic() >= deadline:
                    raise ProbeTimeout(
                        f"probe {self.serial} took no new current reading in {timeout:g} s"
                    )
                time.sleep(POLL_S)
            taken = time.monotonic()
            readings.append(reading)

        def summary(field: str) -> Summary:
            return Summary.of([getattr(r, field) for r in readings])

        return CurrentStats(
            readings=readings,
            duration_s=taken - start,
            current_ma=summary("current_ma"),
            bus_voltage_mv=summary("bus_voltage_mv"),
            power_mw=summary("power_mw"),
        )

    def enter_bootloader(self, timeout: float = 5.0) -> UpdateDevice:
        """Reboot into update mode and return the device the probe became.

        Returns only once that device has enumerated, since the reply alone proves nothing (see
        `Session.command_rebooting`). The routes go back to interface n on port n with the
        reboot, and this `Probe` doesn't apply any more. On a probe with several interfaces the
        reboot ends every interface's session, so it also takes every interface's and every
        port's lock. `espflash reset` brings the probe back without flashing.
        """
        with ExitStack() as locks:
            locks.enter_context(self._locked())
            if self.multi_interface:
                every = [*self._interface_locks]
                every += [self._port_lock(p) for p in range(self.ports().count)]
                locks.enter_context(_all_locked(every, 0))
            known = {d.usb_path for d in device.list_update_devices()}
            with self._session(None) as session:
                response = session.command_rebooting(encode_enter_bootloader())
            if response is not None:
                decode_enter_bootloader(response)
            return self._wait_for_update_device(known, timeout)

    def _wait_for_update_device(self, known: set[str], timeout: float) -> UpdateDevice:
        """Wait for this probe's update-mode device: the one with its serial, or failing that
        any device that wasn't on the bus before (at `known` USB paths), and then for its tty."""
        deadline = time.monotonic() + timeout
        while True:
            found = device.list_update_devices()
            match = next((d for d in found if d.serial == self.serial), None)
            match = match or next((d for d in found if d.usb_path not in known), None)
            if match is not None:
                break
            if time.monotonic() >= deadline:
                raise ProbeTimeout(self._no_update_device(timeout))
            time.sleep(POLL_S)

        deadline = time.monotonic() + TTY_TIMEOUT_S
        while match.tty is None and time.monotonic() < deadline:
            time.sleep(POLL_S)
            found = device.list_update_devices()
            match = next((d for d in found if d.usb_path == match.usb_path), match)
        return match

    def _no_update_device(self, timeout: float) -> str:
        """Describe why no update-mode device appeared, as far as the bus can tell."""
        if any(d.serial == self.serial for d in device.list_probe_devices()):
            return f"probe {self.serial} did not reset: it is still in CMSIS-DAP mode"
        return (
            f"probe {self.serial} left the bus but no USB-Serial-JTAG device "
            f"({device.UPDATE_VID:04x}:{device.UPDATE_PID:04x}) appeared within {timeout:g} s"
        )


def list_probes() -> list[Probe]:
    """Return the probes running this firmware in CMSIS-DAP mode. Reads USB descriptors only,
    so it works while another host is attached."""
    return [Probe(d.serial, d.usb_path, d.interfaces) for d in device.list_probe_devices()]


def list_update_devices() -> list[UpdateDevice]:
    """Return the USB-Serial-JTAG devices on the bus. They aren't necessarily probes: any
    ESP32-S3 in that mode looks the same."""
    return device.list_update_devices()


def find_probe(serial: str | None = None) -> Probe:
    """Return the probe with this serial, or `$SWDPROBE_SERIAL` if none is passed, or else the
    only probe. Raises `ProbeNotFound` if nothing matches and `AmbiguousProbe` if several do."""
    serial = serial or os.environ.get(SERIAL_ENV)
    probes = list_probes()
    if serial:
        probes = [p for p in probes if p.serial == serial]
    if not probes:
        raise ProbeNotFound(f"probe {serial} not found" if serial else "no probes found")
    if len(probes) > 1:
        serials = ", ".join(sorted(p.serial for p in probes))
        raise AmbiguousProbe(f"several probes found, pick one with a serial: {serials}")
    return probes[0]
