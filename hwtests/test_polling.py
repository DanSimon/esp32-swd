"""Tests the polling switch, DAP_Vendor5, raw through dap.py.

The rig turns polling on everywhere before each test, so each test starts with every port
polled."""

import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from . import dap
from .rigs import Bench

pytestmark = pytest.mark.polling

# Long enough for several polls (see docs/vendor-commands.md for their interval).
SETTLE_S = 2.0
# How long a port with polling off is watched for a reading other than unknown.
WATCH_S = 1.0
# How long a locked-out DP is left alone, for a poll to reach it if one would.
QUIET_S = 1.0
# An action DAP_Vendor5 doesn't have.
BAD_ACTION = 3


def every(bench: Bench) -> int:
    """Return the polling mask with every port's bit set."""
    return (1 << len(bench.ports)) - 1


def wait_for_target(p: dap.Dap, state: int, timeout: float = SETTLE_S) -> dap.Status | None:
    """Return the first DAP_Vendor3 status whose target reads `state`, or None on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = p.status()
        if status.target == state:
            return status
        time.sleep(0.02)
    return None


def targets_seen(p: dap.Dap, secs: float) -> list[int]:
    """Return the target states DAP_Vendor3 reports over `secs`."""
    seen = []
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        seen.append(p.status().target)
        time.sleep(0.02)
    return seen


@contextmanager
def polling_off(p: dap.Dap, port: int) -> Iterator[None]:
    """Turn polling off for `port` through `p` for the block, and back on however it ends."""
    p.polling(port, dap.POLL_OFF)
    try:
        yield
    finally:
        p.polling(port, dap.POLL_ON)


def test_command(probe: Bench) -> None:
    """Off and on change only their port's bit, the every-port value changes them all, and a
    port past the last or an unknown action is refused and changes nothing."""
    full = every(probe)
    count = len(probe.ports)
    with probe.dap() as p:
        assert p.polling() == full, "not every port polled at the start"
        for port in probe.ports:
            bit = 1 << port.index
            assert p.polling(port.index, dap.POLL_REPORT) == full, f"port {port.index}: report"
            assert p.polling(port.index, dap.POLL_OFF) == full & ~bit, f"port {port.index}: off"
            assert p.polling() == full & ~bit, f"port {port.index}: report after off"
            assert p.polling(port.index, dap.POLL_ON) == full, f"port {port.index}: on"
        assert p.polling(dap.EVERY_PORT, dap.POLL_OFF) == 0, "every port off"
        assert p.polling(dap.EVERY_PORT, dap.POLL_ON) == full, "every port on"

        p.polling(0, dap.POLL_OFF)
        state = full & ~1
        for n, action in [
            (count, dap.POLL_OFF),
            (count, dap.POLL_ON),
            (count, dap.POLL_REPORT),
            (0xFE, dap.POLL_ON),
            (0, BAD_ACTION),
            (dap.EVERY_PORT, BAD_ACTION),
        ]:
            what = f"port {n:#04x}, action {action}"
            assert p.polling(n, action) is None, f"{what}: not refused"
            assert p.polling() == state, f"{what}: refused, yet changed the setting"
        p.polling(0, dap.POLL_ON)


def test_switch_through_another_interface(multi_interface_probe: Bench) -> None:
    """Another port's interface can switch a port's polling while a session holds the port's
    own interface, which reads the change back."""
    bench = multi_interface_probe
    full = every(bench)
    ports = bench.routed()
    for n, port in enumerate(ports):
        other = ports[(n + 1) % len(ports)]
        bit = 1 << port.index
        with bench.dap(port.index) as own, bench.dap(other.index) as q:
            own.connect()
            with polling_off(q, port.index):
                assert own.polled() == full & ~bit, f"port {port.index}: own interface's report"
            assert own.polled() == full, f"port {port.index}: not back on"


def test_off_stops_reports(probe: Bench) -> None:
    """With polling off a port's target reads unknown at once and stays so, while other ports,
    on other interfaces, still read present; with it back on, the port reads present again."""
    for port in probe.ports:
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            assert wait_for_target(p, dap.TARGET_PRESENT) is not None, f"{what}: not present"
            with polling_off(p, port.index):
                first = p.status()
                assert (first.target, first.dpidr) == (dap.TARGET_UNKNOWN, 0), (
                    f"{what}: target {first.target}, DPIDR {first.dpidr:#010x} straight after off"
                )
                seen = targets_seen(p, WATCH_S)
                assert set(seen) == {dap.TARGET_UNKNOWN}, f"{what}: read {sorted(set(seen))}"
                if probe.multi_interface:
                    for other in probe.ports:
                        if other.index == port.index:
                            continue
                        with probe.dap(other.index) as q:
                            got = wait_for_target(q, dap.TARGET_PRESENT)
                            assert got is not None and got.dpidr == other.dpidr, (
                                f"port {other.index}: not present with port {port.index} off"
                            )
            after = wait_for_target(p, dap.TARGET_PRESENT)
            assert after is not None and after.dpidr == port.dpidr, f"{what}: not back on"


def test_wire_quiet(probe: Bench) -> None:
    """Check that with polling off a locked-out DP stays silent after `DAP_Disconnect`, and
    that with polling on it answers, so the test can see a poll. Skips when no board's DP
    locks out after a bad-parity request."""
    checked = 0
    for port in probe.ports:
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            p.attach()
            try:
                with polling_off(p, port.index):
                    if not p.lock_out():
                        continue
                    checked += 1
                    p.disconnect()
                    time.sleep(QUIET_S)
                    p.connect()
                    x = p.transfer([(dap.DP_R_DPIDR, None)])
                    assert not x.ok, f"{what}: DP answered with polling off: something reset it"

                p.jtag_to_swd()
                assert p.dp_read(dap.DP_R_DPIDR) == port.dpidr, f"{what}: no DPIDR after reset"
                assert p.lock_out(), f"{what}: didn't lock out a second time"
                p.disconnect()
                time.sleep(QUIET_S)
                p.connect()
                x = p.transfer([(dap.DP_R_DPIDR, None)])
                assert x.ok and x.words == [port.dpidr], (
                    f"{what}: DP silent with polling on ({dap.resp_name(x.resp)}): "
                    "the test can't see a poll"
                )
            finally:
                p.jtag_to_swd()
    if not checked:
        pytest.skip("no board on the bench locks out after a protocol error")


def test_outlasts_sessions(probe: Bench) -> None:
    """Polling off outlasts an attach, a block read, `DAP_Disconnect` and a USB port reset, the
    target reading unknown throughout."""
    full = every(probe)
    for port in probe.ports:
        what = f"port {port.index}"
        bit = 1 << port.index
        with probe.dap(port.index) as p, polling_off(p, port.index):
            assert p.attach() == port.dpidr, f"{what}: attach"
            x = p.read_block(port.flash, 16)
            assert x.ok and x.count == 16, f"{what}: block read {dap.resp_name(x.resp)}"
            p.disconnect()
            assert p.polled() == full & ~bit, f"{what}: polling changed by DAP_Disconnect"
            assert set(targets_seen(p, WATCH_S)) == {dap.TARGET_UNKNOWN}, (
                f"{what}: after disconnect"
            )
            p.port_reset()
            assert p.polled() == full & ~bit, f"{what}: polling changed by a USB port reset"
            assert set(targets_seen(p, WATCH_S)) == {dap.TARGET_UNKNOWN}, f"{what}: after reset"


@pytest.mark.ports
def test_outlasts_port_switch(switching_probe: Bench) -> None:
    """Polling off outlasts a move to another port and back, while the other, polled port
    reads present."""
    bench = switching_probe
    full = every(bench)
    ports = bench.reachable()
    with bench.dap() as p:
        for n, port in enumerate(ports):
            other = ports[(n + 1) % len(ports)]
            what = f"port {port.index}, via port {other.index}"
            p.select_port(port.index)
            with polling_off(p, port.index):
                p.select_port(other.index)
                got = wait_for_target(p, dap.TARGET_PRESENT)
                assert got is not None and got.dpidr == other.dpidr, f"{what}: other not present"
                p.select_port(port.index)
                assert p.polled() == full & ~(1 << port.index), f"{what}: polling changed"
                assert set(targets_seen(p, WATCH_S)) == {dap.TARGET_UNKNOWN}, f"{what}: polled"
            got = wait_for_target(p, dap.TARGET_PRESENT)
            assert got is not None and got.dpidr == port.dpidr, f"{what}: not back on"
