"""Tests for several ports in use at once on a build with several interfaces, one CMSIS-DAP
session per interface on the port it's routed to: the probe shares one SWD engine between
them a command at a time, and no session may see another's traffic. Ports no interface is
routed to sit these tests out."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

import pytest

from . import dap
from .rigs import Bench, Port, last_line, read_words

pytestmark = pytest.mark.concurrency

# Failures to describe in an assert message; the rest are only counted.
MAX_SAMPLES = 10
# Cortex-M CPUID: every board answers it, and its value tells cores apart.
CPUID = 0xE000_ED00
# The length in words of the block reads, at the start of each port's flash.
BLOCK = 64
# What the held-session tests write to each board's RAM word while its core is halted.
MARKER = 0xC0FFEE42
# DPIDR reads per request on each interface: 1, 2 and 7 response frames, with
# a different set per interface, so a response delivered to the wrong one
# shows as a wrong count.
BATCHES = [[1, 31, 100], [2, 33, 99], [3, 30, 101], [4, 32, 98]]
# A DPIDR read's request header as it goes on the wire, first bit in bit 0:
# start, DP, read, A[3:2] = 0, parity, stop, park.
DPIDR_READ_HEADER = 0xA5
# The cycles a DPIDR read clocks after its header: turnaround, ACK, data and
# parity. A capture's bits sit one cycle early (`Dap.swd_capture`), so the
# turnaround falls off the front: the ACK is bits 0-2 and the data bits 3-34.
DPIDR_READ_CYCLES = 1 + 3 + 32 + 1
# Where `test_split_request` splits the header: every split leaving both pieces at least
# 2 bits long, since a 1-bit DAP_SWJ_Sequence corrupts it by itself (docs/known-issues.md#swd).
HEADER_SPLITS = range(2, 7)


class Failures:
    """Failures counted by port, with the first few described. Safe to use
    from several threads."""

    def __init__(self) -> None:
        self.counts: dict[int, int] = {}
        self.samples: list[str] = []
        self._lock = threading.Lock()

    def add(self, port: int, detail: str) -> None:
        with self._lock:
            self.counts[port] = self.counts.get(port, 0) + 1
            if len(self.samples) < MAX_SAMPLES:
                self.samples.append(f"port {port}: {detail}")

    def check(self, what: str) -> None:
        """Fail if anything was counted, with the counts and samples."""
        total = sum(self.counts.values())
        counts = ", ".join(f"port {p}: {n}" for p, n in sorted(self.counts.items()))
        samples = "".join(f"\n  {s}" for s in self.samples)
        assert total == 0, f"{total} failure(s) in {what} ({counts}){samples}"


@contextmanager
def sessions(bench: Bench, ports: list[Port]) -> Iterator[dict[int, dap.Dap]]:
    """Open a raw session on each port's interface, all at once, and yield them by port."""
    with ExitStack() as stack:
        yield {pt.index: stack.enter_context(bench.dap(pt.index)) for pt in ports}


def run_threads(targets: list[Callable[[], None]]) -> None:
    """Run each target in its own thread, released together, and re-raise the
    first exception one of them raised."""
    errors: list[BaseException] = []
    start = threading.Barrier(len(targets))

    def wrap(target: Callable[[], None]) -> None:
        try:
            start.wait()
            target()
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=wrap, args=(t,)) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]


def dpidr_batch(p: dap.Dap, port: Port, k: int, failures: Failures, what: str) -> None:
    """Send `k` DPIDR reads in one request, counting a failure unless each returns
    the port's DPIDR."""
    import usb.core

    try:
        x = p.transfer([(dap.DP_R_DPIDR, None)] * k)
    except (usb.core.USBError, dap.DapError) as e:
        failures.add(port.index, f"{what}: {e!r}")
        p.recover()
        return
    if not x.ok or x.count != k or any(w != port.dpidr for w in x.words):
        failures.add(port.index, f"{what}: {x.count}/{k} done, {dap.resp_name(x.resp)}")
        p.recover()


def block_read(p: dap.Dap, port: Port, expected: list[int], failures: Failures, what: str) -> None:
    """Read one block at the start of `port`'s flash, counting a failure unless it's
    `expected`."""
    import usb.core

    try:
        x = p.read_block(port.flash, BLOCK)
    except (usb.core.USBError, dap.DapError) as e:
        failures.add(port.index, f"{what}: {e!r}")
        p.recover()
        return
    if not x.ok or x.words != expected:
        failures.add(port.index, f"{what}: block read {dap.resp_name(x.resp)}, {x.count} words")
        p.recover()


def attach_all(ports: list[Port], opened: dict[int, dap.Dap]) -> dict[int, list[int]]:
    """Attach every port's session and return each board's code block, for later reads to
    match."""
    code = {}
    for port in ports:
        p = opened[port.index]
        got = p.attach()
        assert got == port.dpidr, f"port {port.index}: DPIDR {got:#010x}"
        code[port.index] = p.expect_ok(p.read_block(port.flash, BLOCK), "code block").words
    return code


def test_interleaved(multi_interface_probe: Bench) -> None:
    """With every port's session open and one thread taking turns command by command,
    each port's DPIDR batches and block reads always reach its own board."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()
    with sessions(bench, ports) as opened:
        code = attach_all(ports, opened)
        for n in range(200):
            for port in ports:
                p = opened[port.index]
                k = BATCHES[port.index % len(BATCHES)][n % 3]
                dpidr_batch(p, port, k, failures, f"round {n}")
                block_read(p, port, code[port.index], failures, f"round {n}")
    failures.check("200 interleaved rounds")


@pytest.mark.usb
def test_parallel(multi_interface_probe: Bench) -> None:
    """With one thread per port sending DPIDR batches and block reads at once, every
    response comes back complete and right on its own interface."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()
    with sessions(bench, ports) as opened:
        code = attach_all(ports, opened)

        def worker(port: Port) -> Callable[[], None]:
            def run() -> None:
                p = opened[port.index]
                sizes = BATCHES[port.index % len(BATCHES)]
                for n in range(300):
                    dpidr_batch(p, port, sizes[n % 3], failures, f"round {n}")
                    if n % 10 == 0:
                        block_read(p, port, code[port.index], failures, f"round {n}")

            return run

        run_threads([worker(port) for port in ports])
    failures.check("300 parallel rounds per port")


@pytest.mark.probe_rs
def test_parallel_probe_rs(multi_interface_probe: Bench) -> None:
    """`probe-rs read`s running on every port at once all succeed and each reads its
    own board's CPUID."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()
    cpuid = {}
    for port in ports:
        with bench.dap(port.index) as p:
            p.attach()
            cpuid[port.index] = p.read_word(CPUID)

    def loop(port: Port) -> Callable[[], None]:
        def run() -> None:
            for n in range(15):
                out = bench.probe_rs_read(port, CPUID, 1)
                if out.returncode != 0:
                    failures.add(port.index, f"run {n}: {last_line(out)}")
                elif read_words(out.stdout) != [cpuid[port.index]]:
                    failures.add(port.index, f"run {n}: CPUID {read_words(out.stdout)}")

        return run

    run_threads([loop(port) for port in ports])
    failures.check("15 probe-rs runs per port")


def resume(bench: Bench, port: Port, ram: int | None = None) -> None:
    """Put a board's RAM word back and let its core run, in a fresh session; best
    effort."""
    try:
        with bench.dap(port.index) as p:
            p.attach()
            if ram is not None:
                p.write_word(port.ram, ram)
            p.resume()
    except Exception:  # the test has already failed or passed; don't hide that
        pass


def hold(
    bench: Bench,
    ports: list[Port],
    held: Port,
    disturb: Callable[[list[Port]], Callable[[], None]],
    what: str,
) -> None:
    """Halt `held`'s core and write its RAM marker, then keep reading CPUID and the
    marker through that one session, never re-attaching, while `disturb(others)` runs
    in another thread, `others` being the rest of `ports`. Assert every read was right
    and the core is still halted with the marker in place."""
    others = [pt for pt in ports if pt.index != held.index]
    name = f"port {held.index} ({held.chip})"
    original = None
    try:
        with bench.dap(held.index) as p:
            p.attach()
            p.halt()
            cpuid = p.read_word(CPUID)
            original = p.read_word(held.ram)
            p.write_word(held.ram, MARKER)
            done = threading.Event()
            reads = bad = 0

            def keep_reading() -> None:
                nonlocal reads, bad
                while not done.is_set():
                    try:
                        bad += p.read_word(CPUID) != cpuid
                        bad += p.read_word(held.ram) != MARKER
                    except Exception:
                        bad += 1
                        p.resync()
                    reads += 2

            disturber = disturb(others)

            def disturb_then_stop() -> None:
                try:
                    disturber()
                finally:
                    done.set()

            run_threads([keep_reading, disturb_then_stop])
            assert bad == 0, f"{name}: {bad} of {reads} reads bad while {what}"
            assert p.is_halted(), f"{name}: not halted any more after {what}"
            got = p.read_word(held.ram)
            assert got == MARKER, f"{name}: marker is {got:#010x} after {what}"
            p.write_word(held.ram, original)
            p.resume()
    finally:
        resume(bench, held, original)


def test_held_session_survives_traffic(multi_interface_probe: Bench) -> None:
    """A halted session on each port (`hold`) is undisturbed while the other ports
    attach, read blocks and line-reset from their own sessions."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()

    def traffic(others: list[Port]) -> Callable[[], None]:
        def run() -> None:
            with sessions(bench, others) as opened:
                for n in range(30):
                    for port in others:
                        p = opened[port.index]
                        p.attach()
                        for _ in range(4):
                            x = p.read_block(port.flash, BLOCK)
                            if not x.ok:
                                failures.add(port.index, f"round {n}: {dap.resp_name(x.resp)}")
                        p.jtag_to_swd()

        return run

    for held in ports:
        hold(bench, ports, held, traffic, "the other ports attached and read")
    failures.check("the other ports' traffic")


@pytest.mark.probe_rs
def test_held_session_survives_probe_rs(multi_interface_probe: Bench) -> None:
    """A halted session on each port (`hold`) is undisturbed while every other port
    runs `probe-rs read`s, each a full attach and a detach that powers its DP down."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()

    def probe_rs_loops(others: list[Port]) -> Callable[[], None]:
        def loop(port: Port) -> Callable[[], None]:
            def run() -> None:
                for n in range(8):
                    out = bench.probe_rs_read(port, CPUID, 1)
                    if out.returncode != 0:
                        failures.add(port.index, f"run {n}: {last_line(out)}")

            return run

        return lambda: run_threads([loop(port) for port in others])

    for held in ports:
        hold(bench, ports, held, probe_rs_loops, "probe-rs ran on the other ports")
    failures.check("probe-rs on the other ports")


def test_split_sequence(multi_interface_probe: Bench) -> None:
    """A JTAG-to-SWD switch sent a byte at a time, with other ports' traffic between
    the pieces, reaches its own port's wire whole and in order: only the whole sequence
    brings a locked-out DP back. A port whose DP doesn't lock out (DPv1) only adds
    traffic; leaked clock edges are `test_split_request`'s to catch."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()
    pieces = [
        *[(8, b"\xff")] * 7,
        (8, b"\x9e"),
        (8, b"\xe7"),
        *[(8, b"\xff")] * 7,
        (8, b"\x00"),
    ]
    checked = 0
    with sessions(bench, ports) as opened:
        attach_all(ports, opened)
        for target in ports:
            p = opened[target.index]
            others = [pt for pt in ports if pt.index != target.index]
            p.attach()
            if not p.lock_out():
                continue
            checked += 1
            traffic = other_ports_traffic(
                opened, others, failures, f"port {target.index}'s sequence"
            )
            for bits, data in pieces:
                p.swj_sequence(bits, data)
                traffic()
            x = p.transfer([(dap.DP_R_DPIDR, None)])
            if not x.ok or x.words != [target.dpidr]:
                failures.add(target.index, f"after the split sequence: {dap.resp_name(x.resp)}")
                p.recover()
    if not checked:
        pytest.skip("no board on the bench locks out after a protocol error")
    failures.check("split JTAG-to-SWD sequences")


def manual_dpidr_read(
    p: dap.Dap, split_at: int = 8, between: Callable[[], None] = lambda: None
) -> tuple[int, int]:
    """Read DPIDR without DAP_Transfer and return (ACK, data). The request header goes
    out as two DAP_SWJ_Sequence pieces split after bit `split_at`, with `between` run
    after the first; the rest of the read is captured with DAP_SWD_Sequence."""
    p.swj_sequence(split_at, bytes([DPIDR_READ_HEADER & ((1 << split_at) - 1)]))
    between()
    if split_at < 8:
        p.swj_sequence(8 - split_at, bytes([DPIDR_READ_HEADER >> split_at]))
    bits = p.swd_capture(DPIDR_READ_CYCLES)
    p.swj_sequence(8, b"\x00")
    return bits & 0b111, (bits >> 3) & 0xFFFF_FFFF


def other_ports_traffic(
    opened: dict[int, dap.Dap], others: list[Port], failures: Failures, what: str
) -> Callable[[], None]:
    """Return a function that attaches, reads a block and line-resets each of `others`
    in turn."""

    def run() -> None:
        for other in others:
            q = opened[other.index]
            q.attach()
            if not q.read_block(other.flash, BLOCK).ok:
                failures.add(other.index, f"traffic during {what}")
            q.jtag_to_swd()

    return run


def test_split_request(multi_interface_probe: Bench) -> None:
    """Other ports' traffic between the pieces of a hand-sent DPIDR request header puts
    no clock edge on this port's wire: one would clock released (high) SWDIO into the
    header and the DP wouldn't ACK it. Each port first reads DPIDR unsplit, to show the
    framing works."""
    bench = multi_interface_probe
    ports = bench.routed()
    failures = Failures()
    with sessions(bench, ports) as opened:
        attach_all(ports, opened)
        for target in ports:
            p = opened[target.index]
            others = [pt for pt in ports if pt.index != target.index]
            traffic = other_ports_traffic(opened, others, failures, f"port {target.index}'s read")
            p.attach()
            ack, data = manual_dpidr_read(p)
            if (ack, data) != (dap.ACK_OK, target.dpidr):
                failures.add(target.index, f"unsplit: ack {ack}, data {data:#010x}")
                p.recover()
                continue
            for at in HEADER_SPLITS:
                ack, data = manual_dpidr_read(p, at, traffic)
                if (ack, data) != (dap.ACK_OK, target.dpidr):
                    failures.add(
                        target.index, f"split after bit {at}: ack {ack}, data {data:#010x}"
                    )
                    p.recover()
    failures.check("split DPIDR requests")


@pytest.mark.probe_rs
def test_reset_isolation(multi_interface_probe: Bench) -> None:
    """DAP_ResetTarget and `probe-rs reset` on one port leave every other port's core
    halted, read through sessions held open throughout. DAP_ResetTarget un-halts its own
    core exactly when it reports Execute = 1."""
    bench = multi_interface_probe
    routes = bench.routes()
    ports = bench.routed()
    opened = {pt.index: dap.Dap(bench.serial, iface=routes.index(pt.index)) for pt in ports}
    live: set[int] = set()

    def open_halted(port: Port) -> None:
        p = opened[port.index].__enter__()
        live.add(port.index)
        p.attach()
        p.halt()

    try:
        for port in ports:
            open_halted(port)
        for port in ports:
            p = opened[port.index]
            executed = p.reset_target()
            halted = p.is_halted()
            assert halted == (executed == 0), (
                f"port {port.index}: Execute {executed}, yet {port.chip} halted {halted}"
            )
            p.__exit__(None, None, None)
            live.discard(port.index)
            out = bench.probe_rs("reset", "--chip", port.chip, port=port.index, timeout=60)
            assert out.returncode == 0, f"port {port.index}: probe-rs reset: {last_line(out)}"
            for other in ports:
                if other.index != port.index:
                    assert opened[other.index].is_halted(), (
                        f"resets on port {port.index} un-halted port {other.index}"
                    )
            open_halted(port)
    finally:
        for index in live:
            p = opened[index]
            try:
                p.attach()
                p.resume()
            except Exception:  # best effort: the test has already failed or passed
                pass
            p.__exit__(None, None, None)


@pytest.mark.usb
def test_reconfigure_every_interface(multi_interface_probe: Bench) -> None:
    """A SET_CONFIGURATION re-sent while the interfaces' bulk data toggles sit at mixed
    parities resets all of them, as the host resets its own: every interface answers
    its next read."""
    import usb.core
    import usb.util

    bench = multi_interface_probe
    routes = bench.routes()
    ports = bench.routed()
    failures = Failures()
    dev = dap.find(bench.serial)
    assert dev is not None, f"probe {bench.serial} not found"
    opened: dict[int, dap.Dap] = {}
    try:
        for port in ports:
            p = dap.Dap(bench.serial, iface=routes.index(port.index))
            if dev.is_kernel_driver_active(p.iface):
                dev.detach_kernel_driver(p.iface)
            usb.util.claim_interface(dev, p.iface)
            p.dev = dev
            opened[port.index] = p
            p.drain()
            p.attach()
        sizes = [1, 31, 100]
        for n in range(60):
            for port in ports:
                for i in range((n + port.index) % 6):
                    k = sizes[(n + port.index + i) % 3]
                    dpidr_batch(opened[port.index], port, k, failures, f"round {n} before")
            for p in opened.values():
                usb.util.release_interface(dev, p.iface)
            dev.set_configuration()
            for p in opened.values():
                usb.util.claim_interface(dev, p.iface)
            for port in ports:
                p = opened[port.index]
                try:
                    x = p.transfer([(dap.DP_R_DPIDR, None)])
                except (usb.core.USBError, dap.DapError) as e:
                    failures.add(port.index, f"round {n}: no response after it: {e!r}")
                    p.drain()
                    continue
                if not x.ok or x.words != [port.dpidr]:
                    failures.add(port.index, f"round {n}: {dap.resp_name(x.resp)}")
    finally:
        # These sessions bypass Dap's context manager, so end each one here: a
        # session left connected keeps the probe's poll task off its port.
        for p in opened.values():
            try:
                p.disconnect()
            except usb.core.USBError, dap.DapError:
                pass
            try:
                usb.util.release_interface(dev, p.iface)
            except usb.core.USBError:
                pass
        usb.util.dispose_resources(dev)
    failures.check("60 SET_CONFIGURATION rounds")
