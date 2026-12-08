"""The public API over a fake USB bus: finding probes, the claim rule, port selection and its
lock, the current monitor, and entering update mode."""

import errno
import threading
from pathlib import Path

import pytest
import usb.core

from swdprobe import (
    AmbiguousProbe,
    FirmwareTooOld,
    InvalidPort,
    MonitorState,
    NoCurrentMonitor,
    NoPortSwitching,
    NotRouted,
    PortHeld,
    PortInfo,
    PortInUse,
    Probe,
    ProbeAccessDenied,
    ProbeBusy,
    ProbeNotFound,
    ProbeTimeout,
    ProtocolError,
    TargetNotFound,
    TargetState,
    UpdateDevice,
    find_probe,
    list_probes,
    list_update_devices,
)

from .conftest import DPIDR, SERIAL, FakeBus, FakeProbe, timeout_error

LANGID_ERROR = ValueError("The device has no langid (permission issue, no string descriptors)")
BUSY = usb.core.USBError("Resource busy", errno=errno.EBUSY)
DENIED = usb.core.USBError("Access denied", errno=errno.EACCES)
NO_DEVICE = usb.core.USBError("No such device", errno=errno.ENODEV)


def only_probe(bus: FakeBus, **kwargs: object) -> tuple[FakeProbe, Probe]:
    """Add a probe to the bus and return it with the library's view of it."""
    fake = bus.add_probe(**kwargs)
    return fake, find_probe()


# Finding probes.


def test_list_probes_reads_identity(bus: FakeBus) -> None:
    bus.add_probe()
    [probe] = list_probes()
    assert probe.serial == SERIAL
    assert probe.usb_path == "6-2.1"
    assert probe.selector == f"1209:0001:{SERIAL}"
    assert (probe.interfaces, probe.multiprobe) == (1, False)


def test_list_probes_skips_other_firmware_on_the_same_ids(bus: FakeBus) -> None:
    bus.add_probe(manufacturer="ARM")
    assert list_probes() == []


def test_list_probes_does_not_claim(bus: FakeBus) -> None:
    fake = bus.add_probe()
    fake.claim_error = BUSY
    assert [p.serial for p in list_probes()] == [SERIAL]
    assert fake.claims == 0


def test_list_probes_reports_a_permission_problem(bus: FakeBus) -> None:
    bus.add_probe().string_error = LANGID_ERROR
    with pytest.raises(ProbeAccessDenied, match="udev"):
        list_probes()


def test_list_probes_skips_a_device_that_left_the_bus(bus: FakeBus) -> None:
    bus.add_probe().string_error = NO_DEVICE
    assert list_probes() == []


def test_find_probe_needs_a_probe(bus: FakeBus) -> None:
    with pytest.raises(ProbeNotFound):
        find_probe()


def test_find_probe_ignores_update_devices(bus: FakeBus) -> None:
    bus.add_update_device()
    with pytest.raises(ProbeNotFound):
        find_probe()


def test_find_probe_refuses_to_guess(bus: FakeBus) -> None:
    bus.add_probe(serial="AAAAAAAAAAAA", ports=(1,))
    bus.add_probe(serial="BBBBBBBBBBBB", ports=(2,))
    with pytest.raises(AmbiguousProbe, match="AAAAAAAAAAAA, BBBBBBBBBBBB"):
        find_probe()


def test_find_probe_by_serial(bus: FakeBus) -> None:
    bus.add_probe(serial="AAAAAAAAAAAA", ports=(1,))
    bus.add_probe(serial="BBBBBBBBBBBB", ports=(2,))
    assert find_probe("BBBBBBBBBBBB").usb_path == "6-2"
    with pytest.raises(ProbeNotFound, match="CCCCCCCCCCCC"):
        find_probe("CCCCCCCCCCCC")


def test_find_probe_serial_from_the_environment(
    bus: FakeBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus.add_probe(serial="AAAAAAAAAAAA", ports=(1,))
    bus.add_probe(serial="BBBBBBBBBBBB", ports=(2,))
    monkeypatch.setenv("SWDPROBE_SERIAL", "AAAAAAAAAAAA")
    assert find_probe().serial == "AAAAAAAAAAAA"
    assert find_probe("BBBBBBBBBBBB").serial == "BBBBBBBBBBBB"


def test_list_update_devices_normalizes_the_serial(bus: FakeBus) -> None:
    bus.add_update_device()
    assert list_update_devices() == [UpdateDevice(SERIAL, "6-2.1", None)]


# The claim rule.


def test_each_call_claims_and_releases(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    probe.ports()
    assert (fake.claims, fake.claimed) == (1, False)
    probe.status()
    assert (fake.claims, fake.claimed) == (2, False)


def test_release_after_a_failed_command(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.firmware = lambda request: b"\xee\x00"  # type: ignore[method-assign]
    with pytest.raises(ProtocolError):
        probe.ports()
    assert not fake.claimed


def test_stale_response_is_drained(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.inbox.append(b"\x83\xff")
    fake.inbox.append(b"\x81\x00\x09\x09")
    assert probe.ports() == PortInfo(3, 0, 1, 0, (0,))


def test_mismatched_command_id(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.firmware = lambda request: b"\x82\x00"  # type: ignore[method-assign]
    with pytest.raises(ProtocolError, match="0x82, expected 0x81"):
        probe.ports()


def test_timeout_gets_one_reset_and_one_retry(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.deaf = True
    assert probe.ports() == PortInfo(3, 0, 1, 0, (0,))
    assert fake.resets == 1
    assert fake.requests == [b"\x81", b"\x81"]
    assert not fake.claimed


def test_no_port_reset_when_the_probe_answers(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    probe.ports()
    assert fake.resets == 0


def test_timeout_after_the_retry_gives_up(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.firmware = lambda request: None  # type: ignore[method-assign]
    with pytest.raises(ProbeTimeout):
        probe.ports()
    assert fake.resets == 1
    assert len(fake.requests) == 2


def test_busy_claim_raises_probe_busy(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.claim_error = BUSY
    with pytest.raises(ProbeBusy):
        probe.ports()


def test_busy_claim_is_retried(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.claim_error = BUSY
    timer = threading.Timer(0.005, lambda: setattr(fake, "claim_error", None))
    timer.start()
    assert probe.ports() == PortInfo(3, 0, 1, 0, (0,))
    timer.join()


def test_denied_claim(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.claim_error = DENIED
    with pytest.raises(ProbeAccessDenied):
        probe.ports()


def test_probe_that_left_the_bus(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    bus.devices.remove(fake)
    with pytest.raises(ProbeNotFound):
        probe.ports()


# Status.


def test_status(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    status = probe.status()
    assert status.firmware_version == "0.2.0"
    assert (
        status.poll,
        status.current_monitor,
        status.led,
        status.multiport_lines,
        status.multiprobe,
    ) == (True, False, True, True, False)
    assert (status.port_count, status.selected_port) == (3, 0)
    assert (status.target, status.dpidr) == (TargetState.PRESENT, DPIDR)
    assert status.polling


def test_status_with_polling_off(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.polled = 0b110
    status = probe.status()
    assert (status.poll, status.polling, status.target) == (True, False, TargetState.UNKNOWN)
    fake.selected = 1
    assert probe.status().polling


def test_status_on_firmware_without_the_polling_command(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.vendor5 = False
    assert probe.status().polling
    fake.features = 0
    assert not probe.status().polling


def test_multiprobe_status_polling_is_the_ports_own(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.polled = 0b1011
    assert [probe.status(port=n).polling for n in range(4)] == [True, True, False, True]


# Polling.


def test_polling(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    assert probe.polling() == [True, True, True]
    fake.polled = 0b010
    assert probe.polling() == [False, True, False]
    assert not fake.claimed


def test_polling_ignores_bits_past_the_last_port(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.polled = 0xFFFF_FFFF
    assert probe.polling() == [True, True, True]


def test_set_polling_one_port(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    assert probe.set_polling(False, port=1) == [True, False, True]
    assert fake.requests[-1] == b"\x85\x01\x00"
    assert probe.set_polling(True, port=1) == [True, True, True]
    assert fake.selected == 0


def test_set_polling_every_port(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    assert probe.set_polling(False) == [False, False, False]
    assert fake.requests[-1] == b"\x85\xff\x00"
    assert probe.set_polling(True) == [True, True, True]
    assert fake.polled == 0b111


@pytest.mark.parametrize("port", [3, -1, 0xFF])
def test_set_polling_invalid_port(bus: FakeBus, port: int) -> None:
    fake, probe = only_probe(bus)
    with pytest.raises(InvalidPort, match=f"invalid port {port}"):
        probe.set_polling(False, port=port)
    assert fake.polled == 0b111
    assert not any(r[0] == 0x85 for r in fake.requests)


def test_set_polling_ignores_the_lock(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    with probe.use_port(2):
        find_probe().set_polling(False, port=2)
    assert fake.polled == 0b011


def test_multiprobe_set_polling_through_another_interface(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.busy = {2}
    assert probe.set_polling(False, port=2) == [True, True, False, True]
    assert 2 not in fake.request_interfaces


def test_polling_on_older_firmware(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.vendor5 = False
    with pytest.raises(FirmwareTooOld, match="update the firmware"):
        probe.polling()
    with pytest.raises(FirmwareTooOld, match="update the firmware"):
        probe.set_polling(True)


def test_wait_for_target(bus: FakeBus) -> None:
    fake, probe = only_probe(bus, target=0)
    states = iter([1, 2])

    def next_state(request: bytes) -> None:
        fake.target = next(states, fake.target)

    fake.after_request = next_state
    assert probe.wait_for_target() == DPIDR


def test_wait_for_target_times_out(bus: FakeBus) -> None:
    _, probe = only_probe(bus, target=1)
    with pytest.raises(TargetNotFound, match="no target"):
        probe.wait_for_target(timeout=0.01)


def test_wait_for_target_fails_at_once_with_polling_off(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.polled = 0b110
    with pytest.raises(TargetNotFound, match=r"polling is off on port 0.*swdprobe poll on"):
        probe.wait_for_target(timeout=60)
    assert fake.requests == [b"\x83", b"\x81", b"\x85\xff\x02"]


def test_wait_for_target_on_a_build_without_poll(bus: FakeBus) -> None:
    _, probe = only_probe(bus, features=0b1010)
    with pytest.raises(TargetNotFound, match="polling is off"):
        probe.wait_for_target(timeout=60)
    probe.set_polling(True)
    assert probe.wait_for_target() == DPIDR


def test_wait_for_target_on_older_firmware_without_poll(bus: FakeBus) -> None:
    fake, probe = only_probe(bus, target=0, features=0b1010)
    fake.vendor5 = False
    with pytest.raises(TargetNotFound, match="polling is off"):
        probe.wait_for_target(timeout=60)


def test_multiprobe_wait_for_target_with_polling_off(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.polled = 0b0111
    assert probe.wait_for_target(port=2) == DPIDR
    with pytest.raises(TargetNotFound, match="port 3"):
        probe.wait_for_target(port=3, timeout=60)


# Current monitor.


def monitored_probe(bus: FakeBus, every: int = 1, **kwargs: object) -> tuple[FakeProbe, Probe]:
    """Add a probe whose current monitor takes a new reading every `every` DAP_Vendor4 requests,
    its current being the sample count in mA."""
    fake, probe = only_probe(bus, **kwargs)
    fake.monitor = 2
    fake.monitor_age_ms = 50
    asked = 0

    def next_reading(request: bytes) -> None:
        nonlocal asked
        if request == b"\x84":
            asked += 1
            if asked % every == 0:
                fake.monitor_sample += 1
                fake.monitor_values = (
                    3300.0,
                    float(fake.monitor_sample),
                    3.3 * fake.monitor_sample,
                )

    fake.monitor_sample = 1
    fake.monitor_values = (3300.0, 1.0, 3.3)
    fake.after_request = next_reading
    return fake, probe


def test_current(bus: FakeBus) -> None:
    fake, probe = monitored_probe(bus)
    reading = probe.current()
    assert (reading.monitor, reading.sample, reading.age_ms) == (MonitorState.OK, 1, 50)
    assert (reading.bus_voltage_mv, reading.current_ma) == (3300.0, 1.0)
    assert fake.requests == [b"\x84"]
    assert not fake.claimed


@pytest.mark.parametrize(("state", "monitor"), [(0, MonitorState.NONE), (1, MonitorState.ABSENT)])
def test_current_without_a_reading_does_not_raise(
    bus: FakeBus, state: int, monitor: MonitorState
) -> None:
    fake, probe = only_probe(bus)
    fake.monitor = state
    reading = probe.current()
    assert (reading.monitor, reading.current_ma) == (monitor, None)


def test_current_on_older_firmware(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.vendor4 = False
    with pytest.raises(ProtocolError, match="update the firmware"):
        probe.current()


def test_sample_current_skips_repeated_readings(bus: FakeBus) -> None:
    fake, probe = monitored_probe(bus, every=3)
    stats = probe.sample_current(samples=4)
    assert [r.sample for r in stats.readings] == [1, 2, 3, 4]
    assert len(fake.requests) > 4
    assert stats.current_ma.mean == 2.5
    assert (stats.current_ma.min, stats.current_ma.max) == (1.0, 4.0)
    assert stats.current_ma.stddev == pytest.approx(1.2910, abs=1e-4)
    assert stats.bus_voltage_mv.stddev == 0.0
    assert stats.power_mw.mean == pytest.approx(8.25)
    assert not fake.claimed


def test_sample_current_single(bus: FakeBus) -> None:
    fake, probe = monitored_probe(bus)
    stats = probe.sample_current()
    assert len(stats.readings) == 1
    assert stats.current_ma.stddev == 0.0
    assert fake.requests == [b"\x84"]


def test_sample_current_interval(bus: FakeBus) -> None:
    _, probe = monitored_probe(bus)
    stats = probe.sample_current(samples=3, interval=0.05)
    assert stats.duration_s >= 0.1
    assert [r.sample for r in stats.readings] == [1, 2, 3]


def test_sample_current_times_out(bus: FakeBus) -> None:
    fake, probe = monitored_probe(bus)
    fake.after_request = lambda _: None
    with pytest.raises(ProbeTimeout, match="no new current reading"):
        probe.sample_current(samples=2, timeout=0.02)


def test_sample_current_without_a_monitor(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    with pytest.raises(NoCurrentMonitor, match="no current monitor") as e:
        probe.sample_current(samples=5)
    assert not e.value.built_in


def test_sample_current_when_the_chip_goes_absent(bus: FakeBus) -> None:
    fake, probe = monitored_probe(bus)
    bump = fake.after_request

    def drop_out(request: bytes) -> None:
        bump(request)
        if fake.monitor_sample == 3:
            fake.monitor = 1

    fake.after_request = drop_out
    with pytest.raises(NoCurrentMonitor, match="isn't answering") as e:
        probe.sample_current(samples=5)
    assert e.value.built_in


def test_sample_current_needs_a_sample(bus: FakeBus) -> None:
    _, probe = monitored_probe(bus)
    with pytest.raises(ValueError):
        probe.sample_current(samples=0)


def test_multiprobe_current_uses_any_free_interface(bus: FakeBus) -> None:
    fake = bus.add_multiprobe()
    fake.monitor = 2
    fake.busy = {0, 1}
    assert find_probe().current().monitor is MonitorState.OK
    assert fake.request_interfaces == [2]


# Ports.


def test_select_port(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    probe.select_port(2)
    assert fake.selected == 2
    assert probe.ports() == PortInfo(3, 2, 1, 0, (2,))


def test_select_port_waits_for_the_wire_only_after_a_switch(
    bus: FakeBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, probe = only_probe(bus)
    monkeypatch.setattr("swdprobe.probe.PORT_SETTLE_S", 0.25)
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    probe.select_port(0)
    assert sleeps == []
    probe.select_port(1)
    assert sleeps == [0.25]


@pytest.mark.parametrize("port", [-1, 3, 300])
def test_select_invalid_port(bus: FakeBus, port: int) -> None:
    fake, probe = only_probe(bus)
    with pytest.raises(InvalidPort):
        probe.select_port(port)
    assert fake.selected == 0
    assert not any(r[0] == 0x82 for r in fake.requests)


def test_select_port_refused_by_the_probe(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    real = fake.firmware

    def refuse(request: bytes) -> bytes | None:
        return b"\x82\xff" if request[0] == 0x82 else real(request)

    fake.firmware = refuse  # type: ignore[method-assign]
    with pytest.raises(InvalidPort):
        probe.select_port(1)


def test_select_port_is_read_back(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    real = fake.firmware

    def ignore(request: bytes) -> bytes | None:
        return b"\x82\x00" if request[0] == 0x82 else real(request)

    fake.firmware = ignore  # type: ignore[method-assign]
    with pytest.raises(ProtocolError, match="reports 0"):
        probe.select_port(1)


def test_port_zero_works_on_a_single_port_probe(bus: FakeBus) -> None:
    _fake, probe = only_probe(bus, port_count=1)
    probe.select_port(0)
    with pytest.raises(InvalidPort):
        probe.select_port(1)


# The lock.


def test_use_port_selects_and_stays_selected(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    with probe.use_port(2):
        assert fake.selected == 2
        assert not fake.claimed
    assert fake.selected == 2


def test_use_port_blocks_other_clients(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    other = find_probe()
    with probe.use_port(1):
        with pytest.raises(PortInUse):
            other.select_port(2)
        with pytest.raises(PortInUse):
            other.enter_bootloader()
    assert fake.selected == 1
    other.select_port(2)
    assert fake.selected == 2


def test_status_and_ports_ignore_the_lock(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    other = find_probe()
    with probe.use_port(1):
        assert other.ports().selected == 1
        assert other.status().selected_port == 1


def test_holder_can_still_select(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    with probe.use_port(1):
        probe.select_port(2)
        assert fake.selected == 2
        with pytest.raises(PortInUse):
            find_probe().select_port(0)


def test_use_port_waits_for_the_lock(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    other = find_probe()
    held = other.use_port(1)
    held.__enter__()
    timer = threading.Timer(0.02, held.__exit__, (None, None, None))
    timer.start()
    with probe.use_port(2, timeout=5):
        pass
    timer.join()


def test_use_port_times_out(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    other = find_probe()
    with other.use_port(1), pytest.raises(PortInUse):
        with probe.use_port(2, timeout=0.01):
            pass


def test_lock_released_when_the_block_raises(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    with pytest.raises(RuntimeError), probe.use_port(1):
        raise RuntimeError
    find_probe().select_port(2)


def test_lock_released_when_selection_fails(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    with pytest.raises(InvalidPort), probe.use_port(9):
        pass
    find_probe().select_port(2)


def test_locks_are_per_probe(bus: FakeBus) -> None:
    bus.add_probe(serial="AAAAAAAAAAAA", ports=(1,))
    bus.add_probe(serial="BBBBBBBBBBBB", ports=(2,))
    with find_probe("AAAAAAAAAAAA").use_port(1):
        find_probe("BBBBBBBBBBBB").select_port(1)


def test_lock_without_a_runtime_dir(
    bus: FakeBus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _, probe = only_probe(bus)
    with probe.use_port(1):
        assert list(tmp_path.glob(f"swdprobe-*/{SERIAL}.lock"))


# Update mode.


def becomes_update_device(bus: FakeBus, fake: FakeProbe, serial: str = "F4:12:FA:E0:43:A8") -> None:
    """Make `fake` reboot into update mode when it gets DAP_Vendor0."""

    def reboot(request: bytes) -> None:
        if request[0] == 0x80:
            bus.devices.remove(fake)
            bus.add_update_device(serial=serial, ports=fake.port_numbers)

    fake.after_request = reboot


def test_enter_bootloader_matches_the_serial(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    bus.add_update_device(serial="AA:AA:AA:AA:AA:AA", ports=(9,))
    becomes_update_device(bus, fake)
    device = probe.enter_bootloader(timeout=0.2)
    assert device.serial == SERIAL
    assert device.usb_path == "6-2.1"


def test_enter_bootloader_falls_back_to_a_new_device(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    bus.add_update_device(serial="AA:AA:AA:AA:AA:AA", ports=(9,))
    becomes_update_device(bus, fake, serial="BB:BB:BB:BB:BB:BB")
    assert probe.enter_bootloader(timeout=0.2).serial == "BBBBBBBBBBBB"


def test_enter_bootloader_never_picks_a_device_already_there(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    bus.add_update_device(serial="AA:AA:AA:AA:AA:AA", ports=(9,))
    with pytest.raises(ProbeTimeout, match="still in CMSIS-DAP mode"):
        probe.enter_bootloader(timeout=0.01)
    assert fake.requests[0] == b"\x80"


def test_enter_bootloader_with_no_reply(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    becomes_update_device(bus, fake)
    fake.firmware = lambda request: None  # type: ignore[method-assign]
    assert probe.enter_bootloader(timeout=0.2).serial == SERIAL


def test_enter_bootloader_when_the_read_fails(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    becomes_update_device(bus, fake)

    def pipe_error(endpoint: int, size: int, timeout: int) -> bytes:
        if fake.requests:
            raise usb.core.USBError("Pipe error", errno=errno.EPIPE)
        raise timeout_error()

    fake.read = pipe_error  # type: ignore[method-assign]
    assert probe.enter_bootloader(timeout=0.2).serial == SERIAL


def test_enter_bootloader_recovers_a_deaf_probe(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    becomes_update_device(bus, fake)
    fake.deaf = True
    real_after = fake.after_request

    def only_when_heard(request: bytes) -> None:
        if not fake.deaf:
            real_after(request)

    fake.after_request = only_when_heard
    assert probe.enter_bootloader(timeout=0.2).serial == SERIAL
    assert fake.resets == 1


def test_enter_bootloader_refused(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    fake.firmware = lambda request: b"\x80\xff"  # type: ignore[method-assign]
    with pytest.raises(ProtocolError, match="refused"):
        probe.enter_bootloader(timeout=0.01)


def test_enter_bootloader_left_the_bus_without_coming_back(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)

    def vanish(request: bytes) -> None:
        if request[0] == 0x80:
            bus.devices.remove(fake)

    fake.after_request = vanish
    with pytest.raises(ProbeTimeout, match="left the bus"):
        probe.enter_bootloader(timeout=0.01)


def test_enter_bootloader_waits_for_the_tty(bus: FakeBus, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, probe = only_probe(bus)
    becomes_update_device(bus, fake)
    ttys = iter([[], [], ["/sys/bus/usb/devices/6-2.1:1.0/tty/ttyACM3"]])
    monkeypatch.setattr("glob.glob", lambda pattern: next(ttys, []))
    assert probe.enter_bootloader(timeout=0.2).tty == "/dev/ttyACM3"


# Multiprobe: one interface per port.


def only_multiprobe(bus: FakeBus, ports: int = 4) -> tuple[FakeProbe, Probe]:
    """Add a multiprobe build to the bus and return it with the library's view of it."""
    fake = bus.add_multiprobe(ports)
    return fake, find_probe()


def test_multiprobe_is_listed_with_its_interfaces(bus: FakeBus) -> None:
    _, probe = only_multiprobe(bus)
    assert (probe.interfaces, probe.multiprobe) == (4, True)
    assert probe.port_selector(2) == f"1209:0001-2:{SERIAL}"
    assert probe.selector == probe.port_selector(0)
    with pytest.raises(InvalidPort):
        probe.port_selector(4)


def test_single_interface_selectors_are_bare(bus: FakeBus) -> None:
    _, probe = only_probe(bus)
    assert probe.port_selector(2) == f"1209:0001:{SERIAL}"


def test_multiprobe_status_asks_the_ports_own_interface(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    status = probe.status(port=2)
    assert status.multi_interface and not status.port_switching
    assert status.multiprobe and not status.multiport_lines
    assert (status.port_count, status.selected_port) == (4, 2)
    assert set(fake.request_interfaces) == {2}


def test_multiprobe_status_uses_any_free_interface(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.busy = {0, 1}
    assert probe.status().selected_port == 2
    assert probe.ports() == PortInfo(4, 2, 4, 2, (0, 1, 2, 3))


def test_multiprobe_status_on_a_held_port_is_busy(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.busy = {1}
    with pytest.raises(ProbeBusy, match="interface 1"):
        probe.status(port=1)


def test_multiprobe_busy_on_every_interface(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.busy = {0, 1, 2, 3}
    with pytest.raises(ProbeBusy, match="every interface"):
        probe.ports()


def test_status_of_another_port_on_a_switching_probe(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    assert probe.status(port=0).selected_port == 0
    with pytest.raises(InvalidPort, match="isn't selected"):
        probe.status(port=1)
    assert fake.selected == 0


def test_multiprobe_has_no_port_to_select(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    with pytest.raises(NoPortSwitching, match=f"1209:0001-1:{SERIAL}"):
        probe.select_port(1)
    assert fake.requests == [b"\x81"]


def test_multiprobe_use_port_gives_the_ports_selector(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    with probe.use_port(3) as selector:
        assert selector == f"1209:0001-3:{SERIAL}"
    assert fake.requests == [b"\x81"]
    assert fake.request_interfaces == [3]


def test_use_port_gives_the_bare_selector_elsewhere(bus: FakeBus) -> None:
    fake, probe = only_probe(bus)
    with probe.use_port(2) as selector:
        assert selector == f"1209:0001:{SERIAL}"
        assert fake.selected == 2


def test_multiprobe_use_port_locks_only_its_port(bus: FakeBus) -> None:
    _, probe = only_multiprobe(bus)
    other = find_probe()
    with probe.use_port(1):
        with pytest.raises(PortInUse, match="port 1"):
            with other.use_port(1, timeout=0.01):
                pass
        with other.use_port(2):
            pass


def test_multiprobe_use_port_invalid(bus: FakeBus) -> None:
    _, probe = only_multiprobe(bus)
    with pytest.raises(InvalidPort), probe.use_port(4):
        pass


def test_multiprobe_bootloader_needs_every_port(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    with probe.use_port(3), pytest.raises(PortInUse):
        find_probe().enter_bootloader()
    assert not any(r[0] == 0x80 for r in fake.requests)


def test_multiprobe_bootloader_through_a_free_interface(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.busy = {0}

    def reboot(request: bytes) -> None:
        if request[0] != 0x80:
            return
        bus.devices.remove(fake)
        bus.add_update_device(ports=fake.port_numbers)

    fake.after_request = reboot
    assert probe.enter_bootloader().serial == SERIAL
    assert set(fake.request_interfaces) == {1}


def test_multiprobe_wait_for_target(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    assert probe.wait_for_target(port=3) == DPIDR
    assert set(fake.request_interfaces) == {3}
    probe.wait_for_target()
    assert fake.request_interfaces[-1] == 0


def test_multiprobe_timeout_resyncs_without_a_reset(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.swallow = 1
    assert probe.status(port=2).selected_port == 2
    assert fake.resets == 0
    assert fake.requests[:3] == [b"\x81", b"\x00\x01", b"\x81"]
    assert set(fake.request_interfaces) == {2}


def test_multiprobe_timeout_after_the_resync_gives_up_without_a_reset(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.deaf = True
    with pytest.raises(ProbeTimeout):
        probe.status(port=2)
    assert fake.resets == 0
    assert set(fake.request_interfaces) == {2}
    assert not fake.claimed


# Fewer interfaces than ports: routes.


def only_matrix(bus: FakeBus, ports: int = 4, interfaces: int = 2) -> tuple[FakeProbe, Probe]:
    """Add a probe with fewer interfaces than ports and return it with the library's view."""
    fake = bus.add_matrix(ports, interfaces)
    return fake, find_probe()


def test_routes(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    fake.routes = [3, 1]
    assert probe.routes() == (3, 1)
    assert probe.ports() == PortInfo(4, 3, 2, 0, (3, 1))


def test_routes_from_firmware_without_them(bus: FakeBus) -> None:
    fake, probe = only_multiprobe(bus)
    fake.vendor1_routes = False
    assert probe.routes() == (0, 1, 2, 3)
    lines = bus.add_probe(serial="BBBBBBBBBBBB")
    lines.vendor1_routes = False
    lines.selected = 2
    assert find_probe("BBBBBBBBBBBB").routes() == (2,)


def test_status_reports_the_routes(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    fake.routes = [2, 0]
    status = probe.status(port=0)
    assert (status.interfaces, status.routes, status.selected_port) == (2, (2, 0), 0)
    assert status.port_switching and status.multi_interface
    assert fake.request_interfaces[-1] == 1


def test_status_aliases_are_kept(bus: FakeBus) -> None:
    for add, switching, multi in [
        (bus.add_probe, True, False),
        (bus.add_multiprobe, False, True),
        (bus.add_matrix, True, True),
    ]:
        bus.devices.clear()
        add()
        status = find_probe().status()
        assert (status.port_switching, status.multi_interface) == (switching, multi)
        assert (status.multiport_lines, status.multiprobe) == (switching, multi)


def test_status_of_an_unrouted_port(bus: FakeBus) -> None:
    _, probe = only_matrix(bus)
    with pytest.raises(NotRouted, match="port 3"):
        probe.status(port=3)
    with pytest.raises(NotRouted):
        probe.port_selector(3)
    with pytest.raises(InvalidPort):
        probe.status(port=4)


def test_status_follows_a_route_another_client_moved(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    assert probe.status(port=1).selected_port == 1
    fake.routes = [1, 2]
    assert probe.status(port=1).selected_port == 1
    assert fake.request_interfaces[-1] == 0
    with pytest.raises(NotRouted):
        probe.status(port=0)


def test_port_selector_names_the_routed_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    fake.routes = [3, 0]
    assert probe.port_selector(0) == f"1209:0001-1:{SERIAL}"
    assert probe.interface_selector(0) == probe.selector == f"1209:0001-0:{SERIAL}"
    with pytest.raises(InvalidPort):
        probe.interface_selector(2)


def test_use_port_takes_the_routed_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with probe.use_port(1) as selector:
        assert selector == f"1209:0001-1:{SERIAL}"
    assert fake.routes == [0, 1]
    assert b"\x82" not in [r[:1] for r in fake.requests]


def test_use_port_moves_a_free_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with find_probe().use_port(0), probe.use_port(3) as selector:
        assert selector == f"1209:0001-1:{SERIAL}"
        assert fake.routes == [0, 3]
    assert fake.routes == [0, 3]


def test_use_port_keeps_its_own_blocks_boards(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with probe.use_port(0), probe.use_port(1):
        with pytest.raises(PortInUse, match="port 2"):
            with probe.use_port(2, timeout=0.01):
                pass
        assert fake.routes == [0, 1]


def test_use_port_times_out_with_no_free_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    other = find_probe()
    with other.use_port(0), other.use_port(1), pytest.raises(PortInUse):
        with probe.use_port(2, timeout=0.01):
            pass
    assert fake.routes == [0, 1]


def test_use_port_waits_for_a_free_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    other = find_probe()
    with other.use_port(0):
        held = other.use_port(1)
        held.__enter__()
        timer = threading.Timer(0.02, held.__exit__, (None, None, None))
        timer.start()
        with probe.use_port(2, timeout=5) as selector:
            assert selector == f"1209:0001-1:{SERIAL}"
        timer.join()
    assert fake.routes == [0, 2]


def test_use_port_skips_an_interface_another_client_holds(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    fake.busy = {0}
    with probe.use_port(3) as selector:
        assert selector == f"1209:0001-1:{SERIAL}"
    assert fake.routes == [0, 3]


def test_use_port_rereads_a_route_that_moved(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    reads = 0

    def move_interface_0(request: bytes) -> None:
        nonlocal reads
        if request == b"\x81":
            reads += 1
            if reads == 1:
                # Another client moves interface 0 after the routes were read.
                fake.routes[0] = 2

    fake.after_request = move_interface_0
    with probe.use_port(3) as selector:
        assert selector == f"1209:0001-1:{SERIAL}"
    assert fake.routes == [2, 3]


def test_use_port_waits_for_the_port_lock(bus: FakeBus) -> None:
    _, probe = only_matrix(bus)
    with find_probe().use_port(1), pytest.raises(PortInUse, match="port 1"):
        with probe.use_port(1, timeout=0.01):
            pass


def test_use_port_past_the_last_port(bus: FakeBus) -> None:
    _, probe = only_matrix(bus)
    with pytest.raises(InvalidPort), probe.use_port(4):
        pass


def test_select_port_routes_one_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    probe.select_port(3, interface=1)
    assert fake.routes == [0, 3]
    assert fake.request_interfaces[-2:] == [1, 1]
    probe.select_port(3, interface=1)
    assert fake.routes == [0, 3]


def test_select_port_held_by_another_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with pytest.raises(PortHeld, match="interface 1") as e:
        probe.select_port(1, interface=0)
    assert e.value.holder == 1
    assert fake.routes == [0, 1]


def test_select_port_refused_by_the_probe_as_held(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)

    def take_port_2(request: bytes) -> None:
        if request == b"\x81" and fake.interface == 0:
            fake.routes[1] = 2

    fake.after_request = take_port_2
    with pytest.raises(PortHeld):
        probe.select_port(2, interface=0)
    assert fake.routes == [0, 2]


def test_select_port_keeps_a_holders_board(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with find_probe().use_port(1):
        with pytest.raises(PortInUse, match="interface 1"):
            probe.select_port(3, interface=1)
        probe.select_port(3, interface=0)
    assert fake.routes == [3, 1]


def test_holder_can_move_its_own_interface(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with probe.use_port(1):
        probe.select_port(2, interface=1)
    assert fake.routes == [0, 2]


def test_select_port_invalid_interface(bus: FakeBus) -> None:
    _, probe = only_matrix(bus)
    with pytest.raises(InvalidPort, match="interface 2"):
        probe.select_port(3, interface=2)


def test_matrix_bootloader_needs_every_lock(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    with probe.use_port(3), pytest.raises(PortInUse):
        find_probe().enter_bootloader()
    assert not any(r[0] == 0x80 for r in fake.requests)


def test_matrix_wait_for_target_asks_interface_0s_port(bus: FakeBus) -> None:
    fake, probe = only_matrix(bus)
    fake.routes = [2, 1]
    assert probe.wait_for_target() == DPIDR
    assert fake.request_interfaces[-1] == 0
