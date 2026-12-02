"""The polling switch (DAP_Vendor5), raw through dap.py: what the command
changes and refuses, that a port with polling off reads unknown and that the
probe leaves its wire alone, and that the setting outlasts host sessions, USB
resets and port switches. The rig turns polling on everywhere before each
test, so each test starts from every port polled."""

import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from . import dap
from .rigs import Bench

pytestmark = pytest.mark.polling

# Long enough for several polls, which run every 100 ms.
SETTLE_S = 2.0
# How long a port with polling off is watched for a reading other than unknown.
WATCH_S = 1.0
# How long a locked-out DP is left alone, for a poll to reach it if one would.
QUIET_S = 1.0
# An action DAP_Vendor5 doesn't have.
BAD_ACTION = 3


def every(bench: Bench) -> int:
    """The mask with a bit for each of the bench's ports."""
    return (1 << len(bench.ports)) - 1


def wait_for_target(p: dap.Dap, state: int, timeout: float = SETTLE_S) -> dap.Status | None:
    """Poll DAP_Vendor3 until the target reads `state`; None if it never does."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = p.status()
        if status.target == state:
            return status
        time.sleep(0.02)
    return None


def targets_seen(p: dap.Dap, secs: float) -> list[int]:
    """The target states DAP_Vendor3 reports over `secs`."""
    seen = []
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        seen.append(p.status().target)
        time.sleep(0.02)
    return seen


@contextmanager
def polling_off(p: dap.Dap, port: int) -> Iterator[None]:
    """Polling off for `port` for the block, sent through `p`, and on again
    after it, pass or fail."""
    p.polling(port, dap.POLL_OFF)
    try:
        yield
    finally:
        p.polling(port, dap.POLL_ON)


def test_command(probe: Bench) -> None:
    """Off and on for one port change only its bit, the every-port value
    changes them all, and no bit past the last port is ever set. A port past
    the last one and an unknown action are refused and change nothing."""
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


def test_switch_through_another_interface(multiprobe_probe: Bench) -> None:
    """On a multiprobe build, a port's polling is switched through another
    port's interface while a session holds the port's own, and the port's own
    interface reads it back."""
    bench = multiprobe_probe
    full = every(bench)
    for port in bench.ports:
        other = bench.ports[(port.index + 1) % len(bench.ports)]
        bit = 1 << port.index
        with bench.dap(port.index) as own, bench.dap(other.index) as q:
            own.connect()
            with polling_off(q, port.index):
                assert own.polled() == full & ~bit, f"port {port.index}: own interface's report"
            assert own.polled() == full, f"port {port.index}: not back on"


def test_off_stops_reports(probe: Bench) -> None:
    """On each port, after polling goes off the target reads unknown at once
    and for a second after, while the other ports of a multiprobe build keep
    reading present. After it goes on again, the port reads present with its
    DPIDR."""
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
                if probe.multiprobe:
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
    """On each port whose DP locks out after a bad-parity request: with
    polling off, a DP locked out before `DAP_Disconnect` still doesn't answer
    a second later, since nothing sent it a line reset. With polling on, the
    same steps find it answering: the poll task's line reset brought it back,
    which shows the test sees a poll. Skips when no board locks out (a DPv1
    DP, such as the nRF52's)."""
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
    """On each port with polling off, an attach and a block read still work,
    and polling stays off after `DAP_Disconnect` and after a USB port reset,
    the target reading unknown throughout."""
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
def test_outlasts_port_switch(lines_probe: Bench) -> None:
    """In lines mode, a port with polling off stays off when another port is
    selected and it is selected again, while a port with polling on reads
    present when selected."""
    bench = lines_probe
    full = every(bench)
    with bench.dap() as p:
        for port in bench.ports:
            other = bench.ports[(port.index + 1) % len(bench.ports)]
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
