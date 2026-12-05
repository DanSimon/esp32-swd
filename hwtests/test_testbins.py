"""The test programs in `testbins/`: on each port whose chip one of them targets, the
program is built, flashed and run, and its RTT log read back over the probe, which shows
the program boots and runs. The boards are put back in the known state afterwards.
Skips unless the run passes `--testbins`, since it needs cargo and adds a build and a
second known-state flash to the run."""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pytest

from . import known_state
from .rigs import Bench, Port, last_line

pytestmark = [pytest.mark.testbins, pytest.mark.probe_rs]

TESTBINS = Path(__file__).resolve().parent.parent / "testbins"
#: The `--chip` in a testbin's cargo runner, which names the chip it's built for.
_RUNNER_CHIP = re.compile(r'^runner\s*=\s*".*--chip\s+(\S+?)"', re.MULTILINE)
#: How long a testbin build may take: a first one fetches and compiles its dependencies.
BUILD_TIMEOUT_S = 600.0
#: How long one probe-rs command may take.
PROBE_RS_TIMEOUT_S = 60.0
#: How long the RTT log may take to show the boot line and the LED going both ways,
#: covering probe-rs's attach and the restart an nRF52 program does after writing UICR.
LOG_TIMEOUT_S = 30.0
#: How long probe-rs gets to detach after Ctrl-C before it's killed.
DETACH_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class Program:
    """A testbin crate and the probe-rs chip name it's built for."""

    name: str
    chip: str


def testbins() -> list[Program]:
    """Every crate in `testbins/`, with the chip its cargo runner names."""
    found = []
    for config in sorted(TESTBINS.glob("*/.cargo/config.toml")):
        m = _RUNNER_CHIP.search(config.read_text())
        if m is not None:
            found.append(Program(config.parent.parent.name, m[1]))
    return found


@cache
def build(testbin: Program) -> Path:
    """Build `testbin` in release and return its ELF. Cached, so each crate is built
    once a session, whichever rigs run it."""
    env = {k: v for k, v in os.environ.items() if k != "RUSTUP_TOOLCHAIN"}
    out = subprocess.run(
        ["cargo", "build", "--release", "--message-format=json-render-diagnostics"],
        cwd=TESTBINS / testbin.name,
        env=env,
        capture_output=True,
        text=True,
        timeout=BUILD_TIMEOUT_S,
    )
    assert out.returncode == 0, f"{testbin.name}: cargo build: {last_line(out)}"
    for line in out.stdout.splitlines():
        msg = json.loads(line)
        if msg.get("reason") == "compiler-artifact" and msg.get("executable"):
            return Path(msg["executable"])
    raise AssertionError(f"{testbin.name}: cargo build reported no executable")


def rtt_log(bench: Bench, port: Port, elf: Path) -> list[str]:
    """Attach probe-rs to `port`'s running board and collect its RTT log until it has
    shown the boot line and the LED both on and off, or `LOG_TIMEOUT_S` passes. The
    lines seen, in order."""
    lines: list[str] = []
    seen: queue.Queue[str | None] = queue.Queue()
    with bench.client.use_port(port.index) as selector:
        proc = subprocess.Popen(
            ["probe-rs", "attach", "--probe", selector, "--chip", port.chip, str(elf)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert proc.stdout is not None
        stdout = proc.stdout

        def read() -> None:
            for line in stdout:
                seen.put(line.rstrip("\n"))
            seen.put(None)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + LOG_TIMEOUT_S
        try:
            while not complete(lines):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    line = seen.get(timeout=left)
                except queue.Empty:
                    break
                if line is None:
                    break
                lines.append(line)
        finally:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=DETACH_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=DETACH_TIMEOUT_S)
    return lines


def complete(lines: list[str]) -> bool:
    """Whether an RTT log shows the boot line, then the LED both on and off."""
    boot = next((i for i, line in enumerate(lines) if line.endswith(" blinky")), None)
    if boot is None:
        return False
    after = lines[boot + 1 :]
    return any(line.endswith("led on") for line in after) and any(
        line.endswith("led off") for line in after
    )


def _probe_rs(bench: Bench, port: Port, command: str, *args: str) -> None:
    """Run a probe-rs command on `port`'s board, failing the test if it fails."""
    out = bench.probe_rs(
        command, "--chip", port.chip, *args, port=port.index, timeout=PROBE_RS_TIMEOUT_S
    )
    assert out.returncode == 0, (
        f"port {port.index} ({port.chip}): probe-rs {command}: {last_line(out)}"
    )


def test_rtt_log(probe: Bench, request: pytest.FixtureRequest) -> None:
    """Each port's testbin, flashed and reset, logs its boot line and then the LED
    turning on and off over RTT."""
    if not request.config.getoption("--testbins"):
        pytest.skip("the testbins run only with --testbins")
    bench = probe
    by_chip = {t.chip: t for t in testbins()}
    runs = [(port, by_chip[port.chip]) for port in bench.ports if port.chip in by_chip]
    if not runs:
        pytest.skip("no testbin targets a chip on this probe's ports")
    elfs = {t: build(t) for _, t in runs}
    failures = []
    try:
        for port, testbin in runs:
            _probe_rs(bench, port, "download", "--verify", str(elfs[testbin]))
            _probe_rs(bench, port, "reset")
            lines = rtt_log(bench, port, elfs[testbin])
            if not complete(lines):
                tail = "\n    ".join(lines[-10:]) or "(nothing)"
                failures.append(
                    f"port {port.index} ({testbin.name}): the RTT log didn't show the boot line "
                    f"and the LED on and off in {LOG_TIMEOUT_S:g} s; the log ends:\n    {tail}"
                )
    finally:
        boards = [(port, f"port {port.index} ({port.chip})") for port, _ in runs]
        known_state.flash(bench, boards)
        for port, where in boards:
            known_state.check(bench, port, where)
    assert not failures, "\n".join(failures)
