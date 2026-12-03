"""DAP_SWJ_Clock: a request of 0 is refused, the clock a host asks for is the one
on the wire (timed through DAP_SWJ_Sequence, whose duration is all wire time
once USB is subtracted), reads work across the range and at the ceiling, each
multiprobe session keeps its own clock, and DAP_Disconnect puts the default
back."""

import time

import pytest

from . import dap
from .rigs import Bench, Port

pytestmark = pytest.mark.clock

#: The slow clock the timing tests use.
SLOW_HZ = 100_000
#: A fast clock for the timing tests' contrast. Sequences need no answer from the
#: target, so it needn't be a speed the board's reads work at.
FAST_HZ = 4_000_000
#: Bits in one timed DAP_SWJ_Sequence: the most one request carries.
SEQUENCE_BITS = 256
#: One timed sequence's wire time at `SLOW_HZ`, 2.56 ms. No answer can come sooner.
SLOW_WIRE_S = SEQUENCE_BITS / SLOW_HZ
#: Timed sequences per measurement; the fastest is kept, which leaves USB's
#: scheduling jitter out of it.
TIMED = 20
#: The clocks every port's reads are checked at.
READ_CLOCKS = (100_000, 1_000_000, 2_000_000)
#: `SWD_MAX_FREQ_HZ` in `lib/src/config.rs`: the fastest clock a host can ask for.
SWD_MAX_FREQ_HZ = 11_428_571
#: Written to each board's RAM word to check a write and a read at each clock.
MARKER = 0xC10C_C10C


def sequence_time(p: dap.Dap) -> float:
    """The fastest of `TIMED` 256-bit DAP_SWJ_Sequence round trips, in seconds.
    The sequence is a line reset, which leaves the target wanting a JTAG-to-SWD
    switch before its next transfer, which every session here starts with."""
    best = float("inf")
    for _ in range(TIMED):
        start = time.perf_counter()
        p.swj_sequence(SEQUENCE_BITS, b"\xff" * (SEQUENCE_BITS // 8))
        best = min(best, time.perf_counter() - start)
    return best


def is_slow(t: float) -> bool:
    """Whether a `sequence_time` shows the clock at `SLOW_HZ`, not `FAST_HZ`
    or the default: at least its wire time. At `FAST_HZ` the wire time is
    64 µs, and a USB round trip alone is well under 2.56 ms."""
    return t >= SLOW_WIRE_S


def check_slow(t: float, fast: float, what: str) -> None:
    """Assert `t` is a `SLOW_HZ` sequence time, given `fast`, one at `FAST_HZ`
    on the same probe: at least the wire time, and at least half of the wire
    time difference above `fast`."""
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
    """At `hz`: attach, check DPIDR, and write and read back the RAM word with
    the core halted, putting it back and resuming the core after."""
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
    """DAP_SWJ_Clock of 0 Hz answers DAP_ERROR; any other speed DAP_OK,
    including ones below and above the range, which are clamped."""
    with probe.dap(0) as p:
        assert p.swj_clock(0) == dap.DAP_ERROR, "0 Hz accepted"
        for hz in (1, 50_000, 1_000_000, 0xFFFF_FFFF):
            assert p.swj_clock(hz) == dap.DAP_OK, f"{hz} Hz refused"


def test_clock_changes(probe: Bench) -> None:
    """On each port, a 256-bit DAP_SWJ_Sequence at 100 kHz takes at least its
    2.56 ms of wire time, and at 4 MHz well under it."""
    for port in probe.ports:
        with probe.dap(port.index) as p:
            p.set_clock(FAST_HZ)
            fast = sequence_time(p)
            p.set_clock(SLOW_HZ)
            slow = sequence_time(p)
            p.jtag_to_swd()
        check_slow(slow, fast, f"port {port.index} at {SLOW_HZ / 1e3:g} kHz")


def test_reads_across_range(probe: Bench) -> None:
    """On each port, at 100 kHz, 1 MHz and 2 MHz: DPIDR reads right, and a
    word written to RAM reads back."""
    for port in probe.ports:
        for hz in READ_CLOCKS:
            with probe.dap(port.index) as p:
                reads_at(p, port, hz)


def test_reads_at_max(multiport_probe: Bench) -> None:
    """At `SWD_MAX_FREQ_HZ`, DPIDR and a RAM word read right on at least one port.
    How fast a board goes depends on its pull-up and wiring, so not every port
    reaches it; the bench's multiport rigs have boards that do."""
    errors = []
    for port in multiport_probe.ports:
        try:
            with multiport_probe.dap(port.index) as p:
                reads_at(p, port, SWD_MAX_FREQ_HZ)
            return
        except (AssertionError, dap.DapError) as e:
            errors.append(f"port {port.index}: {e}")
    pytest.fail(f"no port works at {SWD_MAX_FREQ_HZ / 1e6:.2f} MHz: " + "; ".join(errors))


def test_disconnect_resets_clock(probe: Bench) -> None:
    """A clock set to 100 kHz is back at the default after DAP_Disconnect,
    within the same open interface."""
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
def test_sessions_keep_own_clock(multiprobe_probe: Bench) -> None:
    """With every port's interface open: the first port at 100 kHz, the rest
    at 4 MHz. After traffic on each other port, the first port's sequences
    still take the 100 kHz wire time, and the others' stay fast."""
    bench = multiprobe_probe
    slow_port, *others = bench.ports
    sessions = {port.index: dap.Dap(bench.serial, iface=port.index) for port in bench.ports}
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
