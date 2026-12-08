"""Tests the swdprobe library and CLI against a real probe, among any others plugged in."""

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
    NotRouted,
    PortHeld,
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
    """Wait until `cond()` is truthy, failing the test with `what` after `timeout` s."""
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"timed out after {timeout:g} s: {what}"
        time.sleep(0.1)


def test_listing(probe: Bench) -> None:
    """`list_probes` finds the probe once, with its USB serial, interface count and probe-rs
    selectors; a port no interface is routed to has none."""
    listed = [p for p in list_probes() if p.serial == probe.serial]
    assert len(listed) == 1, f"probe {probe.serial} listed {len(listed)} time(s)"
    client = listed[0]
    with probe.dap() as p:
        assert client.serial == p.dev.serial_number, "serial differs from USB"
        interfaces = p.routes().interfaces
    assert client.selector.endswith(":" + probe.serial), "selector doesn't name the serial"
    assert client.interfaces == interfaces, (
        f"{client.interfaces} interface(s), firmware: {interfaces}"
    )
    fits = {
        "multiprobe": interfaces == len(probe.ports),
        "matrix": 1 < interfaces < len(probe.ports),
    }.get(probe.rig, interfaces == 1)
    assert fits, f"{interfaces} interface(s) on {probe.rig}"
    routes = client.routes()
    for port in probe.ports:
        if client.multi_interface and port.index not in routes:
            with pytest.raises(NotRouted):
                client.port_selector(port.index)
            continue
        selector = client.port_selector(port.index)
        iface = f"-{routes.index(port.index)}" if client.multi_interface else ""
        assert selector == f"1209:0001{iface}:{probe.serial}", f"port {port.index}: {selector}"


def test_status(probe: Bench) -> None:
    """`status` agrees with what the raw commands report, and its deprecated fields with the
    ones they alias."""
    got = find_probe(probe.serial).status()
    with probe.dap() as p:
        assert got.firmware_version == p.info_str(dap.INFO_FIRMWARE_VERSION), "firmware version"
        assert (got.port_count, got.selected_port) == p.port_info(), "ports"
        routes = p.routes()
        features = p.status().features
    assert (got.interfaces, got.routes) == (routes.interfaces, routes.ports), "routes"
    switching = bool(features & dap.FEATURE_PORT_SWITCHING)
    assert got.port_switching == switching, "port switching"
    assert got.multi_interface == bool(features & dap.FEATURE_MULTI_INTERFACE), "multi-interface"
    assert got.multiport_lines == got.port_switching, "multiport_lines alias"
    assert got.multiprobe == got.multi_interface, "multiprobe alias"
    assert got.poll == bool(features & dap.FEATURE_POLL), "poll"
    assert got.polling, "the rig left polling off"


def test_polling_calls(probe: Bench) -> None:
    """`set_polling` switches one or every port and returns what's polled, agreeing with
    `polling()` and the raw report; a bad port raises `InvalidPort` and changes nothing."""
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
    """With polling off, `wait_for_target` fails at once, saying how to turn polling on."""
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


def test_status_per_port(multi_interface_probe: Bench) -> None:
    """`status(port)` asks the interface routed to that port, and `status()` works through a
    free interface while another is held."""
    bench = multi_interface_probe
    client = find_probe(bench.serial)
    first, second, *_ = bench.routes()
    for port in bench.routed():
        assert client.status(port.index).selected_port == port.index, f"port {port.index}"
    with bench.dap(first):
        assert client.status().selected_port != first, "answered through the held interface"
        assert client.status(second).selected_port == second, (
            f"port {second} while port {first} is held"
        )


def test_routes(matrix_probe: Bench) -> None:
    """With more ports than interfaces, `port_selector` raises `NotRouted` for a port no
    interface is on, `select_port` raises `PortHeld` naming the interface on a port, and
    `use_port` moves a free interface to a port and yields its selector."""
    bench = matrix_probe
    client = find_probe(bench.serial)
    routes = client.routes()
    free = next(pt.index for pt in bench.ports if pt.index not in routes)
    with pytest.raises(NotRouted):
        client.port_selector(free)
    with pytest.raises(PortHeld) as held:
        client.select_port(routes[1], interface=0)
    assert held.value.holder == 1, f"holder {held.value.holder}"
    assert client.routes() == routes, "a refused select moved an interface"
    with client.use_port(free) as selector:
        now = client.routes()
        assert free in now, f"port {free} not routed inside use_port: {now}"
        assert selector == client.interface_selector(now.index(free)), selector
        assert selector == client.port_selector(free), "port_selector disagrees"


@pytest.mark.ports
def test_select_round_trip(selecting_probe: Bench) -> None:
    """Every port can be selected and reads back; one past the last raises and changes
    nothing."""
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
    """With one interface per port, `select_port` raises `NoPortSwitching`, naming the port's own
    selector."""
    client = find_probe(multiprobe_probe.serial)
    with pytest.raises(NoPortSwitching, match=client.port_selector(1)):
        client.select_port(1)


def test_busy_while_claimed(probe: Bench) -> None:
    """While another host holds port 0's interface, calls about port 0 raise `ProbeBusy` and
    listing still works."""
    client = find_probe(probe.serial)
    with probe.dap(0):
        assert probe.serial in [p.serial for p in list_probes()], "not listed during a session"
        with pytest.raises(ProbeBusy):
            client.status(0)
    assert client.ports().count >= 1, "unusable once the session ends"


@pytest.mark.ports
def test_lock_blocks_other_clients(probe: Bench) -> None:
    """`use_port` keeps a second client off the port until the block ends, and with several
    interfaces locks only that port."""
    holder = find_probe(probe.serial)
    other = find_probe(probe.serial)
    with holder.use_port(0):
        with pytest.raises(PortInUse), other.use_port(0, timeout=0):
            pass
        if holder.multi_interface:
            with other.use_port(1, timeout=0) as selector:
                assert selector == holder.port_selector(1), "port 1's selector"
    with other.use_port(0, timeout=0):
        pass


def test_port_reset_recovers(probe: Bench) -> None:
    """The port reset behind the timeout retry leaves the probe claimed and answering."""
    client = find_probe(probe.serial)
    with claimed(client.serial, client.usb_path) as session:
        session._port_reset()
        assert session.command(b"\x81")[0] == 0x81, "no answer after a port reset"
    assert client.ports().count >= 1, "unusable after the claim is released"


def test_wait_for_target(probe: Bench) -> None:
    """`wait_for_target` returns each port's board's DPIDR."""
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
    """probe-rs run inside `use_port` with `$PROBE_RS_PROBE` set to its selector always reads
    that port's board, as a deploy script relies on."""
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
            if not client.multi_interface:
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
    """`swdprobe current --json` prints readings with a monitor, and `{"monitor": "none"}` with
    exit status 1 without one."""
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
    """The update-mode device has the probe's serial and USB port, and a reboot back brings
    the same probe with polling at the build's default."""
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
    assert back.routes() == tuple(range(back.interfaces)), "routes not as at boot after the reboot"
    want = [default] * len(probe.ports)
    assert back.polling() == want, f"polling not back to the build's default ({default})"
