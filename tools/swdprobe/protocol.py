"""Encoding and decoding of the probe's management commands: `DAP_Info` strings and the vendor
commands (`docs/vendor-commands.md`). Pure functions over bytes, with no I/O."""

from __future__ import annotations

import enum
import struct
from dataclasses import dataclass

from .errors import ProtocolError

# Command IDs.
DAP_INFO = 0x00
DAP_VENDOR0 = 0x80  # reboot into update mode
DAP_VENDOR1 = 0x81  # port info
DAP_VENDOR2 = 0x82  # port select
DAP_VENDOR3 = 0x83  # probe status
DAP_VENDOR4 = 0x84  # current monitor reading
DAP_VENDOR5 = 0x85  # polling

# Status byte of a command that worked.
STATUS_OK = 0x00
# Status byte of a command the firmware doesn't implement.
STATUS_ERROR = 0xFF

# DAP_Info string IDs.
INFO_FIRMWARE_VERSION = 0x09

# The DAP_Vendor3 layout this client reads. Firmware appends new fields without changing it.
STATUS_LAYOUT = 2
# Bytes of a DAP_Vendor3 response at this layout; anything past them is a newer field.
STATUS_LEN = 9

# Polling is on at boot (the `poll` cargo feature). Every build can poll; see DAP_Vendor5.
FEATURE_POLL = 1 << 0
FEATURE_CURRENT_MONITOR = 1 << 1
FEATURE_NEOPIXEL = 1 << 2
# Lines mode: several ports, each on its own SWDIO pads, one selected at a time.
FEATURE_MULTIPORT_LINES = 1 << 3
# One CMSIS-DAP interface per port, each fixed to its board.
FEATURE_MULTIPROBE = 1 << 4
# A per-port status LED strip, one LED per port (multiport builds with the Neopixel).
FEATURE_PORT_LEDS = 1 << 5

# Bytes of a DAP_Vendor4 response; anything past them is a newer field.
CURRENT_LEN = 23

# DAP_Vendor5's port byte for every port.
EVERY_PORT = 0xFF
# Bytes of a DAP_Vendor5 response that worked.
POLLING_LEN = 6


class TargetState(enum.Enum):
    """What the probe's poll task knows about the target on the selected port (on a `multiprobe`
    build, the asking interface's port). `UNKNOWN` during a host session, with the port's
    polling off, or before the first poll. `ABSENT` only means the last poll got no answer: the
    poll task selects only the multidrop DPs it knows (the RP2040's), so another multidrop part
    reads absent even while probe-rs can attach to it."""

    UNKNOWN = 0
    ABSENT = 1
    PRESENT = 2


class PollAction(enum.IntEnum):
    """What a `DAP_Vendor5` request does to the ports it names."""

    OFF = 0
    ON = 1
    REPORT = 2


class MonitorState(enum.Enum):
    """The probe's current monitor: `NONE` when the build has none, `ABSENT` when one is built
    in but its chip hasn't answered yet or has stopped, `OK` when it has a reading."""

    NONE = 0
    ABSENT = 1
    OK = 2


@dataclass(frozen=True)
class CurrentReading:
    """A decoded `DAP_Vendor4` response. `sample` counts the readings the probe has taken since
    boot (it wraps at 2**32), so two reads with the same `sample` are the same reading.
    `age_ms` is how long ago the probe took it. Unless `monitor` is `MonitorState.OK`, the three
    values are None and `age_ms` is 0. Current is positive into the target."""

    monitor: MonitorState
    sample: int
    age_ms: int
    bus_voltage_mv: float | None
    current_ma: float | None
    power_mw: float | None


@dataclass(frozen=True)
class PortInfo:
    """How many target ports the probe has, and which one is selected (on a `multiprobe` build,
    the asking interface's own port)."""

    count: int
    selected: int


@dataclass(frozen=True)
class StatusReport:
    """A decoded `DAP_Vendor3` response. `poll` means polling is on at boot."""

    poll: bool
    current_monitor: bool
    led: bool
    multiport_lines: bool
    multiprobe: bool
    port_leds: bool
    target: TargetState
    dpidr: int | None


def encode_info(info_id: int) -> bytes:
    """A `DAP_Info` request."""
    return bytes([DAP_INFO, info_id])


def encode_enter_bootloader() -> bytes:
    """A `DAP_Vendor0` request."""
    return bytes([DAP_VENDOR0])


def encode_port_info() -> bytes:
    """A `DAP_Vendor1` request."""
    return bytes([DAP_VENDOR1])


def encode_port_select(port: int) -> bytes:
    """A `DAP_Vendor2` request."""
    return bytes([DAP_VENDOR2, port])


def encode_status() -> bytes:
    """A `DAP_Vendor3` request."""
    return bytes([DAP_VENDOR3])


def encode_current() -> bytes:
    """A `DAP_Vendor4` request."""
    return bytes([DAP_VENDOR4])


def encode_polling(port: int | None, action: PollAction) -> bytes:
    """A `DAP_Vendor5` request, for one port or (None) every port."""
    return bytes([DAP_VENDOR5, EVERY_PORT if port is None else port, action])


def check_echo(request: bytes, response: bytes) -> None:
    """Raise `ProtocolError` unless `response` is the answer to `request`."""
    if not response:
        raise ProtocolError(f"empty response to command {request[0]:#04x}")
    if response[0] != request[0]:
        raise ProtocolError(f"response to command {response[0]:#04x}, expected {request[0]:#04x}")


def _require(response: bytes, length: int) -> None:
    """Raise `ProtocolError` if `response` is shorter than `length`."""
    if len(response) < length:
        raise ProtocolError(f"short response: {response.hex()}")


def decode_info_string(response: bytes) -> str:
    """The string in a `DAP_Info` response, empty if the probe doesn't have it."""
    _require(response, 2)
    length = response[1]
    _require(response, 2 + length)
    return response[2 : 2 + length].decode(errors="replace")


def decode_enter_bootloader(response: bytes) -> None:
    """Check a `DAP_Vendor0` response."""
    _require(response, 2)
    if response[1] != STATUS_OK:
        raise ProtocolError(f"probe refused to reboot: {response.hex()}")


def decode_port_info(response: bytes) -> PortInfo:
    """A `DAP_Vendor1` response."""
    _require(response, 2)
    if response[1] != STATUS_OK:
        raise ProtocolError(f"bad port info: {response.hex()}")
    _require(response, 4)
    return PortInfo(count=response[2], selected=response[3])


def decode_port_select(response: bytes) -> bool:
    """A `DAP_Vendor2` response: whether the probe accepted the port."""
    _require(response, 2)
    return response[1] == STATUS_OK


def decode_status(response: bytes) -> StatusReport:
    """A `DAP_Vendor3` response."""
    _require(response, 2)
    if response[1] != STATUS_OK:
        raise ProtocolError(f"bad status: {response.hex()}")
    _require(response, 3)
    if response[2] != STATUS_LAYOUT:
        raise ProtocolError(
            f"status layout {response[2]}, swdprobe reads {STATUS_LAYOUT}: "
            "update whichever is older, the firmware or swdprobe"
        )
    _require(response, STATUS_LEN)
    features = response[3]
    try:
        target = TargetState(response[4])
    except ValueError:
        raise ProtocolError(f"bad target state: {response.hex()}") from None
    dpidr = int.from_bytes(response[5:9], "little")
    return StatusReport(
        poll=bool(features & FEATURE_POLL),
        current_monitor=bool(features & FEATURE_CURRENT_MONITOR),
        led=bool(features & FEATURE_NEOPIXEL),
        multiport_lines=bool(features & FEATURE_MULTIPORT_LINES),
        multiprobe=bool(features & FEATURE_MULTIPROBE),
        port_leds=bool(features & FEATURE_PORT_LEDS),
        target=target,
        dpidr=dpidr if target is TargetState.PRESENT else None,
    )


def decode_polling(response: bytes) -> int | None:
    """A `DAP_Vendor5` response: the polled ports as a bit mask (bit n for port n), or None
    when the probe refused the request (a port past the last, or firmware from before the
    command)."""
    _require(response, 2)
    if response[1] == STATUS_ERROR:
        return None
    if response[1] != STATUS_OK:
        raise ProtocolError(f"bad polling response: {response.hex()}")
    _require(response, POLLING_LEN)
    return int.from_bytes(response[2:POLLING_LEN], "little")


def decode_current(response: bytes) -> CurrentReading:
    """A `DAP_Vendor4` response."""
    _require(response, 2)
    if response[1] == STATUS_ERROR:
        raise ProtocolError(
            "the probe's firmware doesn't support current readings (DAP_Vendor4): update the firmware"
        )
    if response[1] != STATUS_OK:
        raise ProtocolError(f"bad current reading: {response.hex()}")
    _require(response, CURRENT_LEN)
    try:
        monitor = MonitorState(response[2])
    except ValueError:
        raise ProtocolError(f"bad monitor state: {response.hex()}") from None
    sample, age_ms = struct.unpack_from("<II", response, 3)
    values = struct.unpack_from("<fff", response, 11)
    ok = monitor is MonitorState.OK
    bus, current, power = values if ok else (None, None, None)
    return CurrentReading(
        monitor=monitor,
        sample=sample,
        age_ms=age_ms if ok else 0,
        bus_voltage_mv=bus,
        current_ma=current,
        power_mw=power,
    )
