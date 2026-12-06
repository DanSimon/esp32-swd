"""The known state the suite puts every board in before testing: erased, no watchdog
running, and the core idling in a small image built here, at the port's `flash` (past any
boot block, see `chips`). hwtests/README.md#known-state describes the procedure."""

from __future__ import annotations

import struct
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from . import chips, dap
from .rigs import IMAGE_BYTES, Bench, Port, last_line

#: The image's size in words.
IMAGE_WORDS = IMAGE_BYTES // 4
#: The vector table's size in words: the initial SP and the 15 core vectors.
VECTORS = 16
#: The initial stack pointer, above the RAM word the tests write.
STACK_OFFSET = 0x1000
#: `b .` in both halves of a word.
IDLE_LOOP = 0xE7FE_E7FE
#: Multiplies a word's index to give its pattern: odd, so no two words are equal.
PATTERN = 0x9E37_79B1
#: How long a watchdog that outlives an erase gets to fire: the longest watchdog period
#: a board may run (8 s), plus a margin. A longer one isn't caught.
WATCHDOG_OUTLAST_S = 12.0
#: How long one probe-rs command may take.
PROBE_RS_TIMEOUT_S = 60.0
#: Words read per DAP_TransferBlock when checking the image; must fit one packet.
CHECK_BLOCK = 64


def image_words(port: Port) -> list[int]:
    """Return the image for `port`'s board: a vector table whose every entry is the
    idle loop, the loop, and a pattern with a different value in every word."""
    idle = port.flash + 4 * VECTORS
    words = [port.ram + STACK_OFFSET]
    words += [idle | 1] * (VECTORS - 1)  # bit 0: Thumb
    words.append(IDLE_LOOP)
    words += [i * PATTERN & 0xFFFF_FFFF for i in range(len(words), IMAGE_WORDS)]
    return words


def image_bytes(port: Port) -> bytes:
    """Return `image_words` as a binary."""
    words = image_words(port)
    return struct.pack(f"<{len(words)}I", *words)


def download_bytes(port: Port) -> tuple[int, bytes]:
    """Return where in flash probe-rs downloads, and what: the image, behind the
    chip's boot block and erased-flash padding."""
    offset = chips.image_offset(port.chip)
    head = chips.boot_block(port.chip).ljust(offset, b"\xff")
    return port.flash - offset, head + image_bytes(port)


def _probe_rs(bench: Bench, port: Port, where: str, command: str, *args: str) -> None:
    """Run a probe-rs command on `port`'s board, raising if it fails."""
    what = f"{where}: probe-rs {command}"
    try:
        out = bench.probe_rs(
            command,
            "--chip",
            port.chip,
            *args,
            port=port.index,
            timeout=PROBE_RS_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{what}: no result in {PROBE_RS_TIMEOUT_S:.0f} s") from None
    if out.returncode:
        raise RuntimeError(f"{what}: {last_line(out)}")


def _erase(bench: Bench, boards: Sequence[tuple[Port, str]]) -> None:
    """Erase every board completely, opening any debug port that was closed;
    a chip `chips.erase_all` leaves out is left to the download's erase."""
    for port, where in boards:
        if chips.erase_all(port.chip):
            _probe_rs(bench, port, where, "erase", "--allow-erase-all")


def flash(bench: Bench, boards: Sequence[tuple[Port, str]]) -> None:
    """Put every board in the known state and reset it into the image; `boards` pairs
    each port with its name for messages. Every board is erased twice around one shared
    `WATCHDOG_OUTLAST_S` wait: a leftover watchdog keeps counting through the first
    erase and can close the debug port when it fires, which the second reopens."""
    _erase(bench, boards)
    time.sleep(WATCHDOG_OUTLAST_S)
    _erase(bench, boards)
    with tempfile.TemporaryDirectory() as tmp:
        for port, where in boards:
            path = Path(tmp) / f"known-state-{port.index}.bin"
            base, data = download_bytes(port)
            path.write_bytes(data)
            _probe_rs(
                bench,
                port,
                where,
                "download",
                "--binary-format",
                "bin",
                "--base-address",
                hex(base),
                "--verify",
                str(path),
            )
            _probe_rs(bench, port, where, "reset")


def problem(p: dap.Dap, port: Port) -> str | None:
    """Return what's wrong with `port`'s board, read over attached session `p`, or
    None if it's in the known state."""
    want = image_words(port)
    for start in range(0, IMAGE_WORDS, CHECK_BLOCK):
        addr = port.flash + 4 * start
        x = p.expect_ok(p.read_block(addr, CHECK_BLOCK), f"read {addr:#010x}")
        if len(x.words) != CHECK_BLOCK:
            return f"read {addr:#010x} returned {len(x.words)} words, not {CHECK_BLOCK}"
        for i, (got, word) in enumerate(
            zip(x.words, want[start : start + CHECK_BLOCK], strict=True)
        ):
            if got != word:
                return f"flash at {addr + 4 * i:#x} is {got:#010x}, not the image's {word:#010x}"
    dhcsr = p.read_word(dap.DHCSR)
    if dhcsr & dap.DHCSR_S_LOCKUP:
        return f"the core is in lockup (DHCSR {dhcsr:#010x})"
    if dhcsr & dap.DHCSR_S_HALT:
        return f"the core is halted (DHCSR {dhcsr:#010x})"
    return None


def check(bench: Bench, port: Port, where: str) -> None:
    """Attach to `port`'s board and raise unless it's in the known state."""
    try:
        with bench.dap(port.index) as p:
            p.attach()
            wrong = problem(p, port)
    except dap.DapError as e:
        raise RuntimeError(f"{where}: {e}") from None
    if wrong is not None:
        raise RuntimeError(f"{where}: not in the known state after flashing: {wrong}")
