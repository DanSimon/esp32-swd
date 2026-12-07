"""Tests the probe's nRESET pin, read back through DAP_SWJ_Pins.

They test the probe's pin, not a board leaving reset, so a pad with only a pull-up will do;
see hwtests/README.md for setting one up."""

import time

import pytest

from . import dap
from .rigs import Bench, Port

pytestmark = pytest.mark.nreset

# The most a DAP_SWJ_Pins may take when the pin reaches the asked level at once.
PINS_FAST_S = 0.1


def nreset_ports(bench: Bench) -> list[Port]:
    """Return the ports whose DAP_ResetTarget answers Execute = 1; skip the test if none do."""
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
    """An asserted nRESET is released by DAP_Disconnect, a USB port reset, or another
    DAP_Connect (a host killed while holding reset sends no DAP_Disconnect)."""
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


def test_reset_released_port_switch(switching_probe: Bench) -> None:
    """Moving an interface to another port and back releases an asserted nRESET."""
    bench = switching_probe
    ports = nreset_ports(bench)
    # After nreset_ports, which can move interfaces.
    reachable = bench.reachable()
    checked = [port for port in ports if port in reachable]
    if not checked:
        pytest.skip("no port with nRESET is reachable from interface 0")
    for port in checked:
        other = next(q for q in reachable if q.index != port.index)
        what = f"port {port.index} via port {other.index}"
        with bench.dap() as p:
            p.select_port(port.index)
            p.connect()
            assert not released(p.nreset(0)), f"{what}: asserted nRESET reads high"
            p.select_port(other.index)
            p.select_port(port.index)
            assert released(p.pins()), f"{what}: nRESET still asserted after the switch"


def test_connect_under_reset(probe: Bench) -> None:
    """nRESET asserted after DAP_Connect stays asserted through each of probe-rs's attach
    commands, in order, until the host releases it.

    Replays the commands rather than running probe-rs; see hwtests/README.md."""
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
    """DAP_SWJ_Pins' nRESET bit follows the pin, and a 1 s wait returns as soon as the pin
    reads as asked."""
    for port in nreset_ports(probe):
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            for level in (0, 1, 0, 1):
                start = time.monotonic()
                pins = p.nreset(level, 1_000_000)
                took = time.monotonic() - start
                assert released(pins) == bool(level), f"{what}: nRESET {level} read {pins:#04x}"
                assert took < PINS_FAST_S, f"{what}: nRESET {level} took {took:.3f} s"
