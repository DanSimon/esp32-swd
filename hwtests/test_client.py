"""The swdprobe library against a real probe, among any others plugged in:
finding it, reading its status, switching ports (or, on a multiprobe build,
addressing each port's own interface), switching polling, sharing it with another host, the
CLI's current reading, and the round trip through update mode, which is what proves a probe's
two USB identities line up and that a reboot puts polling back to the build's default."""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from swdprobe import (
    InvalidPort,
    NoPortSwitching,
    PortInUse,
    ProbeBusy,
    TargetNotFound,
    TargetState,
    find_probe,
    list_probes,
    list_update_devices,
)
from swdprobe.device import claimed

from . import dap
from .rigs import Bench, last_line, read_words

pytestmark = pytest.mark.client

# The swdprobe CLI installed beside this interpreter.
SWDPROBE = str(Path(sys.executable).parent / "swdprobe")

# Cortex-M CPUID: an address every board answers on, whose value tells cores apart.
CPUID = 0xE000_ED00


def wait_until(cond: Callable[[], object], timeout: float, what: str) -> None:
    """Poll `cond` until it's truthy, failing the test with `what` after `timeout` s."""
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"timed out after {timeout:g} s: {what}"
        time.sleep(0.1)


def test_listing(probe: Bench) -> None:
    """`list_probes` finds the probe, with the same identity as the raw USB
    device, one CMSIS-DAP interface per port on a multiprobe build (else one),
    and a probe-rs selector naming the serial (and the port, on multiprobe)."""
    listed = [p for p in list_probes() if p.serial == probe.serial]
    assert len(listed) == 1, f"probe {probe.serial} listed {len(listed)} time(s)"
    client = listed[0]
    with probe.dap() as p:
        assert client.serial == p.dev.serial_number, "serial differs from USB"
    assert client.selector.endswith(":" + probe.serial), "selector doesn't name the serial"
    interfaces = len(probe.ports) if probe.rig == "multiprobe" else 1
    assert client.interfaces == interfaces, f"{client.interfaces} interface(s) on {probe.rig}"
    for port in probe.ports:
        selector = client.port_selector(port.index)
        iface = f"-{port.index}" if client.multiprobe else ""
        assert selector == f"1209:0001{iface}:{probe.serial}", f"port {port.index}: {selector}"


def test_status(probe: Bench) -> None:
    """`status` agrees with what the raw commands report."""
    got = find_probe(probe.serial).status()
    with probe.dap() as p:
        assert got.firmware_version == p.info_str(dap.INFO_FIRMWARE_VERSION), "firmware version"
        assert (got.port_count, got.selected_port) == p.port_info(), "ports"
        features = p.status().features
    assert got.multiport_lines == bool(features & dap.FEATURE_MULTIPORT_LINES), "multiport-lines"
    assert got.multiprobe == bool(features & dap.FEATURE_MULTIPROBE), "multiprobe"
    assert got.poll == bool(features & dap.FEATURE_POLL), "poll"
    assert got.polling, "the rig left polling off"


def test_polling_calls(probe: Bench) -> None:
    """`set_polling` switches one port or every port and returns what the
    probe then polls, which `polling` and the raw report agree with; a port
    past the last raises `InvalidPort` and changes nothing."""
    client = find_probe(probe.serial)
    count = len(probe.ports)
    assert client.polling() == [True] * count, "not every port polled at the start"
    try:
        for port in probe.ports:
            want = [n != port.index for n in range(count)]
            assert client.set_polling(False, port.index) == want, f"port {port.index}: off"
            assert client.polling() == want, f"port {port.index}: polling() after off"
            with probe.dap() as p:
                assert p.polled() == ((1 << count) - 1) & ~(1 << port.index), "raw report"
            assert client.set_polling(True, port.index) == [True] * count, f"port {port.index}"
        assert client.set_polling(False) == [False] * count, "every port off"
        with pytest.raises(InvalidPort):
            client.set_polling(True, count)
        assert client.polling() == [False] * count, "changed by a refused port"
        assert client.status().polling is False, "status().polling with polling off"
    finally:
        client.set_polling(True)


def test_wait_for_target_polling_off(probe: Bench) -> None:
    """On each port with polling off, `wait_for_target` fails at once, saying
    how to turn polling on, rather than waiting out its timeout."""
    client = find_probe(probe.serial)
    for port in probe.ports:
        client.set_polling(False, port.index)
        try:
            with client.use_port(port.index):
                start = time.monotonic()
                with pytest.raises(TargetNotFound, match=f"poll on --port {port.index}"):
                    client.wait_for_target(timeout=5, port=port.index)
                took = time.monotonic() - start
            assert took < 1, f"port {port.index}: took {took:.1f} s to fail"
        finally:
            client.set_polling(True, port.index)


def test_status_per_port(multiprobe_probe: Bench) -> None:
    """On a multiprobe build `status(port)` asks that port's interface, and
    `status()` works through a free interface while another is held."""
    bench = multiprobe_probe
    client = find_probe(bench.serial)
    for port in bench.ports:
        assert client.status(port.index).selected_port == port.index, f"port {port.index}"
    with bench.dap(0):
        assert client.status().selected_port != 0, "answered through the held interface"
        assert client.status(1).selected_port == 1, "port 1 while port 0 is held"


@pytest.mark.ports
def test_select_round_trip(selecting_probe: Bench) -> None:
    """Every port can be selected and reads back; past the last one raises and
    changes nothing."""
    client = find_probe(selecting_probe.serial)
    info = client.ports()
    for port in [*range(info.count), *reversed(range(info.count))]:
        client.select_port(port)
        assert client.ports().selected == port, f"port {port} not selected"
    with pytest.raises(InvalidPort):
        client.select_port(info.count)
    assert client.ports().selected == 0, "selection changed"


@pytest.mark.ports
def test_select_on_multiprobe(multiprobe_probe: Bench) -> None:
    """A multiprobe build has no port to select: `select_port` says so and
    names the port's own selector."""
    client = find_probe(multiprobe_probe.serial)
    with pytest.raises(NoPortSwitching, match=client.port_selector(1)):
        client.select_port(1)


def test_busy_while_claimed(probe: Bench) -> None:
    """While another host holds port 0's interface, calls about port 0 raise
    `ProbeBusy` and listing still works."""
    client = find_probe(probe.serial)
    with probe.dap(0):
        assert probe.serial in [p.serial for p in list_probes()], "not listed during a session"
        with pytest.raises(ProbeBusy):
            client.status(0)
    assert client.ports().count >= 1, "unusable once the session ends"


@pytest.mark.ports
def test_lock_blocks_other_clients(probe: Bench) -> None:
    """`use_port` keeps a second client off the port, and lets it on once the
    block ends. On a multiprobe build only that port is locked."""
    holder = find_probe(probe.serial)
    other = find_probe(probe.serial)
    with holder.use_port(0):
        with pytest.raises(PortInUse), other.use_port(0, timeout=0):
            pass
        if holder.multiprobe:
            with other.use_port(1, timeout=0) as selector:
                assert selector == holder.port_selector(1), "port 1's selector"
    with other.use_port(0, timeout=0):
        pass


def test_port_reset_recovers(probe: Bench) -> None:
    """The port reset behind the timeout retry leaves the probe claimed and
    answering, without having to wedge it first."""
    client = find_probe(probe.serial)
    with claimed(client.serial, client.usb_path) as session:
        session._port_reset()
        assert session.command(b"\x81")[0] == 0x81, "no answer after a port reset"
    assert client.ports().count >= 1, "unusable after the claim is released"


def test_wait_for_target(probe: Bench) -> None:
    """On each port (selected with `use_port` where that's needed),
    `wait_for_target` returns its board's DPIDR."""
    client = find_probe(probe.serial)
    for port in probe.ports:
        with client.use_port(port.index):
            got = client.wait_for_target(port=port.index)
            assert got == port.dpidr, f"port {port.index}: DPIDR {got:#010x}"
            status = client.status(port.index)
            assert status.target is TargetState.PRESENT, f"port {port.index}: status"


@pytest.mark.ports
@pytest.mark.probe_rs
def test_use_port_then_probe_rs(multiport_probe: Bench) -> None:
    """The flow a deploy script uses: `probe-rs` inside `use_port`, finding the
    probe through `$PROBE_RS_PROBE` set to the selector it gives, reads the
    board on that port every time (its CPUID, as dap.py reads it). Where ports
    are selected, each run switches from a board that reads differently."""
    bench = multiport_probe
    cpuid = {}
    for port in bench.ports:
        with bench.dap(port.index) as p:
            p.attach()
            cpuid[port.index] = p.read_word(CPUID)
    client = find_probe(bench.serial)
    for target in bench.ports:
        others = [pt for pt in bench.ports if pt.index != target.index]
        # Switch from a board that reads differently, if there is one.
        start = next((pt for pt in others if cpuid[pt.index] != cpuid[target.index]), others[0])
        for n in range(5):
            if not client.multiprobe:
                client.select_port(start.index)
            with client.use_port(target.index) as selector:
                out = subprocess.run(
                    ["probe-rs", "read", "--chip", target.chip, "b32", hex(CPUID), "1"],
                    env=os.environ | {"PROBE_RS_PROBE": selector},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            what = f"port {target.index} ({target.chip}), run {n}"
            assert out.returncode == 0, f"{what}: {last_line(out)}"
            got = read_words(out.stdout)
            assert got == [cpuid[target.index]], f"{what}: CPUID {got}"


def test_current_cli(probe: Bench) -> None:
    """`swdprobe current --json` prints the readings on a build with a current
    monitor, and `{"monitor": "none"}` with exit status 1 on one without."""
    with probe.dap() as p:
        built_in = bool(p.status().features & dap.FEATURE_CURRENT_MONITOR)
    out = subprocess.run(
        [SWDPROBE, "--serial", probe.serial, "current", "--json", "--samples", "3"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    found = json.loads(out.stdout)
    if not built_in:
        assert (out.returncode, found) == (1, {"monitor": "none"}), out.stderr
        assert "no current monitor" in out.stderr, out.stderr
        assert "Traceback" not in out.stderr, out.stderr
        return
    assert out.returncode == 0, out.stderr
    assert (found["monitor"], found["samples"]) == ("ok", 3), found
    samples = [r["sample"] for r in found["readings"]]
    assert len(set(samples)) == 3, f"readings repeat: {samples}"
    assert 1500 <= found["bus_voltage_mv"]["mean"] <= 5500, found["bus_voltage_mv"]


@pytest.mark.slow
def test_bootloader_round_trip(probe: Bench) -> None:
    """`enter_bootloader` finds the device with the probe's own serial, on the
    same USB port, and `espflash reset` brings the same probe back, with
    polling back at the build's default on every port (`DAP_Vendor3` bit 0)."""
    if shutil.which("espflash") is None:
        pytest.skip("espflash isn't on PATH")
    client = find_probe(probe.serial)
    assert not list_update_devices(), "another update-mode device could be mistaken for it"
    with probe.dap() as p:
        default = bool(p.status().features & dap.FEATURE_POLL)
    # The opposite of the build's default everywhere, so the reboot has something to undo.
    client.set_polling(not default)

    device = client.enter_bootloader()
    assert device.serial == client.serial, f"update device serial is {device.serial}"
    assert device.usb_path == client.usb_path, "not on the same USB port"
    assert device.tty is not None, "update device has no tty"

    subprocess.run(
        ["espflash", "reset", "--chip", "esp32s3", "--port", str(device.tty)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    wait_until(
        lambda: probe.serial in [p.serial for p in list_probes()],
        timeout=10,
        what="back in CMSIS-DAP mode",
    )
    back = find_probe(probe.serial)
    assert back.ports().selected == 0, "port not back to 0 after the reboot"
    want = [default] * len(probe.ports)
    assert back.polling() == want, f"polling not back to the build's default ({default})"
