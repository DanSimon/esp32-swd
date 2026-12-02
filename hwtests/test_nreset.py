"""nRESET: the probe releases it whenever a host's session ends, and on every
DAP_Connect, yet holds it through a connect under reset; DAP_SWJ_Pins reports
its real level. These need a port with an nRESET pad and a pull-up on it, and
skip every port whose DAP_ResetTarget answers Execute = 0 (no nRESET). They
read the pad back through DAP_SWJ_Pins, so the pad needn't reach the board's
reset: a pad with only a pull-up on it will do, and these tests show the
probe's pin, not a board leaving reset."""

import time

import pytest

from . import dap
from .rigs import Bench, Port

pytestmark = pytest.mark.nreset

# The most a DAP_SWJ_Pins whose pin is already where it's asked to be may take.
PINS_FAST_S = 0.1


def nreset_ports(bench: Bench) -> list[Port]:
    """The ports with an nRESET line (DAP_ResetTarget's Execute = 1); skips
    the test if there are none."""
    ports = []
    for port in bench.ports:
        with bench.dap(port.index) as p:
            if p.reset_target() == 1:
                ports.append(port)
    if not ports:
        pytest.skip("no port has nRESET")
    return ports


def released(pins: int) -> bool:
    return bool(pins & dap.PIN_NRESET)


@pytest.mark.parametrize("end", ["disconnect", "port_reset", "connect"])
def test_reset_released(probe: Bench, end: str) -> None:
    """On each port with nRESET, an asserted nRESET reads low, and reads
    released after DAP_Disconnect, a USB port reset, or another DAP_Connect
    (a host killed while holding reset sends no DAP_Disconnect)."""
    for port in nreset_ports(probe):
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            p.connect()
            assert not released(p.nreset(0)), f"{what}: asserted nRESET reads high"
            if end == "disconnect":
                p.disconnect()
            elif end == "port_reset":
                p.port_reset()
            else:
                p.connect()
            assert released(p.pins()), f"{what}: nRESET still asserted after {end}"


def test_reset_released_port_switch(lines_probe: Bench) -> None:
    """Lines mode: on each port with nRESET, an asserted nRESET reads released
    once another port is selected and this one selected again."""
    for port in nreset_ports(lines_probe):
        other = next(q for q in lines_probe.ports if q.index != port.index)
        what = f"port {port.index} via port {other.index}"
        with lines_probe.dap(port.index) as p:
            p.connect()
            assert not released(p.nreset(0)), f"{what}: asserted nRESET reads high"
            p.select_port(other.index)
            p.select_port(port.index)
            assert released(p.pins()), f"{what}: nRESET still asserted after the switch"


def test_connect_under_reset(probe: Bench) -> None:
    """On each port with nRESET, nRESET asserted after DAP_Connect stays
    asserted through each command of probe-rs's attach, in its order, and is
    released only by the host.

    probe-rs itself (`--connect-under-reset`) isn't run: it sets a reset vector
    catch and waits for the core to halt once it releases nRESET, which takes a
    pad wired to the board's reset."""
    for port in nreset_ports(probe):
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            p.connect()
            assert not released(p.nreset(0)), f"{what}: asserted nRESET reads high"
            steps = [
                (
                    "DAP_SWJ_Clock",
                    lambda: p.command(
                        bytes([dap.DAP_SWJ_CLOCK]) + (1_000_000).to_bytes(4, "little")
                    ),
                ),
                ("DAP_TransferConfigure", p.transfer_configure),
                ("DAP_SWD_Configure", lambda: p.swd_configure(0)),
                ("DAP_HostStatus", lambda: p.command(bytes([dap.DAP_HOST_STATUS, 0, 1]))),
                ("JTAG-to-SWD", p.jtag_to_swd),
                ("DPIDR read", lambda: p.transfer([(dap.DP_R_DPIDR, None)])),
            ]
            for name, step in steps:
                step()
                assert not released(p.pins()), f"{what}: nRESET released by {name}"
            assert released(p.nreset(1)), f"{what}: nRESET doesn't read released"


def test_swj_pins_level(probe: Bench) -> None:
    """On each port with nRESET, DAP_SWJ_Pins' nRESET bit follows the pin: 0
    once asserted, 1 once released, and with a 1 s wait each returns as soon
    as the pin reads as asked."""
    for port in nreset_ports(probe):
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            for level in (0, 1, 0, 1):
                start = time.monotonic()
                pins = p.nreset(level, 1_000_000)
                took = time.monotonic() - start
                assert released(pins) == bool(level), f"{what}: nRESET {level} read {pins:#04x}"
                assert took < PINS_FAST_S, f"{what}: nRESET {level} took {took:.3f} s"
