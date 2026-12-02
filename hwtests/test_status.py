"""What the probe says about itself, read raw through dap.py: its MAC-derived
serial, firmware version and DAP_Vendor3 status. The target state comes from
the poll task, which the rig leaves on for every port, so these tests wait for
it to settle rather than assume a reading is fresh. Also that each board is in
the state the rig put it in (`known_state`)."""

import re
import time

import pytest

from . import dap, known_state
from .rigs import Bench

pytestmark = pytest.mark.status

# Long enough for several polls, which run every 100 ms.
SETTLE_S = 2.0


def wait_for_target(p: dap.Dap, state: int, timeout: float = SETTLE_S) -> dap.Status | None:
    """Poll DAP_Vendor3 until the target reads `state`; None if it never does."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = p.status()
        if status.target == state:
            return status
        time.sleep(0.02)
    return None


def test_serial(probe: Bench) -> None:
    """The USB descriptor and DAP_Info report the same serial, the chip's MAC
    as 12 uppercase hex digits."""
    with probe.dap() as p:
        usb_serial = p.dev.serial_number
        assert usb_serial == p.info_str(dap.INFO_SERIAL), "USB and DAP_Info serials differ"
        assert re.fullmatch(r"[0-9A-F]{12}", usb_serial), f"{usb_serial} isn't a MAC"


def test_firmware_version(probe: Bench) -> None:
    """DAP_Info 0x09 returns a dotted version."""
    with probe.dap() as p:
        version = p.info_str(dap.INFO_FIRMWARE_VERSION)
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"version is {version!r}"


def test_layout(probe: Bench) -> None:
    """DAP_Vendor3 answers OK with layout 2, its port-mode bits are the rig's
    build, and the port count is the inventory's. The per-port LED strip bit
    is set on the multiport builds when they have the Neopixel, and never on
    single-port."""
    with probe.dap() as p:
        status = p.status()
        count, _ = p.port_info()
    assert status.status == 0x00, f"status {status.status:#04x}"
    assert status.layout == 2, f"layout {status.layout}"
    lines = bool(status.features & dap.FEATURE_MULTIPORT_LINES)
    multiprobe = bool(status.features & dap.FEATURE_MULTIPROBE)
    assert lines == (probe.rig == "multiport-lines"), f"lines bit {lines} on {probe.rig}"
    assert multiprobe == (probe.rig == "multiprobe"), f"multiprobe bit {multiprobe} on {probe.rig}"
    port_leds = bool(status.features & dap.FEATURE_PORT_LEDS)
    neopixel = bool(status.features & dap.FEATURE_NEOPIXEL)
    want_leds = neopixel and probe.rig != "single-port"
    assert port_leds == want_leds, f"port LEDs bit {port_leds} on {probe.rig} (neopixel {neopixel})"
    assert (count > 1) == (probe.rig != "single-port"), f"{count} port(s) on {probe.rig}"
    assert count == len(probe.ports), f"{count} port(s), the inventory has {len(probe.ports)}"


def test_known_state(probe: Bench) -> None:
    """On each port, flash holds the suite's image and the core is running
    it, neither halted nor in lockup: the state the rig puts each board in
    before its first test."""
    for port in probe.ports:
        with probe.dap(port.index) as p:
            p.attach()
            wrong = known_state.problem(p, port)
        assert wrong is None, f"port {port.index} ({port.chip}): {wrong}"


def test_target_present(probe: Bench) -> None:
    """On each port, the board reads present with its DPIDR, unknown during a
    host session, and present again once the session ends."""
    for port in probe.ports:
        with probe.dap(port.index) as p:
            present = wait_for_target(p, dap.TARGET_PRESENT)
            assert present is not None, f"port {port.index}: never reads present"
            assert present.dpidr == port.dpidr, f"port {port.index}: DPIDR {present.dpidr:#010x}"

            p.connect()
            during = p.status()
            assert during.target == dap.TARGET_UNKNOWN, f"port {port.index}: known in a session"
            assert during.dpidr == 0, f"port {port.index}: DPIDR reported in a session"

            p.disconnect()
            after = wait_for_target(p, dap.TARGET_PRESENT)
            assert after is not None and after.dpidr == port.dpidr, (
                f"port {port.index}: not present after the session"
            )


@pytest.mark.ports
def test_port_switch(lines_probe: Bench) -> None:
    """Switching ports drops what was known about the old board: its DPIDR is
    never reported from the new port, which reads its own board. Needs a pair
    of ports whose DPIDRs differ, to tell the two boards apart."""
    bench = lines_probe
    pairs = [
        (a, next(b for b in bench.ports if b.dpidr != a.dpidr))
        for a in bench.ports
        if any(b.dpidr != a.dpidr for b in bench.ports)
    ]
    if not pairs:
        pytest.skip("every port's board has the same DPIDR")
    with bench.dap() as p:
        for old, new in pairs:
            what = f"port {old.index} -> {new.index}"
            p.select_port(old.index)
            assert wait_for_target(p, dap.TARGET_PRESENT) is not None, f"{what}: not present"

            assert p.port_select(new.index) == dap.PORT_OK, f"{what}: select refused"
            readings = [p.status()]
            first = readings[0]
            assert first.target != dap.TARGET_PRESENT or first.dpidr != old.dpidr, (
                f"{what}: first reading is the old board"
            )
            deadline = time.monotonic() + SETTLE_S / 2
            while time.monotonic() < deadline:
                readings.append(p.status())
            stale = sum(s.target == dap.TARGET_PRESENT and s.dpidr == old.dpidr for s in readings)
            assert stale == 0, f"{what}: old board's DPIDR in {stale} of {len(readings)} readings"

            now = wait_for_target(p, dap.TARGET_PRESENT)
            assert now is not None and now.dpidr == new.dpidr, f"{what}: new board not present"


def test_sessions_are_per_port(multiprobe_probe: Bench) -> None:
    """On a multiprobe build a host session belongs to its own interface: while
    one port's session is connected that port reads unknown and every other
    port keeps reading present with its own DPIDR, and once that session
    disconnects (with the others still held) the port reads present again."""
    bench = multiprobe_probe
    for held in bench.ports:
        with bench.dap(held.index) as p:
            p.connect()
            assert p.status().target == dap.TARGET_UNKNOWN, f"port {held.index}: known in session"
            for other in bench.ports:
                if other.index == held.index:
                    continue
                with bench.dap(other.index) as q:
                    got = wait_for_target(q, dap.TARGET_PRESENT)
                    assert got is not None and got.dpidr == other.dpidr, (
                        f"port {other.index}: not present while port {held.index} is connected"
                    )
                    q.connect()
                    q.disconnect()
            assert p.status().target == dap.TARGET_UNKNOWN, (
                f"port {held.index}: another port's DAP_Disconnect ended its session"
            )
            p.disconnect()
            after = wait_for_target(p, dap.TARGET_PRESENT)
            assert after is not None and after.dpidr == held.dpidr, (
                f"port {held.index}: not present after its session"
            )
