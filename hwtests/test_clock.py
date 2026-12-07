"""Tests DAP_SWJ_Clock, timing the clock on the wire through DAP_SWJ_Sequence round trips."""

import time

import pytest

from . import dap
from .rigs import Bench, Port

pytestmark = pytest.mark.clock

#: The slow clock the timing tests use.
SLOW_HZ = 100_000
#: The fast clock the timing tests contrast with `SLOW_HZ`. Sequences need no answer from
#: the target, so the board's reads needn't work at it.
FAST_HZ = 4_000_000
#: Bits in one timed DAP_SWJ_Sequence, the most one request carries.
SEQUENCE_BITS = 256
#: One timed sequence's wire time at `SLOW_HZ`; no answer can come sooner.
SLOW_WIRE_S = SEQUENCE_BITS / SLOW_HZ
#: Timed sequences per measurement; keeping the fastest leaves out USB scheduling jitter.
TIMED = 20
#: The clocks every port's reads are checked at.
READ_CLOCKS = (100_000, 1_000_000, 2_000_000)
#: Written to each board's RAM word to check a write and a read at each clock.
MARKER = 0xC10C_C10C


def sequence_time(p: dap.Dap) -> float:
    """Return the fastest DAP_SWJ_Sequence round trip, in seconds.

    Leaves the target needing a JTAG-to-SWD switch before its next transfer."""
    best = float("inf")
    for _ in range(TIMED):
        start = time.perf_counter()
        p.swj_sequence(SEQUENCE_BITS, b"\xff" * (SEQUENCE_BITS // 8))
        best = min(best, time.perf_counter() - start)
    return best


def is_slow(t: float) -> bool:
    """Return whether a `sequence_time` is at least the wire time at `SLOW_HZ`.

    A round trip at `FAST_HZ` or the default clock is well under that."""
    return t >= SLOW_WIRE_S


def check_slow(t: float, fast: float, what: str) -> None:
    """Assert `t` is a `SLOW_HZ` sequence time, given `fast`, one at `FAST_HZ` on the same probe.

    It must be at least the wire time, and at least half the wire time above `fast`."""
    assert is_slow(t) and t - fast >= SLOW_WIRE_S / 2, (
        f"{what}: {t * 1e3:.2f} ms per sequence, {fast * 1e3:.2f} ms at "
        f"{FAST_HZ / 1e6:g} MHz; {SLOW_WIRE_S * 1e3:.2f} ms of wire time at "
        f"{SLOW_HZ / 1e3:g} kHz expected"
    )


def check_fast(t: float, slow: float, what: str) -> None:
    """Assert `t` is not a `SLOW_HZ` sequence time, given `slow`, one that is."""
    assert slow - t >= SLOW_WIRE_S / 2, (
        f"{what}: {t * 1e3:.2f} ms per sequence, {slow * 1e3:.2f} ms at "
        f"{SLOW_HZ / 1e3:g} kHz; the clock is still slow"
    )


def reads_at(p: dap.Dap, port: Port, hz: int) -> None:
    """Assert DPIDR and a RAM word write and read back are right at `hz`.

    Restores the RAM word and resumes the core afterwards."""
    p.set_clock(hz)
    what = f"port {port.index} at {hz / 1e3:g} kHz"
    dpidr = p.attach()
    assert dpidr == port.dpidr, f"{what}: DPIDR {dpidr:#010x}, not {port.dpidr:#010x}"
    p.halt()
    original = p.read_word(port.ram)
    try:
        p.write_word(port.ram, MARKER)
        got = p.read_word(port.ram)
        assert got == MARKER, f"{what}: RAM read back {got:#010x}, not {MARKER:#010x}"
    finally:
        p.write_word(port.ram, original)
        p.resume()


@pytest.mark.protocol
def test_zero_refused(probe: Bench) -> None:
    """DAP_SWJ_Clock refuses 0 Hz and accepts any other speed, clamping those out of range."""
    with probe.dap(0) as p:
        assert p.swj_clock(0) == dap.DAP_ERROR, "0 Hz accepted"
        for hz in (1, 50_000, 1_000_000, 0xFFFF_FFFF):
            assert p.swj_clock(hz) == dap.DAP_OK, f"{hz} Hz refused"


def test_clock_changes(probe: Bench) -> None:
    """On each port, sequences at `SLOW_HZ` take their wire time and ones at `FAST_HZ` don't."""
    for port in probe.ports:
        with probe.dap(port.index) as p:
            p.set_clock(FAST_HZ)
            fast = sequence_time(p)
            p.set_clock(SLOW_HZ)
            slow = sequence_time(p)
            p.jtag_to_swd()
        check_slow(slow, fast, f"port {port.index} at {SLOW_HZ / 1e3:g} kHz")


def test_reads_across_range(probe: Bench) -> None:
    """On each port, DPIDR and a RAM write and read back work at every `READ_CLOCKS` speed."""
    for port in probe.ports:
        for hz in READ_CLOCKS:
            with probe.dap(port.index) as p:
                reads_at(p, port, hz)


def test_disconnect_resets_clock(probe: Bench) -> None:
    """DAP_Disconnect puts a slow clock back to the default, within the same open interface."""
    with probe.dap(0) as p:
        p.set_clock(FAST_HZ)
        fast = sequence_time(p)
        p.set_clock(SLOW_HZ)
        slow = sequence_time(p)
        check_slow(slow, fast, f"at {SLOW_HZ / 1e3:g} kHz")
        p.disconnect()
        check_fast(sequence_time(p), slow, "after DAP_Disconnect")
        p.jtag_to_swd()


@pytest.mark.concurrency
def test_sessions_keep_own_clock(multi_interface_probe: Bench) -> None:
    """One interface's slow clock stays slow through traffic on other interfaces' fast ports,
    and the fast ports stay fast."""
    bench = multi_interface_probe
    routes = bench.routes()
    slow_port, *others = bench.routed()
    sessions = {
        port: dap.Dap(bench.serial, iface=interface) for interface, port in enumerate(routes)
    }
    for p in sessions.values():
        p.__enter__()
    try:
        a = sessions[slow_port.index]
        a.set_clock(FAST_HZ)
        fast = sequence_time(a)
        a.set_clock(SLOW_HZ)
        for port in others:
            sessions[port.index].set_clock(FAST_HZ)
        for port in others:
            b = sessions[port.index]
            check_fast(sequence_time(b), SLOW_WIRE_S + fast, f"port {port.index}")
            check_slow(sequence_time(a), fast, f"port {slow_port.index} after port {port.index}")
        for p in sessions.values():
            p.jtag_to_swd()
    finally:
        for p in sessions.values():
            p.__exit__(None, None, None)
