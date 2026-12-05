"""The public API: finding probes, and `Probe`, which reads a probe's status and current monitor,
switches its background polling, gets a target port ready for probe-rs and reboots the probe
into update mode. A `Probe` is an identity rather than an
open device, so each call claims a USB interface and releases it, and probe-rs can run straight
after. On a `multiprobe` build each port is its own CMSIS-DAP interface, which a call claims in
place of switching ports."""

from __future__ import annotations

import fcntl
import os
import statistics
import tempfile
import time
from collections.abc import Iterator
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
    PortInUse,
    ProbeNotFound,
    ProbeTimeout,
    ProtocolError,
    TargetNotFound,
)
from .protocol import (
    INFO_FIRMWARE_VERSION,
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
# How long a newly selected board's wire takes to settle. A first SWD transfer sooner than this
# can fail with a parity error (seen up to 20 ms after a switch), which would land on probe-rs.
PORT_SETTLE_S = 0.1


@dataclass(frozen=True)
class Status:
    """A probe's build and what it currently knows about the target on one port: the selected
    port, or on a `multiprobe` build the port asked about (`selected_port`). `dpidr` is set only
    when `target` is `TargetState.PRESENT`."""

    firmware_version: str
    # Polling is on at boot (the build's `poll` feature).
    poll: bool
    current_monitor: bool
    led: bool
    # Lines mode: each port has its own SWDIO pads, so boards stay connected when deselected.
    multiport_lines: bool
    # One CMSIS-DAP interface per port, each fixed to its board and usable at once.
    multiprobe: bool
    # A status LED per port, on a strip beside the onboard one.
    port_leds: bool
    port_count: int
    selected_port: int
    target: TargetState
    dpidr: int | None
    # The background poll runs on this port. With it off the target reads unknown.
    polling: bool


@dataclass(frozen=True)
class Summary:
    """Mean, extremes and sample standard deviation (0 for a single value) of one quantity."""

    mean: float
    min: float
    max: float
    stddev: float

    @classmethod
    def of(cls, values: list[float]) -> Summary:
        """The summary of `values`, which must not be empty."""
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
    """The error for a reading without values."""
    if monitor is MonitorState.NONE:
        return NoCurrentMonitor(f"probe {serial} has no current monitor in this build", False)
    return NoCurrentMonitor(f"the current monitor's chip on probe {serial} isn't answering", True)


def _bits(mask: int, count: int) -> list[bool]:
    """Bits 0 to `count - 1` of `mask`."""
    return [bool(mask >> n & 1) for n in range(count)]


def _lock_dir() -> Path:
    """Where lock files live, created if need be."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        path = Path(runtime) / "swdprobe"
    else:
        path = Path(tempfile.gettempdir()) / f"swdprobe-{os.getuid()}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


class _ProbeLock:
    """An advisory `flock` on one probe, or on one port of a `multiprobe` probe, held across
    processes. It nests within its `Probe`, so the holder of `use_port` can still call
    `select_port`. It stops a second process switching ports (or, on a `multiprobe` probe,
    starting on the same port) under a running `probe-rs`; it only protects callers that use it,
    so a bare `probe-rs` or the port button still gets through."""

    def __init__(self, name: str, what: str) -> None:
        self.name = name
        self.what = what
        self.file: IO[str] | None = None
        self.depth = 0

    def acquire(self, timeout: float) -> None:
        """Take the lock, waiting up to `timeout` seconds, or raise `PortInUse`."""
        if self.depth == 0:
            file = open(_lock_dir() / f"{self.name}.lock", "a")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        file.close()
                        raise PortInUse(f"{self.what} is locked by another process") from None
                time.sleep(POLL_S)
            self.file = file
        self.depth += 1

    def release(self) -> None:
        """Drop one level of the lock, closing the file (which unlocks it) at the last."""
        self.depth -= 1
        if self.depth == 0 and self.file is not None:
            self.file.close()
            self.file = None


class Probe:
    """One esp32-swd probe in CMSIS-DAP mode. `interfaces` is how many CMSIS-DAP interfaces it
    has: one per port on a `multiprobe` build (`multiprobe` is then true), else 1.

    `selector` is the probe-rs selector for `--probe` or `$PROBE_RS_PROBE`. On a probe with one
    interface it reaches whichever port is selected; on a `multiprobe` probe it is port 0's, and
    `port_selector` names the others."""

    def __init__(self, serial: str, usb_path: str, interfaces: int = 1) -> None:
        """Describe a probe found on the bus; this opens nothing."""
        self.serial = serial
        self.usb_path = usb_path
        self.interfaces = interfaces
        self.selector = self.port_selector(0)
        self._lock = _ProbeLock(serial, f"probe {serial}")
        self._port_locks = [
            _ProbeLock(f"{serial}-{n}", f"port {n} of probe {serial}") for n in range(interfaces)
        ]

    def __repr__(self) -> str:
        """The probe's serial, USB path and interface count."""
        return (
            f"Probe(serial={self.serial!r}, usb_path={self.usb_path!r}, "
            f"interfaces={self.interfaces})"
        )

    @property
    def multiprobe(self) -> bool:
        """One CMSIS-DAP interface per port, so nothing switches ports."""
        return self.interfaces > 1

    def port_selector(self, port: int) -> str:
        """The probe-rs selector reaching `port`: `1209:0001-<port>:<serial>` on a `multiprobe`
        probe, else the bare `1209:0001:<serial>`, which reaches the selected port. probe-rs
        asks which interface to use on a bare selector matching several, and fails without a
        terminal, so a `multiprobe` probe always needs the interface."""
        ids = f"{device.USB_VID:04x}:{device.USB_PID:04x}"
        if self.multiprobe:
            self._check_port(port)
            return f"{ids}-{port}:{self.serial}"
        return f"{ids}:{self.serial}"

    def _check_port(self, port: int) -> None:
        """On a `multiprobe` probe, raise `InvalidPort` unless it has an interface for `port`."""
        if self.multiprobe and not 0 <= port < self.interfaces:
            raise InvalidPort(f"invalid port {port}: probe has {self.interfaces} port(s)")

    @contextmanager
    def _locked(self, timeout: float = 0) -> Iterator[None]:
        """Hold the probe's lock for the block."""
        self._lock.acquire(timeout)
        try:
            yield
        finally:
            self._lock.release()

    @contextmanager
    def _port_locked(self, port: int, timeout: float) -> Iterator[None]:
        """Hold the lock on one port of a `multiprobe` probe for the block."""
        lock = self._port_locks[port]
        lock.acquire(timeout)
        try:
            yield
        finally:
            lock.release()

    @contextmanager
    def _session(self, port: int | None) -> Iterator[Session]:
        """A claimed session for a call about `port`. On a `multiprobe` probe that is the port's
        own interface, or any free one for None. Elsewhere it is interface 0, and a `port` other
        than the selected one raises `InvalidPort`, since the answer would be about another
        board."""
        if self.multiprobe:
            if port is not None:
                self._check_port(port)
            interfaces = range(self.interfaces) if port is None else (port,)
            with claimed(self.serial, self.usb_path, interfaces) as session:
                yield session
            return
        with claimed(self.serial, self.usb_path) as session:
            if port is not None:
                info = decode_port_info(session.command(encode_port_info()))
                if port != info.selected:
                    raise InvalidPort(f"port {port} isn't selected: port {info.selected} is")
            yield session

    def status(self, port: int | None = None) -> Status:
        """The probe's build, ports and the target on `port`. On a `multiprobe` probe, None asks
        through any free interface, and the target is that interface's port; elsewhere `port`
        must be None or the selected port."""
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
            multiport_lines=report.multiport_lines,
            multiprobe=report.multiprobe,
            port_leds=report.port_leds,
            port_count=ports.count,
            selected_port=ports.selected,
            target=report.target,
            dpidr=report.dpidr,
            polling=polling,
        )

    def _polled_mask(self, session: Session) -> int:
        """Which ports are polled, as a bit mask. Raises `FirmwareTooOld` on firmware from
        before `DAP_Vendor5`, which refuses even a report on every port."""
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
        """Whether `port` is polled. Firmware from before `DAP_Vendor5` polls exactly when its
        build has `poll`."""
        try:
            return bool(self._polled_mask(session) >> port & 1)
        except FirmwareTooOld:
            return report.poll

    def polling(self) -> list[bool]:
        """Whether each port is polled, through any free interface. Raises `FirmwareTooOld` on
        firmware that can't switch polling."""
        with self._session(None) as session:
            count = decode_port_info(session.command(encode_port_info())).count
            return _bits(self._polled_mask(session), count)

    def set_polling(self, on: bool, port: int | None = None) -> list[bool]:
        """Turn the background poll on or off for `port`, or for every port with None, and
        return whether each port is polled afterwards. Goes through any free interface and takes
        no lock: a debugger's session keeps the poll off its port anyway. With polling off the
        probe leaves the port's wire alone and its target reads unknown. Not saved: every boot
        starts from the build's default. Raises `InvalidPort` past the last port and
        `FirmwareTooOld` on firmware that can't switch polling."""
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
        """The number of target ports and the selected one (on a `multiprobe` probe, the port of
        whichever interface answered)."""
        with self._session(None) as session:
            return decode_port_info(session.command(encode_port_info()))

    def select_port(self, port: int) -> None:
        """Route the probe to `port`, dropping any host session on the old one. Port 0 works on
        a single-port probe. Raises `InvalidPort` past the last port, `PortInUse` if another
        process holds the probe's lock, and `NoPortSwitching` on a `multiprobe` probe, whose
        ports need no selecting (see `use_port`)."""
        if self.multiprobe:
            raise NoPortSwitching(
                f"probe {self.serial} has one interface per port, so there's nothing to select: "
                f"use port {port}'s selector, {self.port_selector(port)}"
            )
        with self._locked():
            self._select(port)

    def _select(self, port: int) -> None:
        """Select `port` and read the selection back."""
        with claimed(self.serial, self.usb_path) as session:
            info = decode_port_info(session.command(encode_port_info()))
            if not 0 <= port < info.count:
                raise InvalidPort(f"invalid port {port}: probe has {info.count} port(s)")
            if port == info.selected:
                return
            if not decode_port_select(session.command(encode_port_select(port))):
                raise InvalidPort(f"probe refused port {port}")
            selected = decode_port_info(session.command(encode_port_info())).selected
            if selected != port:
                raise ProtocolError(f"selected port {port} but the probe reports {selected}")
        time.sleep(PORT_SETTLE_S)

    @contextmanager
    def use_port(self, port: int, timeout: float = 60) -> Iterator[str]:
        """Get `port` ready for probe-rs and keep it for the block, which gets the probe-rs
        selector reaching it. Waits up to `timeout` seconds for the lock and holds it, so no
        other client of this library can take the port away: on a probe with one interface
        that's the probe's lock, and the port is selected and stays selected after the block; on
        a `multiprobe` probe it's the port's own lock, and other ports stay free."""
        if self.multiprobe:
            self._check_port(port)
            with self._port_locked(port, timeout):
                yield self.port_selector(port)
            return
        with self._locked(timeout):
            self._select(port)
            yield self.selector

    def wait_for_target(self, timeout: float = 2.0, port: int | None = None) -> int:
        """Wait for the poll task to see a target on `port` and return its DPIDR. `port` is as
        for `status`, except that None means port 0 on a `multiprobe` probe. Raises
        `TargetNotFound` on timeout, or at once on a port with polling off. The poll task selects
        only the multidrop DPs it knows (the RP2040's), so skip this on other multidrop targets."""
        if self.multiprobe and port is None:
            port = 0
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
        """The current monitor's latest reading, through any free interface. A build without a
        monitor, or one whose chip isn't answering, reads as such (see `CurrentReading`) rather
        than raising. On a probe with one interface, this can't be read while a debugger holds
        it. The probe takes a new reading about every 0.3 s."""
        with self._session(None) as session:
            return decode_current(session.command(encode_current()))

    def sample_current(
        self, samples: int = 1, interval: float = 0.0, timeout: float = 3.0
    ) -> CurrentStats:
        """Take `samples` distinct readings, each a new one from the probe (its sample count
        changed) and taken at least `interval` seconds after the one before (0 takes every
        reading as the probe produces it), and summarize them. The first may be up to one
        reading period old. The interface is claimed for each read only, so a debugger can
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

        Succeeds only once that device has enumerated: the reply alone proves nothing, since a
        probe that resets promptly may never deliver it, and a timeout can also mean the
        command was never received. The selected port returns to 0 with the reboot, and this
        `Probe` doesn't apply any more. On a `multiprobe` probe the reboot ends every port's session,
        so it also needs every port's lock. `espflash reset` brings the probe back without
        flashing.
        """
        with ExitStack() as locks:
            locks.enter_context(self._locked())
            for port in range(self.interfaces if self.multiprobe else 0):
                locks.enter_context(self._port_locked(port, 0))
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
        """Why no update-mode device appeared, as far as the bus can tell."""
        if any(d.serial == self.serial for d in device.list_probe_devices()):
            return f"probe {self.serial} did not reset: it is still in CMSIS-DAP mode"
        return (
            f"probe {self.serial} left the bus but no USB-Serial-JTAG device "
            f"({device.UPDATE_VID:04x}:{device.UPDATE_PID:04x}) appeared within {timeout:g} s"
        )


def list_probes() -> list[Probe]:
    """The probes running this firmware in CMSIS-DAP mode. Reads USB descriptors only, so it
    works while another host is attached."""
    return [Probe(d.serial, d.usb_path, d.interfaces) for d in device.list_probe_devices()]


def list_update_devices() -> list[UpdateDevice]:
    """The USB-Serial-JTAG devices on the bus. These are listed apart from probes because any
    ESP32-S3 in that mode looks the same, so a spare dev board could be one."""
    return device.list_update_devices()


def find_probe(serial: str | None = None) -> Probe:
    """The probe with this serial, or `$SWDPROBE_SERIAL` if none is passed, or else the only
    probe. Raises `ProbeNotFound` if nothing matches and `AmbiguousProbe` if several do."""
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
