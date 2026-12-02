"""Ports: the port info and select vendor commands on every build (on a
multiprobe build, that each interface is fixed to its own port), that each port
reaches its own board, that `probe-rs reset` resets each board, and in lines
mode select while a session is active, that no deselected board answers
alongside the selected one, and that a deselected board is left running and
untouched by traffic and resets on the other ports. Running several ports at
once on a multiprobe build is in test_concurrency.py."""

import pytest

from . import dap
from .rigs import Bench, last_line

pytestmark = pytest.mark.ports

# How hard to look for a second responder: a selection tends to be clean or bad
# throughout, so this takes several of them, each with this many reset + DPIDR rounds.
ISOLATION_SELECTS = 10
ISOLATION_READS = 50
# Bad reads to describe in the assert message; the rest are only counted.
MAX_SAMPLES = 5
# What the lines-mode tests write to each board's RAM word while its core is halted.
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
    """Every port can be selected, reads back as selected, and re-selecting
    the current port succeeds."""
    with selecting_probe.dap() as p:
        count, _ = p.port_info()
        for port in [*range(count), *reversed(range(count))]:
            p.select_port(port)
            assert p.port_info() == (count, port), f"port {port} not selected"
            assert p.port_select(port) == dap.PORT_OK, f"port {port} reselect refused"


def test_fixed_ports(multiprobe_probe: Bench) -> None:
    """Each interface reports its own port as selected; DAP_Vendor2 accepts
    that port and refuses every other one, leaving the interface where it was."""
    bench = multiprobe_probe
    count = len(bench.ports)
    for port in bench.ports:
        with bench.dap(port.index) as p:
            assert p.port_info() == (count, port.index), f"interface {port.index}: port info"
            assert p.port_select(port.index) == dap.PORT_OK, f"interface {port.index}: own port"
            for other in range(count):
                if other != port.index:
                    assert p.port_select(other) == dap.PORT_INVALID, (
                        f"interface {port.index} accepted port {other}"
                    )
            assert p.port_info() == (count, port.index), f"interface {port.index}: moved"


def test_select_while_connected(lines_probe: Bench) -> None:
    """Selecting during an attached session succeeds, drops the session, and a
    fresh attach afterwards reads the board on the new port."""
    bench = lines_probe
    with bench.dap() as p:
        for port in bench.ports:
            p.select_port(port.index)
            p.attach()
        current = bench.ports[-1]
        other = next((pt for pt in bench.ports if pt.dpidr != current.dpidr), bench.ports[0])
        assert p.port_select(other.index) == dap.PORT_OK, "select while connected refused"
        x = p.transfer([(dap.DP_R_DPIDR, None)])
        assert not x.ok or x.resp & dap.PROTOCOL_ERROR == 0, "old session fails uncleanly"
        dpidr = p.attach()
        assert dpidr == other.dpidr, f"DPIDR on port {other.index} is {dpidr:#010x}"


def test_dpidr_per_port(multiport_probe: Bench) -> None:
    """On each port, the DPIDR read is the one of the board on that port."""
    for port in multiport_probe.ports:
        with multiport_probe.dap(port.index) as p:
            got = p.attach()
        assert got == port.dpidr, f"port {port.index} ({port.chip}) reads {got:#010x}"


def test_isolation(lines_probe: Bench) -> None:
    """Once every port has been enabled, only the selected board answers: each
    DPIDR read straight after the reset sequence, where a deselected board
    still alive on the shared lines joins in, reads this board's value, over
    several selections. Boards that answer together read back the OR of their
    DPIDRs, so this can only see a board whose DPIDR differs: a port is
    checked only if some other port's board reads differently."""
    bench = lines_probe
    checked = [pt for pt in bench.ports if any(o.dpidr != pt.dpidr for o in bench.ports)]
    if not checked:
        pytest.skip("every port's board has the same DPIDR")
    bad = 0
    samples: list[str] = []
    with bench.dap() as p:
        for target in checked:
            others = [pt for pt in bench.ports if pt.index != target.index]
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


def resume_all(p: dap.Dap, bench: Bench) -> None:
    """Leave every board running, whatever a failed assert left behind."""
    for port in bench.ports:
        try:
            p.select_port(port.index)
            p.attach()
            p.resume()
        except Exception:  # best effort: the test has already failed or passed
            p.resync()


def test_deselected_undisturbed(lines_probe: Bench) -> None:
    """Lines mode, for each port: halt its board's core and write a RAM
    marker, switch away, attach and read on every other port, switch back: the
    core is still halted and the marker intact, so the deselected board stayed
    powered and the other ports' traffic never reached it."""
    bench = lines_probe
    with bench.dap() as p:
        try:
            for target in bench.ports:
                what = f"port {target.index} ({target.chip})"
                p.select_port(target.index)
                p.attach()
                p.halt()
                original = p.read_word(target.ram)
                p.write_word(target.ram, MARKER)
                assert p.read_word(target.ram) == MARKER, f"{what}: marker not written"
                for other in bench.ports:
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
            resume_all(p, bench)


def test_reset_scope(lines_probe: Bench) -> None:
    """Lines mode: with every board's core halted, DAP_ResetTarget on each
    port in turn. That port's core leaves halt exactly when the reply says
    Execute = 1 (a port without nRESET says 0 and changes nothing), and every
    other core stays halted, so a reset never reaches another board."""
    bench = lines_probe
    with bench.dap() as p:
        try:
            for port in bench.ports:
                p.select_port(port.index)
                p.attach()
                p.halt()
            for port in bench.ports:
                p.select_port(port.index)
                p.attach()
                executed = p.reset_target()
                halted = p.is_halted()
                assert halted == (executed == 0), (
                    f"port {port.index}: Execute {executed}, yet {port.chip} halted {halted}"
                )
                if executed:
                    p.halt()
                for other in bench.ports:
                    if other.index == port.index:
                        continue
                    p.select_port(other.index)
                    p.attach()
                    assert p.is_halted(), (
                        f"reset on port {port.index} (Execute {executed}) "
                        f"un-halted port {other.index} ({other.chip})"
                    )
        finally:
            resume_all(p, bench)


def nvic_priority(irq: int) -> tuple[int, int]:
    """The priority word holding `irq`, and the bit offset of its byte in it."""
    return dap.NVIC_IPR0 + (irq & ~3), (irq & 3) * 8


def mark_for_reset(p: dap.Dap) -> tuple[int, int] | None:
    """Leave a mark that only a system reset removes: give the first disabled
    IRQ a priority it doesn't have. The reset clears it to 0, and booting
    firmware sets it to its own default, so either way the mark is gone; the
    IRQ is disabled, so the core never sees it. Returns (irq, mark), or None if
    no IRQ in 0..31 is both disabled and implemented."""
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
    """On each port, `probe-rs reset` resets the board, whatever
    DAP_ResetTarget's Execute byte says (0 on a port without nRESET, so
    probe-rs has to reset over SWD), and the board answers afterwards.
    probe-rs reads DHCSR until S_RESET_ST clears, so that bit can't show the
    reset; an NVIC mark (`mark_for_reset`) does."""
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
