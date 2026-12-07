"""Tests the routes between CMSIS-DAP interfaces and ports, raw through dap.py: what DAP_Vendor1
reports on every build, and, with more ports than interfaces, one interface moving with
DAP_Vendor2 while the others keep their ports, sessions and boards."""

from __future__ import annotations

import time

import pytest

from . import dap
from .rigs import Bench, Port
from .test_clock import FAST_HZ, SLOW_HZ, check_fast, check_slow, sequence_time

pytestmark = pytest.mark.ports

# What the tests write to a board's RAM word while its core is halted.
MARKER = 0x2077_E5ED
# Long enough for several polls (see docs/vendor-commands.md for their interval).
SETTLE_S = 2.0
# Block reads per routed port in the burst an unrouted board must not see.
BURST_READS = 32
# Words per block read in that burst.
BLOCK = 16


def wait_for_target(p: dap.Dap, state: int, timeout: float = SETTLE_S) -> dap.Status | None:
    """Return the first DAP_Vendor3 status whose target reads `state`, or None on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = p.status()
        if status.target == state:
            return status
        time.sleep(0.02)
    return None


def unrouted(bench: Bench, routes: tuple[int, ...]) -> Port:
    """Return the first port no interface is routed to."""
    return next(pt for pt in bench.ports if pt.index not in routes)


def burst(p: dap.Dap, port: Port) -> None:
    """Attach to `port`'s board through `p`, read `BURST_READS` blocks of its flash and
    line-reset it."""
    p.attach()
    for _ in range(BURST_READS):
        x = p.read_block(port.flash, BLOCK)
        assert x.ok, f"port {port.index}: block read {dap.resp_name(x.resp)}"
    p.jtag_to_swd()


def test_port_info_routes(probe: Bench) -> None:
    """Through every interface, DAP_Vendor1 reports the interface count, the asking interface
    and each interface's port, interface n on port n as the rig leaves them, the asking
    interface's being the port field."""
    count = len(probe.ports)
    interfaces = probe.client.interfaces
    for interface in range(interfaces):
        with dap.Dap(probe.serial, iface=interface) as p:
            got_count, port = p.port_info()
            got = p.routes()
        what = f"interface {interface}"
        assert got_count == count, f"{what}: {got_count} port(s)"
        assert (got.interfaces, got.interface) == (interfaces, interface), f"{what}: {got}"
        assert got.ports == tuple(range(interfaces)), f"{what}: routes {got.ports}"
        assert port == got.ports[interface], f"{what}: port {port}, routes {got.ports}"


def test_move_one_interface(matrix_probe: Bench) -> None:
    """DAP_Vendor2 moves only the asking interface: every interface then reports it on the new
    port and the rest where they were, and it reaches the new port's board."""
    bench = matrix_probe
    routes = bench.routes()
    free = unrouted(bench, routes)
    want = (free.index, *routes[1:])
    with dap.Dap(bench.serial, iface=0) as p:
        p.select_port(free.index)
        assert p.routes().ports == want, f"interface 0 moved to port {free.index}"
        assert p.port_info()[1] == free.index, "port field"
        got = p.attach()
        assert got == free.dpidr, f"port {free.index} reads DPIDR {got:#010x}"
    for interface in range(1, len(routes)):
        with dap.Dap(bench.serial, iface=interface) as q:
            assert q.routes().ports == want, f"interface {interface}'s report"


def test_held_port_refused(matrix_probe: Bench) -> None:
    """DAP_Vendor2 refuses a port another interface is on with `PORT_HELD` and one past the last
    with `PORT_INVALID`, and neither moves an interface."""
    bench = matrix_probe
    routes = bench.routes()
    with dap.Dap(bench.serial, iface=0) as p:
        for port in routes[1:]:
            assert p.port_select(port) == dap.PORT_HELD, f"port {port} not refused as held"
        assert p.port_select(len(bench.ports)) == dap.PORT_INVALID, "port == count accepted"
        assert p.routes().ports == routes, "a refused select moved an interface"


def test_move_ends_own_session(matrix_probe: Bench) -> None:
    """A move ends the moving interface's session: its clock goes back to the default, the poll
    finds the new board, and an nRESET it asserted on the old port is released. Another
    interface's session on its own port carries on: its core stays halted and a RAM marker
    intact, read without attaching again."""
    bench = matrix_probe
    routes = bench.routes()
    home, held = bench.ports[routes[0]], bench.ports[routes[1]]
    free = unrouted(bench, routes)
    with dap.Dap(bench.serial, iface=1) as q, dap.Dap(bench.serial, iface=0) as p:
        q.attach()
        q.halt()
        original = q.read_word(held.ram)
        q.write_word(held.ram, MARKER)
        try:
            p.attach()
            has_nreset = p.reset_target() == 1
            p.set_clock(FAST_HZ)
            fast = sequence_time(p)
            p.set_clock(SLOW_HZ)
            slow = sequence_time(p)
            check_slow(slow, fast, f"port {home.index} before the move")
            if has_nreset:
                assert not p.nreset(0) & dap.PIN_NRESET, f"port {home.index}: nRESET not asserted"

            p.select_port(free.index)
            check_fast(sequence_time(p), slow, f"port {free.index} after the move")
            p.jtag_to_swd()
            found = wait_for_target(p, dap.TARGET_PRESENT)
            assert found is not None and found.dpidr == free.dpidr, (
                f"port {free.index}: not present after the move, so the session didn't end"
            )
            p.select_port(home.index)
            if has_nreset:
                assert p.pins() & dap.PIN_NRESET, f"port {home.index}: nRESET still asserted"

            assert q.is_halted(), f"port {held.index}: not halted after interface 0 moved"
            got = q.read_word(held.ram)
            assert got == MARKER, f"port {held.index}: marker is {got:#010x}"
        finally:
            q.write_word(held.ram, original)
            q.resume()


def test_unrouted_board_untouched(matrix_probe: Bench) -> None:
    """A board no interface is routed to sees none of the routed ports' traffic: its core
    stays halted and a RAM marker intact."""
    bench = matrix_probe
    routes = bench.routes()
    home = bench.ports[routes[0]]
    target = unrouted(bench, routes)
    what = f"port {target.index} ({target.chip})"
    with dap.Dap(bench.serial, iface=0) as p:
        p.select_port(target.index)
        p.attach()
        p.halt()
        original = p.read_word(target.ram)
        p.write_word(target.ram, MARKER)
        try:
            p.select_port(home.index)
            burst(p, home)
            for interface, port in enumerate(routes[1:], start=1):
                with dap.Dap(bench.serial, iface=interface) as q:
                    burst(q, bench.ports[port])
            p.select_port(target.index)
            p.attach()
            assert p.is_halted(), f"{what}: not halted any more"
            got = p.read_word(target.ram)
            assert got == MARKER, f"{what}: marker is {got:#010x}"
        finally:
            p.select_port(target.index)
            p.attach()
            p.write_word(target.ram, original)
            p.resume()


def test_moved_target_unknown_then_present(matrix_probe: Bench) -> None:
    """Straight after a move the interface's target reads unknown, since no poll has finished
    on the new board, then present with the new board's DPIDR."""
    bench = matrix_probe
    routes = bench.routes()
    free = unrouted(bench, routes)
    with dap.Dap(bench.serial, iface=0) as p:
        assert wait_for_target(p, dap.TARGET_PRESENT) is not None, f"port {routes[0]}: absent"
        assert p.port_select(free.index) == dap.PORT_OK, f"port {free.index} refused"
        first = p.status()
        assert (first.target, first.dpidr) == (dap.TARGET_UNKNOWN, 0), (
            f"port {free.index}: target {first.target}, DPIDR {first.dpidr:#010x} straight after"
        )
        now = wait_for_target(p, dap.TARGET_PRESENT)
        assert now is not None and now.dpidr == free.dpidr, f"port {free.index}: not present"
