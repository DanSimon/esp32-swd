"""The current monitor's readings over DAP_Vendor4: that every build answers it,
saying whether it has a monitor, and, on a probe whose monitor is reading, that
the readings are fresh and plausible and tell a halted core from a running one.
The poll task keeps probing the target between host sessions, so it is part of
every reading here."""

import time

import pytest

from . import dap
from .rigs import Bench

pytestmark = pytest.mark.current

# How long a built-in monitor may take to report its first reading: the probe
# retries a missing INA every 1 s, backing off to 2 s.
FIRST_READING_S = 3.0
# Long enough for the probe to take a reading after the target changes state:
# one is taken every ~0.3 s, and the INA228's own averaging covers ~0.1 s.
SETTLE_S = 0.8
# Readings averaged for each side of a comparison.
SAMPLES = 20
# How far the halted and running means must differ, in mA: about half the
# difference on an nRF54L15 board, which measured 2.989 mA running and 2.792 mA
# halted (each with a standard deviation under 0.005 mA over 20 readings).
HALT_MARGIN_MA = 0.1


def reading(probe: Bench) -> dap.Current:
    """The monitor's reading, through a raw session on the probe's (port 0's)
    interface, skipping the test on a build without a monitor and waiting for a
    built-in one to answer."""
    deadline = time.monotonic() + FIRST_READING_S
    while True:
        with probe.dap() as p:
            current = p.current()
        if current.monitor == dap.MONITOR_NONE:
            pytest.skip("the build has no current monitor")
        if current.monitor == dap.MONITOR_READING:
            return current
        assert time.monotonic() < deadline, (
            f"monitor built in but not answering after {FIRST_READING_S:g} s"
        )
        time.sleep(0.2)


def test_answers(probe: Bench) -> None:
    """DAP_Vendor4 answers OK with the whole response on every build, reports
    no monitor exactly when DAP_Vendor3's current-monitor bit is clear, and
    zeroes the age and values when it has no reading."""
    with probe.dap() as p:
        status = p.status()
        current = p.current()
    assert current.status == 0x00, f"status {current.status:#04x}"
    assert current.length >= dap.CURRENT_LEN, f"{current.length} bytes"
    built_in = bool(status.features & dap.FEATURE_CURRENT_MONITOR)
    assert (current.monitor == dap.MONITOR_NONE) == (not built_in), (
        f"monitor state {current.monitor}, feature bit {built_in}"
    )
    assert current.monitor in (dap.MONITOR_NONE, dap.MONITOR_NOT_ANSWERING, dap.MONITOR_READING)
    if current.monitor == dap.MONITOR_NONE:
        assert current.sample == 0, f"sample count {current.sample} with no monitor"
    if current.monitor != dap.MONITOR_READING:
        values = (current.age_ms, current.bus_voltage_mv, current.current_ma, current.power_mw)
        assert values == (0, 0.0, 0.0, 0.0), f"no reading, but {values}"


def test_readings_are_fresh(probe: Bench) -> None:
    """Over a second the sample count goes up by at least two, every reading
    is under a second old, and the bus voltage and current are plausible for
    a board powered through the monitor."""
    first = reading(probe)
    seen = [first]
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        with probe.dap() as p:
            seen.append(p.current())
        time.sleep(0.05)
    assert all(r.monitor == dap.MONITOR_READING for r in seen), "monitor stopped reading"
    gained = (seen[-1].sample - first.sample) % 2**32
    assert gained >= 2, f"sample count went up by {gained} in 1 s"
    assert max(r.age_ms for r in seen) < 1000, f"ages {[r.age_ms for r in seen]}"
    for r in seen:
        assert 1500 <= r.bus_voltage_mv <= 5500, f"bus voltage {r.bus_voltage_mv} mV"
        assert 0 <= r.current_ma <= 500, f"current {r.current_ma} mA"


def test_halted_vs_running(probe: Bench) -> None:
    """Port 0's board, idling in the suite's `b .` loop, draws a different
    current halted than running. C_DEBUGEN stays set for both, so the
    difference is the core and not the debug domain, and each sample is taken
    with the raw session closed, which would otherwise hold the interface."""
    reading(probe)
    port = probe.ports[0].index
    try:
        with probe.dap(port) as p:
            p.attach()
            p.debug_enable()
            assert not p.is_halted(), "core halted before the test"
        time.sleep(SETTLE_S)
        running = probe.current(samples=SAMPLES)
        with probe.dap(port) as p:
            p.attach()
            p.halt()
        time.sleep(SETTLE_S)
        halted = probe.current(samples=SAMPLES)
    finally:
        with probe.dap(port) as p:
            p.attach()
            p.resume()
    r, h = running.current_ma, halted.current_ma
    summary = (
        f"running {r.mean:.4f} mA (sd {r.stddev:.4f}), halted {h.mean:.4f} mA (sd {h.stddev:.4f})"
    )
    print(summary)
    assert abs(r.mean - h.mean) >= HALT_MARGIN_MA, summary
