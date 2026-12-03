"""The SWD clock sweep: how fast each board on the rig works, and how much faster
that makes reads and flashing. Skips unless the run passes `--clock-sweep`;
add `-rP` to see its results table, which it prints rather than writes.

On each port, at each speed in `SPEEDS`, slowest first: 1000 DPIDR reads, then
1024 random words written to RAM with DAP_TransferBlock and read back, then
64 KiB read from flash (timed, and compared with a read at the default clock). A speed fails at
its first error. A board stops going up after two failed speeds in a row. Then
`probe-rs download` of the suite's image is timed at 1 MHz, 2 MHz and the fastest
speed the board passed at. Only a failure at 2 MHz, the default clock, fails
the test."""

import random
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import usb.core

from . import dap, known_state
from .rigs import Bench, Port, last_line
from .test_clock import SWD_MAX_FREQ_HZ

pytestmark = pytest.mark.clock

#: The speeds swept, slowest first: each is one SPI2 makes exactly. Those above
#: `SWD_MAX_FREQ_HZ` are left out, since the probe runs them at the ceiling; to
#: sweep past it, raise it here and in `lib/src/config.rs` in a local build.
ALL_SPEEDS = (
    100_000,
    500_000,
    1_000_000,
    2_000_000,
    4_000_000,
    5_000_000,
    8_000_000,
    10_000_000,
    11_428_571,
    13_333_333,
    16_000_000,
    20_000_000,
    26_666_666,
    40_000_000,
)
SPEEDS = tuple(hz for hz in ALL_SPEEDS if hz <= SWD_MAX_FREQ_HZ)
#: The probe's default clock, which must pass everywhere.
DEFAULT_HZ = 2_000_000
#: Failed speeds in a row after which a board isn't tried any faster.
GIVE_UP_AFTER = 2
#: DPIDR reads per speed, and per DAP_Transfer.
DPIDR_READS = 1000
DPIDR_BATCH = 100
#: Random words written to RAM and read back per speed, and per DAP_TransferBlock.
RAM_WORDS = 1024
RAM_CHUNK = 64
#: KiB of flash read per speed for its throughput.
FLASH_KIB = 64
#: Words in one KiB, a TAR auto-increment block.
KIB_WORDS = 256
#: The most words one DAP_TransferBlock read answers with (a 512-byte packet).
BLOCK_READ_MAX = 127
#: The speeds `probe-rs download` is timed at, besides the fastest passed.
DOWNLOAD_SPEEDS = (1_000_000, 2_000_000)
#: How long one probe-rs command may take.
PROBE_RS_TIMEOUT_S = 120.0


@dataclass
class Result:
    """One speed on one board: the first error, or the flash read's KiB/s."""

    hz: int
    error: str | None = None
    kib_s: float | None = None


def mhz(hz: int) -> str:
    return f"{hz / 1e6:.3f} MHz"


def read_flash(p: dap.Dap, base: int) -> list[int]:
    """`FLASH_KIB` KiB from `base`: one TAR write per KiB, then block reads of
    at most `BLOCK_READ_MAX` words."""
    words: list[int] = []
    for kib in range(FLASH_KIB):
        p.expect_ok(p.transfer([(dap.AP_W_TAR, base + 1024 * kib)]), "TAR write")
        left = KIB_WORDS
        while left:
            n = min(left, BLOCK_READ_MAX)
            x = p.expect_ok(p.transfer_block_read(dap.AP_R_DRW, n), "flash block read")
            if len(x.words) != n:
                raise dap.DapError(f"flash block read returned {len(x.words)} of {n} words")
            words += x.words
            left -= n
    return words


def ram_round_trip(p: dap.Dap, port: Port, rng: random.Random) -> None:
    """Write `RAM_WORDS` random words at the port's RAM word with block writes,
    read them back with block reads, and raise at the first difference."""
    want = [rng.getrandbits(32) for _ in range(RAM_WORDS)]
    for i in range(0, RAM_WORDS, RAM_CHUNK):
        p.expect_ok(p.transfer([(dap.AP_W_TAR, port.ram + 4 * i)]), "TAR write")
        p.expect_ok(
            p.transfer_block_write(dap.AP_W_DRW, want[i : i + RAM_CHUNK]), "RAM block write"
        )
    for i in range(0, RAM_WORDS, RAM_CHUNK):
        x = p.expect_ok(p.read_block(port.ram + 4 * i, RAM_CHUNK), "RAM block read")
        for j, (got, word) in enumerate(zip(x.words, want[i : i + RAM_CHUNK], strict=True)):
            if got != word:
                addr = port.ram + 4 * (i + j)
                raise dap.DapError(f"RAM at {addr:#x} read {got:#010x}, wrote {word:#010x}")


def try_speed(bench: Bench, port: Port, hz: int, reference: list[int]) -> Result:
    """Run one speed's checks on `port`, in a session of its own."""
    result = Result(hz)
    try:
        with bench.dap(port.index) as p:
            p.set_clock(hz)
            dpidr = p.attach()
            if dpidr != port.dpidr:
                raise dap.DapError(f"DPIDR {dpidr:#010x}, not {port.dpidr:#010x}")
            for _ in range(DPIDR_READS // DPIDR_BATCH):
                x = p.expect_ok(p.transfer([(dap.DP_R_DPIDR, None)] * DPIDR_BATCH), "DPIDR")
                if any(w != port.dpidr for w in x.words):
                    bad = next(w for w in x.words if w != port.dpidr)
                    raise dap.DapError(f"DPIDR read {bad:#010x}")
            p.halt()
            ram_round_trip(p, port, random.Random(hz * 8 + port.index))
            start = time.perf_counter()
            words = read_flash(p, port.flash)
            elapsed = time.perf_counter() - start
            if words != reference:
                at = next(
                    i for i, (a, b) in enumerate(zip(words, reference, strict=True)) if a != b
                )
                raise dap.DapError(
                    f"flash at {port.flash + 4 * at:#x} read {words[at]:#010x}, "
                    f"not {reference[at]:#010x}"
                )
            result.kib_s = FLASH_KIB / elapsed
    except (dap.DapError, usb.core.USBError) as e:
        result.error = str(e)
    return result


def download_time(bench: Bench, port: Port, hz: int, image: Path) -> str:
    """Time `probe-rs download` of the suite's image at `hz`, then reset the
    board into it. `--speed` is in kHz, rounded up so the probe, which rounds
    down, lands on `hz`."""
    speed = str(-(-hz // 1000))
    args = ["--chip", port.chip, "--speed", speed]
    start = time.perf_counter()
    try:
        out = bench.probe_rs(
            "download",
            *args,
            "--binary-format",
            "bin",
            "--base-address",
            hex(port.flash),
            str(image),
            port=port.index,
            timeout=PROBE_RS_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return f"no result in {PROBE_RS_TIMEOUT_S:.0f} s"
    elapsed = time.perf_counter() - start
    reset = bench.probe_rs("reset", "--chip", port.chip, port=port.index)
    if out.returncode:
        return f"failed: {last_line(out)}"
    if reset.returncode:
        return f"{elapsed:.2f} s, then reset failed: {last_line(reset)}"
    return f"{elapsed:.2f} s"


def sweep_port(bench: Bench, port: Port, image: Path) -> tuple[list[Result], list[str]]:
    """Sweep one port and return its results and its lines of the results table.
    Leaves the board as found: RAM put back, core running the suite's image."""
    with bench.dap(port.index) as p:
        p.attach()
        p.halt()
        saved_ram: list[int] = []
        for i in range(0, RAM_WORDS, RAM_CHUNK):
            saved = p.expect_ok(p.read_block(port.ram + 4 * i, RAM_CHUNK), "RAM save")
            saved_ram += saved.words
        reference = read_flash(p, port.flash)

    results: list[Result] = []
    failed_in_a_row = 0
    for hz in SPEEDS:
        result = try_speed(bench, port, hz, reference)
        results.append(result)
        failed_in_a_row = failed_in_a_row + 1 if result.error else 0
        if failed_in_a_row >= GIVE_UP_AFTER:
            break

    with bench.dap(port.index) as p:
        p.attach()
        for i in range(0, RAM_WORDS, RAM_CHUNK):
            p.expect_ok(p.transfer([(dap.AP_W_TAR, port.ram + 4 * i)]), "TAR write")
            p.expect_ok(
                p.transfer_block_write(dap.AP_W_DRW, saved_ram[i : i + RAM_CHUNK]), "RAM restore"
            )
        p.resume()

    name = f"port {port.index} ({port.chip}, DPIDR {port.dpidr:#010x})"
    lines = [name]
    for r in results:
        if r.error:
            lines.append(f"  {mhz(r.hz):>12}  FAIL  {r.error}")
        else:
            lines.append(f"  {mhz(r.hz):>12}  pass  {r.kib_s:7.1f} KiB/s")
    passed = [r.hz for r in results if not r.error]
    fastest = max(passed, default=None)
    lines.append(f"  fastest passed: {mhz(fastest) if fastest else 'none'}")
    for hz in sorted({*DOWNLOAD_SPEEDS, *([fastest] if fastest else [])}):
        lines.append(f"  probe-rs download at {mhz(hz)}: {download_time(bench, port, hz, image)}")
    return results, lines


def test_clock_sweep(probe: Bench, request: pytest.FixtureRequest) -> None:
    """Sweep every port of the rig (see the module docstring) and print the
    results. Fails only if a board fails at the default 2 MHz."""
    if not request.config.getoption("--clock-sweep"):
        pytest.skip("the clock sweep runs only with --clock-sweep")
    table = [f"clock sweep: {probe.rig}, probe {probe.serial}"]
    failed_default = []
    with tempfile.TemporaryDirectory() as tmp:
        for port in probe.ports:
            image = Path(tmp) / f"image-{port.index}.bin"
            image.write_bytes(known_state.image_bytes(port))
            results, lines = sweep_port(probe, port, image)
            table += lines
            if any(r.hz == DEFAULT_HZ and r.error for r in results):
                failed_default.append(port.index)
    print("\n".join(table))
    assert not failed_default, f"ports {failed_default} failed at the default {mhz(DEFAULT_HZ)}"
