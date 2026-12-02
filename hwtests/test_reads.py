"""Reads through the probe, repeated enough to catch intermittent failures:
DP and memory reads over raw CMSIS-DAP (so every ACK is counted, with no host
library retrying behind the test), request and response sizes at USB frame
boundaries, short sessions that hand the wire back and forth with the probe's
poll task, and probe-rs reads as a user would run them.

Memory reads compare each word against the value most reads of that address
returned: the regions read (the start of the target's flash, which holds the
suite's image, and the Cortex-M ROM table) don't change while the tests run."""

import time
from collections import Counter, defaultdict
from typing import Any

import pytest

from . import dap
from .rigs import Bench, last_line, read_words

pytestmark = pytest.mark.reads

# Failures to describe in the assert message per test; the rest are only counted.
MAX_SAMPLES = 10
# The start of the Cortex-M ROM table, read alongside the start of each port's flash.
ROM_TABLE = 0xE00F_F000


class Tally:
    """Counts reads and their failures by port and kind, and keeps the first
    few failures' details for the assert message. Set `port` before each
    port's reads."""

    def __init__(self) -> None:
        self.port = 0
        self.reads = 0
        self.failures: Counter[tuple[int, str]] = Counter()
        self.samples: list[str] = []

    def fail(self, kind: str, detail: str) -> None:
        self.failures[self.port, kind] += 1
        if len(self.samples) < MAX_SAMPLES:
            self.samples.append(f"port {self.port}: {kind}: {detail}")

    def transfer(self, x: dap.Transfer, expected: int, what: str) -> bool:
        """Account for a transfer that should have completed `expected`
        transfers (reads and writes); True if it did. Each word it returned
        counts as a read."""
        self.reads += len(x.words)
        if x.ok and x.count == expected:
            return True
        kind = dap.resp_name(x.resp) if not x.ok else "short"
        self.fail(kind, f"{what}: {x.count}/{expected} done, {dap.resp_name(x.resp)}")
        return False

    def report(self) -> None:
        """Fail on any failure, with the counts by port and kind and the first
        few failures' details."""
        assert self.reads > 0, "no reads happened"
        total = sum(self.failures.values())
        counts = ", ".join(
            f"port {port} {kind}: {n}" for (port, kind), n in sorted(self.failures.items())
        )
        samples = "".join(f"\n  {s}" for s in self.samples)
        assert total == 0, f"{total} failure(s) in {self.reads} reads ({counts}){samples}"


def guarded(tally: Tally, p: dap.Dap, what: str, fn: Any, *args: Any) -> Any:
    """Run `fn(*args)`, counting a USB timeout or a mismatched response as a
    failure and resyncing; returns None then."""
    import usb.core

    try:
        return fn(*args)
    except usb.core.USBTimeoutError:
        tally.fail("usb_timeout", what)
    except dap.DapError as e:
        tally.fail("bad_response", f"{what}: {e}")
    p.recover()
    return None


def check_words(tally: Tally, reads: dict[int, list[int]]) -> None:
    """Count reads of each address that differ from its most common value."""
    for addr, values in sorted(reads.items()):
        ref, _ = Counter(values).most_common(1)[0]
        for v in values:
            if v != ref:
                tally.fail("wrong_value", f"{addr:#010x}: {v:#010x}, mostly {ref:#010x}")


def test_dpidr(probe: Bench) -> None:
    """On each port, 20,000 DPIDR reads, 50 to a DAP_Transfer: every one ACKs
    OK with good parity and reads the board's DPIDR."""
    tally = Tally()
    batch = [(dap.DP_R_DPIDR, None)] * 50
    for port in probe.ports:
        tally.port = port.index
        with probe.dap(port.index) as p:
            got = p.attach()
            assert got == port.dpidr, f"port {port.index}: DPIDR {got:#010x}"
            for i in range(400):
                x = guarded(tally, p, f"batch {i}", p.transfer, batch)
                if x is None:
                    continue
                if not tally.transfer(x, len(batch), f"batch {i}"):
                    p.recover()
                for w in x.words:
                    if w != port.dpidr:
                        tally.fail("wrong_value", f"batch {i}: DPIDR read {w:#010x}")
    tally.report()


def test_memory_single(probe: Bench) -> None:
    """On each port, 40 passes over 1 KiB of code and the ROM table's first 16
    entries, one TAR write + DRW read per word, 20 words to a DAP_Transfer:
    each read is the posted AP read plus the RDBUFF the probe adds to collect
    it."""
    tally = Tally()
    for port in probe.ports:
        addrs = [port.flash + 4 * i for i in range(256)] + [ROM_TABLE + 4 * i for i in range(16)]
        tally.port = port.index
        reads: dict[int, list[int]] = defaultdict(list)
        with probe.dap(port.index) as p:
            p.attach()
            for n in range(40):
                for i in range(0, len(addrs), 20):
                    chunk = addrs[i : i + 20]
                    ops: list[tuple[int, int | None]] = []
                    for a in chunk:
                        ops += [(dap.AP_W_TAR, a), (dap.AP_R_DRW, None)]
                    what = f"pass {n}, {chunk[0]:#x}"
                    x = guarded(tally, p, what, p.transfer, ops)
                    if x is None:
                        continue
                    if not tally.transfer(x, len(ops), what):
                        p.recover()
                    for a, w in zip(chunk, x.words, strict=False):
                        reads[a].append(w)
            check_words(tally, reads)
    tally.report()


# Block lengths: 1 word; 15 and 31, whose 64- and 128-byte responses fill whole
# USB frames (so the probe ends them with a ZLP); 127, whose 512-byte response
# fills the packet (so it doesn't); 126, the most probe-rs asks for; and some in
# between.
BLOCKS = [1, 15, 16, 31, 64, 126, 127]


@pytest.mark.parametrize("words", BLOCKS)
def test_memory_block(probe: Bench, words: int) -> None:
    """On each port, about 10,000 words at the start of its flash read with
    DAP_TransferBlock in blocks of `words`: every block completes and every
    word matches."""
    tally = Tally()
    for port in probe.ports:
        tally.port = port.index
        reads: dict[int, list[int]] = defaultdict(list)
        with probe.dap(port.index) as p:
            p.attach()
            for n in range(max(1, 10_000 // words)):
                # Walk the first 1 KiB so short blocks see different data.
                addr = port.flash + (4 * n * words) % (dap.TAR_INC_BLOCK - 4 * words + 4)
                what = f"block {n} at {addr:#x}"
                x = guarded(tally, p, what, p.read_block, addr, words)
                if x is None:
                    continue
                if not tally.transfer(x, words, what):
                    p.recover()
                for i, w in enumerate(x.words):
                    reads[addr + 4 * i].append(w)
            check_words(tally, reads)
    tally.report()


@pytest.mark.usb
def test_request_lengths(probe: Bench) -> None:
    """On each port, DAP_Transfer requests of every length from 4 to 130 bytes
    (1 to 127 DPIDR reads), each sent as one bulk transfer with no ZLP, as
    probe-rs sends them: each gets its own response, with every read done."""
    import usb.core

    tally = Tally()
    for port in probe.ports:
        tally.port = port.index
        with probe.dap(port.index) as p:
            p.attach()
            for k in range(1, 128):
                ops: list[tuple[int, int | None]] = [(dap.DP_R_DPIDR, None)] * k
                length = len(p.transfer_packet(ops))
                try:
                    x = p.transfer(ops)
                except (usb.core.USBTimeoutError, dap.DapError) as e:
                    tally.fail("no_response", f"{length}-byte request: {e!r}")
                    p.recover()
                    continue
                if tally.transfer(x, k, f"{length}-byte request"):
                    if any(w != port.dpidr for w in x.words):
                        tally.fail("wrong_value", f"{length}-byte request")
                else:
                    p.recover()
    tally.report()


@pytest.mark.usb
def test_reconfigure(probe: Bench) -> None:
    """60 rounds of 0 to 5 DPIDR requests of 1 to 7 frames each way, then
    SET_CONFIGURATION re-sent to the configured probe (as libusb's
    set_configuration() does), then one more read: every request is answered.
    The host resets its bulk data toggles on each SET_CONFIGURATION, so the
    probe must too, or it drops the first packet after an odd number of them.
    This is about USB, not the wire, so it runs on port 0 only."""
    import usb.core

    tally = Tally()
    dpidr = probe.ports[0].dpidr
    # Reads per request: 1, 2 and 7 response frames; 1, 1 and 2 request frames.
    sizes = [1, 31, 100]
    with probe.dap() as p:
        p.attach()
        for n in range(60):
            for i in range(n % 6):
                k = sizes[(n + i) % len(sizes)]
                x = guarded(
                    tally, p, f"round {n}: {k} reads", p.transfer, [(dap.DP_R_DPIDR, None)] * k
                )
                if x is not None and not tally.transfer(x, k, f"round {n}"):
                    p.recover()
            p.reconfigure()
            try:
                x = p.transfer([(dap.DP_R_DPIDR, None)])
            except (usb.core.USBTimeoutError, dap.DapError) as e:
                tally.fail("no_response", f"round {n}: after {n % 6} requests: {e!r}")
                p.port_reset()
                p.recover()
                continue
            if tally.transfer(x, 1, f"round {n}") and x.words[0] != dpidr:
                tally.fail("wrong_value", f"round {n}: DPIDR {x.words[0]:#010x}")
    tally.report()


def test_sessions(probe: Bench) -> None:
    """On each port, 120 short sessions (connect, attach, read 16 words,
    disconnect), 0 to 250 ms apart: between sessions the probe's poll task
    takes the wire, and each new session must still read correctly."""
    tally = Tally()
    gaps = [0.0, 0.03, 0.1, 0.15, 0.25]
    for port in probe.ports:
        tally.port = port.index
        reads: dict[int, list[int]] = defaultdict(list)
        for n in range(120):
            time.sleep(gaps[n % len(gaps)])
            what = f"session {n}"
            try:
                with probe.dap(port.index) as p:
                    got = p.attach()
                    if got != port.dpidr:
                        tally.fail("attach", f"{what}: DPIDR {got:#010x}")
                        continue
                    x = guarded(tally, p, what, p.read_block, port.flash, 16)
                    if x is None:
                        continue
                    tally.transfer(x, 16, what)
                    for i, w in enumerate(x.words):
                        reads[port.flash + 4 * i].append(w)
            except dap.DapError as e:
                tally.fail("attach", f"{what}: {e}")
        check_words(tally, reads)
    tally.report()


@pytest.mark.probe_rs
def test_probe_rs(probe: Bench) -> None:
    """On each port, 30 runs of `probe-rs read` of 4 KiB at the start of its
    flash: every run succeeds, and reads what dap.py reads there."""
    tally = Tally()
    for port in probe.ports:
        tally.port = port.index
        with probe.dap(port.index) as p:
            p.attach()
            expected = []
            for addr in range(port.flash, port.flash + 4096, 256):
                x = p.expect_ok(p.read_block(addr, 64), f"dap.py read at {addr:#x}")
                expected += x.words
        assert len(expected) == 1024, f"port {port.index}: dap.py read {len(expected)} words"
        for n in range(30):
            out = probe.probe_rs_read(port, port.flash, 1024)
            if out.returncode != 0:
                tally.fail("probe_rs", f"run {n}: {last_line(out)}")
                continue
            got = read_words(out.stdout)
            tally.reads += len(got)
            if got != expected:
                diff = next(
                    (i for i, (a, b) in enumerate(zip(got, expected, strict=False)) if a != b), None
                )
                where = f"word {diff}" if diff is not None else f"{len(got)} words"
                tally.fail("wrong_value", f"run {n}: differs from dap.py at {where}")
    tally.report()
