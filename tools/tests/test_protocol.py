"""Encoding and decoding of the management commands."""

import struct

import pytest

from swdprobe import CurrentReading, MonitorState, PortInfo, ProtocolError, TargetState, protocol
from swdprobe.protocol import StatusReport

STATUS = bytes.fromhex("83 00 02 05 02 77 14 a0 2b")


def test_encode() -> None:
    assert protocol.encode_info(0x09) == b"\x00\x09"
    assert protocol.encode_enter_bootloader() == b"\x80"
    assert protocol.encode_port_info() == b"\x81"
    assert protocol.encode_port_select(2) == b"\x82\x02"
    assert protocol.encode_status() == b"\x83"
    assert protocol.encode_polling(2, protocol.PollAction.OFF) == b"\x85\x02\x00"
    assert protocol.encode_polling(None, protocol.PollAction.REPORT) == b"\x85\xff\x02"


def test_polling() -> None:
    assert protocol.decode_polling(bytes.fromhex("85 00 05 00 00 00")) == 0b101
    assert protocol.decode_polling(bytes.fromhex("85 00 00 00 00 80 ff")) == 1 << 31
    assert protocol.decode_polling(b"\x85\xff") is None


@pytest.mark.parametrize("response", [b"\x85", b"\x85\x00\x05\x00\x00", b"\x85\x01"])
def test_polling_malformed(response: bytes) -> None:
    with pytest.raises(ProtocolError):
        protocol.decode_polling(response)


def test_check_echo() -> None:
    protocol.check_echo(b"\x81", b"\x81\x00")
    with pytest.raises(ProtocolError, match="empty"):
        protocol.check_echo(b"\x81", b"")
    with pytest.raises(ProtocolError, match="0x82, expected 0x81"):
        protocol.check_echo(b"\x81", b"\x82\x00")


def test_info_string() -> None:
    assert protocol.decode_info_string(b"\x00\x05" + b"0.2.0" + b"junk") == "0.2.0"
    assert protocol.decode_info_string(b"\x00\x00") == ""
    with pytest.raises(ProtocolError):
        protocol.decode_info_string(b"\x00\x05" + b"0.2")
    with pytest.raises(ProtocolError):
        protocol.decode_info_string(b"\x00")


def test_enter_bootloader() -> None:
    protocol.decode_enter_bootloader(b"\x80\x00")
    with pytest.raises(ProtocolError):
        protocol.decode_enter_bootloader(b"\x80\xff")


def test_port_info_from_firmware_without_routes() -> None:
    assert protocol.decode_port_info(b"\x81\x00\x03\x02") == PortInfo(3, 2)


def test_port_info_with_routes() -> None:
    response = b"\x81\x00\x04\x03\x02\x01\x01\x03"
    assert protocol.decode_port_info(response) == PortInfo(4, 3, 2, 1, (1, 3))
    assert protocol.decode_port_info(response + b"\xaa") == PortInfo(4, 3, 2, 1, (1, 3))


@pytest.mark.parametrize(
    "response",
    [
        b"\x81",
        b"\x81\x00\x03",
        b"\x81\x01\x03\x02",
        b"\x81\xff",
        # Route fields cut short.
        b"\x81\x00\x04\x03\x02",
        b"\x81\x00\x04\x03\x02\x01\x01",
        # The asking interface past the last, or not on the port it reports.
        b"\x81\x00\x04\x03\x02\x02\x01\x03",
        b"\x81\x00\x04\x03\x02\x00\x01\x03",
    ],
)
def test_port_info_malformed(response: bytes) -> None:
    with pytest.raises(ProtocolError):
        protocol.decode_port_info(response)


def test_port_select() -> None:
    assert protocol.decode_port_select(b"\x82\x00") == protocol.STATUS_OK
    assert protocol.decode_port_select(b"\x82\x01") == protocol.STATUS_PORT_HELD
    assert protocol.decode_port_select(b"\x82\xff") == protocol.STATUS_ERROR


def test_status() -> None:
    assert protocol.decode_status(STATUS) == StatusReport(
        poll=True,
        current_monitor=False,
        led=True,
        port_switching=False,
        multi_interface=False,
        port_leds=False,
        target=TargetState.PRESENT,
        dpidr=0x2BA01477,
    )


def test_status_feature_bits_are_independent() -> None:
    def features(byte: int) -> tuple[bool, ...]:
        r = protocol.decode_status(STATUS[:3] + bytes([byte]) + STATUS[4:])
        return (
            r.poll,
            r.current_monitor,
            r.led,
            r.port_switching,
            r.multi_interface,
            r.port_leds,
        )

    for bit in range(6):
        assert features(1 << bit) == tuple(n == bit for n in range(6))


def test_status_ignores_appended_fields() -> None:
    assert protocol.decode_status(STATUS + b"\xaa\xbb").dpidr == 0x2BA01477


@pytest.mark.parametrize("target, state", [(0, TargetState.UNKNOWN), (1, TargetState.ABSENT)])
def test_status_has_dpidr_only_when_present(target: int, state: TargetState) -> None:
    response = STATUS[:4] + bytes([target]) + STATUS[5:]
    report = protocol.decode_status(response)
    assert report.target is state
    assert report.dpidr is None


@pytest.mark.parametrize(
    "response",
    [
        b"\x83",  # no status byte
        b"\x83\x01",  # status not OK
        b"\x83\xff",  # DAP_ERROR
        STATUS[:8],  # truncated
        STATUS[:4] + b"\x03" + STATUS[5:],  # unknown target state
        STATUS[:2] + b"\x01" + STATUS[3:],  # incompatible layout
    ],
)
def test_status_malformed(response: bytes) -> None:
    with pytest.raises(ProtocolError):
        protocol.decode_status(response)


def current_response(monitor: int, sample: int, age: int, *values: float) -> bytes:
    """A `DAP_Vendor4` response."""
    return bytes([0x84, 0x00, monitor]) + struct.pack("<II3f", sample, age, *values)


def test_encode_current() -> None:
    assert protocol.encode_current() == b"\x84"


def test_current_reading() -> None:
    reading = protocol.decode_current(current_response(2, 41, 120, 3300.0, 1.25, 4.125) + b"new")
    assert reading == CurrentReading(
        monitor=MonitorState.OK,
        sample=41,
        age_ms=120,
        bus_voltage_mv=3300.0,
        current_ma=1.25,
        power_mw=4.125,
    )


@pytest.mark.parametrize(("state", "monitor"), [(0, MonitorState.NONE), (1, MonitorState.ABSENT)])
def test_current_without_a_reading(state: int, monitor: MonitorState) -> None:
    reading = protocol.decode_current(current_response(state, 7, 0, 0.0, 0.0, 0.0))
    assert reading == CurrentReading(monitor, 7, 0, None, None, None)


def test_current_short() -> None:
    with pytest.raises(ProtocolError, match="short"):
        protocol.decode_current(current_response(2, 1, 0, 1.0, 2.0, 3.0)[:-1])
    with pytest.raises(ProtocolError, match="short"):
        protocol.decode_current(b"\x84")


def test_current_from_older_firmware() -> None:
    with pytest.raises(ProtocolError, match="update the firmware"):
        protocol.decode_current(b"\x84\xff")


def test_current_bad_monitor_state() -> None:
    with pytest.raises(ProtocolError, match="monitor state"):
        protocol.decode_current(current_response(3, 0, 0, 0.0, 0.0, 0.0))
