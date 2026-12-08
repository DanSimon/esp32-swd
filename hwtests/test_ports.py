"""Tests the port commands and that each port reaches only its own board.

Several ports in use at once is test_concurrency.py's, and routes between several interfaces
test_routes.py's."""

import pytest

from . import dap
from .rigs import Bench, Port, last_line

pytestmark = pytest.mark.ports

# How hard to look for a second responder. A selection tends to be clean or bad throughout,
# so several selections are tried, each with this many reset + DPIDR rounds.
ISOLATION_SELECTS = 10
ISOLATION_READS = 50
# Bad reads to describe in the assert message; the rest are only counted.
MAX_SAMPLES = 5
# What the port-switching tests write to each board's RAM word while its core is halted.
MARKER = 0x5EEDF00D
# Traffic to run on the other ports while a board is deselected.
DISTURB_WORDS = 256


def test_invalid_port(probe: Bench) -> None:
    """Selecting a port past the count is refused and leaves the selection alone."""
    with probe.dap() as p:
        count, before = p.port_info()
        assert count >= 1, "probe reports no ports"
        assert p.port_select(count) == dap.PORT_INVALID, "port == count accepted"
        assert p.port_select(0xFF) == dap.PORT_INVALID, "port 0xFF accepted"
        assert p.port_info() == (count, before), "selection changed"


def test_round_trip(selecting_probe: Bench) -> None:
    """Every port can be selected and reads back as selected, and re-selecting it succeeds."""
    with selecting_probe.dap() as p:
        count, _ = p.port_info()
        for port in [*range(count), *reversed(range(count))]:
            p.select_port(port)
            assert p.port_info() == (count, port), f"port {port} not selected"
            assert p.port_select(port) == dap.PORT_OK, f"port {port} reselect refused"


def test_fixed_ports(multiprobe_probe: Bench) -> None:
    """With one interface per port, each interface stays on its own port: DAP_Vendor2 refuses
    every other one as held."""
    bench = multiprobe_probe
    count = len(bench.ports)
    for port in bench.ports:
        with bench.dap(port.index) as p:
            assert p.port_info() == (count, port.index), f"interface {port.index}: port info"
            assert p.port_select(port.index) == dap.PORT_OK, f"interface {port.index}: own port"
            for other in range(count):
                if other != port.index:
                    assert p.port_select(other) == dap.PORT_HELD, (
                        f"interface {port.index} accepted port {other}"
                    )
            assert p.port_info() == (count, port.index), f"interface {port.index}: moved"


def test_select_while_connected(switching_probe: Bench) -> None:
    """Selecting during an attached session drops it cleanly, and a fresh attach reads the
    board on the new port."""
    bench = switching_probe
    ports = bench.reachable()
    with bench.dap() as p:
        for port in ports:
            p.select_port(port.index)
            p.attach()
        current = ports[-1]
        other = next((pt for pt in ports if pt.dpidr != current.dpidr), ports[0])
        assert p.port_select(other.index) == dap.PORT_OK, "select while connected refused"
        x = p.transfer([(dap.DP_R_DPIDR, None)])
        assert not x.ok or x.resp & dap.PROTOCOL_ERROR == 0, "old session fails uncleanly"
        dpidr = p.attach()
        assert dpidr == other.dpidr, f"DPIDR on port {other.index} is {dpidr:#010x}"


def test_dpidr_per_port(multiport_probe: Bench) -> None:
    """Each port reads its own board's DPIDR."""
    for port in multiport_probe.ports:
        with multiport_probe.dap(port.index) as p:
            got = p.attach()
        assert got == port.dpidr, f"port {port.index} ({port.chip}) reads {got:#010x}"


def test_isolation(switching_probe: Bench) -> None:
    """No board an interface has left answers alongside the one it's on in the DPIDR read
    after a reset sequence.

    Boards answering together read back the OR of their DPIDRs, so only ports whose board's
    DPIDR differs from another's are checked."""
    bench = switching_probe
    ports = bench.reachable()
    checked = [pt for pt in ports if any(o.dpidr != pt.dpidr for o in bench.ports)]
    if not checked:
        pytest.skip("every port's board has the same DPIDR")
    bad = 0
    samples: list[str] = []
    with bench.dap() as p:
        for target in checked:
            others = [pt for pt in ports if pt.index != target.index]
            for n in range(ISOLATION_SELECTS):
                for other in others:
                    p.select_port(other.index)
                p.select_port(target.index)
                p.connect()
                p.transfer_configure()
                for i in range(ISOLATION_READS):
                    p.jtag_to_swd()
                    x = p.transfer([(dap.DP_R_DPIDR, None)])
                    if x.ok and x.words[0] == target.dpidr:
                        continue
                    bad += 1
                    if len(samples) < MAX_SAMPLES:
                        words = [hex(w) for w in x.words]
                        samples.append(
                            f"port {target.index}, selection {n}, read {i}: "
                            f"{dap.resp_name(x.resp)} {words}"
                        )
    total = len(checked) * ISOLATION_SELECTS * ISOLATION_READS
    detail = "".join(f"\n  {s}" for s in samples)
    assert bad == 0, f"{bad} of {total} first reads bad{detail}"


def resume_all(p: dap.Dap, ports: list[Port]) -> None:
    """Leave every board in `ports` running, whatever a failed assert left behind."""
    for port in ports:
        try:
            p.select_port(port.index)
            p.attach()
            p.resume()
        except Exception:  # best effort: the test has already failed or passed
            p.resync()


def test_deselected_undisturbed(switching_probe: Bench) -> None:
    """A board an interface has left stays powered and untouched by other ports' traffic: its
    core stays halted and a RAM marker intact."""
    bench = switching_probe
    ports = bench.reachable()
    with bench.dap() as p:
        try:
            for target in ports:
                what = f"port {target.index} ({target.chip})"
                p.select_port(target.index)
                p.attach()
                p.halt()
                original = p.read_word(target.ram)
                p.write_word(target.ram, MARKER)
                assert p.read_word(target.ram) == MARKER, f"{what}: marker not written"
                for other in ports:
                    if other.index == target.index:
                        continue
                    p.select_port(other.index)
                    p.attach()
                    for _ in range(DISTURB_WORDS // 16):
                        p.read_block(other.flash, 16)
                    p.jtag_to_swd()
                p.select_port(target.index)
                p.attach()
                assert p.is_halted(), f"{what}: not halted any more"
                got = p.read_word(target.ram)
                assert got == MARKER, f"{what}: marker is {got:#010x}"
                p.write_word(target.ram, original)
                p.resume()
        finally:
            resume_all(p, ports)


def test_reset_scope(switching_probe: Bench) -> None:
    """Through an interface that moves between ports, DAP_ResetTarget resets its own board
    exactly when it answers Execute = 1, and never another board."""
    bench = switching_probe
    ports = bench.reachable()
    with bench.dap() as p:
        try:
            for port in ports:
                p.select_port(port.index)
                p.attach()
                p.halt()
            for port in ports:
                p.select_port(port.index)
                p.attach()
                executed = p.reset_target()
                halted = p.is_halted()
                assert halted == (executed == 0), (
                    f"port {port.index}: Execute {executed}, yet {port.chip} halted {halted}"
                )
                if executed:
                    p.halt()
                for other in ports:
                    if other.index == port.index:
                        continue
                    p.select_port(other.index)
                    p.attach()
                    assert p.is_halted(), (
                        f"reset on port {port.index} (Execute {executed}) "
                        f"un-halted port {other.index} ({other.chip})"
                    )
        finally:
            resume_all(p, ports)


def nvic_priority(irq: int) -> tuple[int, int]:
    """Return the address of the priority word holding `irq`, and its byte's bit offset."""
    return dap.NVIC_IPR0 + (irq & ~3), (irq & 3) * 8


def mark_for_reset(p: dap.Dap) -> tuple[int, int] | None:
    """Mark the first disabled, implemented IRQ with a priority it doesn't have.

    Only a system reset removes the mark (it clears the priority; booting firmware may set
    its own), and the IRQ is disabled so the core never sees it. Return (irq, mark), or None
    if no IRQ in 0..31 qualifies."""
    enabled = p.read_word(dap.NVIC_ISER0)
    for irq in range(32):
        if enabled >> irq & 1:
            continue
        addr, shift = nvic_priority(irq)
        word = p.read_word(addr)
        current = word >> shift & 0xFF
        p.write_word(addr, word | 0xFF << shift)
        implemented = p.read_word(addr) >> shift & 0xFF
        if not implemented:
            continue
        # The highest value the chip implements, or one bit less if that's
        # already the IRQ's priority.
        mark = implemented if current != implemented else implemented & (implemented - 1)
        p.write_word(addr, word & ~(0xFF << shift) | mark << shift)
        return irq, mark
    return None


@pytest.mark.probe_rs
def test_probe_rs_reset(probe: Bench) -> None:
    """`probe-rs reset` resets each board, with or without nRESET, and the board answers after.

    probe-rs clears S_RESET_ST itself, so an NVIC mark (`mark_for_reset`) shows the reset."""
    for port in probe.ports:
        what = f"port {port.index} ({port.chip})"
        with probe.dap(port.index) as p:
            p.attach()
            marked = mark_for_reset(p)
            assert marked is not None, f"{what}: no disabled IRQ to mark"
            irq, mark = marked
            addr, shift = nvic_priority(irq)
            assert p.read_word(addr) >> shift & 0xFF == mark, f"{what}: IRQ {irq} not marked"
        out = probe.probe_rs("reset", "--chip", port.chip, port=port.index, timeout=60)
        assert out.returncode == 0, f"{what}: probe-rs reset: {last_line(out)}"
        with probe.dap(port.index) as p:
            got = p.attach()
            assert got == port.dpidr, f"{what}: reads DPIDR {got:#010x} after the reset"
            prio = p.read_word(addr) >> shift & 0xFF
            assert prio != mark, f"{what}: IRQ {irq} priority still {mark:#04x}: no reset"
