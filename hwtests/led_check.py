"""Check the status LEDs by eye, with polling on and off, since no test can see them: walk
one probe through each state, check what it reports there, say what each LED should show
and ask y/n. Run from this directory with
`uv run --no-project --with-editable ../tools --with pyusb python led_check.py [--serial S]`
(see hwtests/README.md#led-check)."""

from __future__ import annotations

import argparse
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from swdprobe import Probe, SwdProbeError, TargetState, find_probe, list_probes

# Run as a script, this directory is on the path but not the package it belongs to.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hwtests import dap

# Long enough for the poll task to find a target after polling goes on.
SETTLE_S = 2.0
# Long enough for the LEDs to follow a change: one poll pass, plus a render tick.
LED_S = 0.3


@dataclass
class Expect:
    """What the probe should report in a state: the polled ports as a mask,
    and the chosen port's target with its DPIDR (0 unless present)."""

    polled: int
    target: int
    dpidr: int = 0


class Walk:
    """One probe's walk through the LED states, on the port `chosen`."""

    def __init__(self, client: Probe, chosen: int) -> None:
        self.client = client
        self.serial = client.serial
        status = client.status()
        self.count = status.port_count
        self.lines = status.multiport_lines
        self.multiprobe = status.multiprobe
        self.strip = status.port_leds
        self.chosen = chosen
        self.full = (1 << self.count) - 1
        #: The DPIDR each polled port's target reads with polling on, or None if absent.
        self.found: dict[int, int | None] = {}
        self.dpidr = 0
        self.results: list[tuple[str, str | None]] = []
        self.session: dap.Dap | None = None

    def open(self, port: int) -> dap.Dap:
        """Return a raw session reaching `port`'s status: its own interface on
        multiprobe, else the one interface (the selected port, in lines mode)."""
        return dap.Dap(self.serial, iface=port if self.multiprobe else 0)

    def report(self) -> tuple[int, dap.Status]:
        """Return the polled mask and the chosen port's status, through the open
        session if there is one (a one-interface build has no other way in)."""
        if self.session is not None:
            return self.session.polled(), self.session.status()
        with self.open(self.chosen) as p:
            return p.polled(), p.status()

    def color(self, port: int, polled: int, blinking: bool) -> str:
        """Return what `port`'s LED should show."""
        if self.lines and port != self.chosen:
            return "off"
        if polled >> port & 1:
            return "green" if self.found.get(port) is not None else "red"
        if self.session is not None and port == self.chosen:
            return "green, blinking white" if blinking else "solid green"
        return "off"

    def describe(self, polled: int, blinking: bool) -> str:
        """Return every LED's expected look, for the prompt."""
        colors = [self.color(n, polled, blinking) for n in range(self.count)]
        if any(c.startswith(("green", "solid green")) for c in colors):
            onboard = "green, blinking white" if blinking else "green"
        elif "red" in colors:
            onboard = "red"
        else:
            onboard = "off"
        lines = [f"  onboard LED: {onboard}"]
        if self.strip:
            lines += [f"  port {n} LED: {c}" for n, c in enumerate(colors)]
        return "\n".join(lines)

    def state(
        self,
        name: str,
        expect: Expect,
        blinking: bool = False,
        during: Callable[[], AbstractContextManager[object]] = nullcontext,
    ) -> None:
        """Check what the probe reports, then ask about the LEDs while
        `during` runs; record the state's result. The report comes first so
        that `during` can have the open session to itself."""
        time.sleep(LED_S)
        polled, status = self.report()
        wrong = None
        if polled != expect.polled:
            wrong = f"polled ports {polled:#x}, expected {expect.polled:#x}"
        elif (status.target, status.dpidr) != (expect.target, expect.dpidr):
            wrong = (
                f"port {self.chosen} reads target {status.target} DPIDR {status.dpidr:#010x}, "
                f"expected target {expect.target} DPIDR {expect.dpidr:#010x}"
            )
        print(f"\n== {len(self.results) + 1}. {name}")
        if wrong is None:
            print(self.describe(polled, blinking))
            with during():
                looks_right = ask("Do the LEDs look like that?")
            if not looks_right:
                wrong = "the LEDs looked wrong"
        print(f"{'PASS' if wrong is None else 'FAIL'}  {name}" + (f": {wrong}" if wrong else ""))
        self.results.append((name, wrong))

    def polling_on(self) -> Expect:
        """Turn polling on everywhere, wait for the chosen port's target, and return
        what the probe should then report."""
        self.client.set_polling(True)
        deadline = time.monotonic() + SETTLE_S
        while True:
            with self.open(self.chosen) as p:
                status = p.status()
            if status.target == dap.TARGET_PRESENT or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        return Expect(self.full, dap.TARGET_PRESENT, self.dpidr)

    def find_targets(self) -> None:
        """Record what each port's target reads with polling on, and the chosen board's
        DPIDR, read over its own session rather than from the poll."""
        self.client.set_polling(True)
        time.sleep(SETTLE_S)
        ports = [self.chosen] if self.lines else range(self.count)
        for n in ports:
            with self.open(n) as p:
                status = p.status()
            self.found[n] = status.dpidr if status.target == dap.TARGET_PRESENT else None
        with self.open(self.chosen) as p:
            self.dpidr = p.read_dpidr()

    def run(self) -> None:
        self.find_targets()
        if self.found.get(self.chosen) is None:
            raise SystemExit(
                f"port {self.chosen} reads no target with polling on: put a board on it"
            )
        bit = 1 << self.chosen
        unknown = dap.TARGET_UNKNOWN

        self.state("Polling on everywhere", self.polling_on())

        self.client.set_polling(False, self.chosen)
        off_here = Expect(self.full & ~bit, unknown)
        self.state(f"Polling off on port {self.chosen}", off_here)

        if self.count > 1:
            self.client.set_polling(False)
            self.state("Polling off everywhere", Expect(0, unknown))
            rest = 0
        else:
            rest = self.full & ~bit

        with self.open(self.chosen) as p:
            self.session = p
            p.connect()
            self.state(f"A session open on port {self.chosen}", Expect(rest, unknown))

            p.transfer_configure()
            p.jtag_to_swd()
            read = p.dp_read(dap.DP_R_DPIDR)
            if read != self.dpidr:
                self.results.append(("DPIDR reads", f"read {read:#010x}, not {self.dpidr:#010x}"))
                print(f"FAIL  DPIDR reads: read {read:#010x}, not {self.dpidr:#010x}")
            else:
                self.state(
                    "DPIDR reads running",
                    Expect(rest, unknown),
                    blinking=True,
                    during=lambda: Reading(p),
                )

            p.disconnect()
            self.session = None
        self.state("Session closed", Expect(rest, unknown))

        self.state("Polling on everywhere again", self.polling_on())


class Reading:
    """DPIDR reads on `p` in a thread, for as long as the block runs. The
    block must not use `p` meanwhile."""

    def __init__(self, p: dap.Dap) -> None:
        self.p = p
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def loop(self) -> None:
        while not self.stop.is_set():
            self.p.transfer([(dap.DP_R_DPIDR, None)])

    def __enter__(self) -> Reading:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.thread.join()


def ask(question: str) -> bool:
    """Return the y/n answer to `question`, asking again on anything else; end of
    input is no."""
    while True:
        try:
            answer = input(f"{question} [y/n] ").strip().lower()
        except EOFError:
            print()
            return False
        if answer in ("y", "n"):
            return answer == "y"


def restore(client: Probe, found: list[bool]) -> None:
    """Put polling back as it was found."""
    if len(set(found)) == 1:
        client.set_polling(found[0])
    else:
        for port, on in enumerate(found):
            client.set_polling(on, port)


def pick(serial: str | None) -> Probe:
    """Return the probe with `serial`, or the only esp32-swd on USB."""
    if serial is not None:
        return find_probe(serial)
    probes = list_probes()
    if len(probes) != 1:
        found = ", ".join(p.serial for p in probes) or "none"
        raise SystemExit(f"{len(probes)} probes on USB ({found}): pass --serial")
    return probes[0]


def chosen_port(client: Probe) -> int:
    """Return the port to walk through: the selected one in lines mode, where only
    its LED is ever lit; else the first whose target reads present."""
    status = client.status()
    if status.multiport_lines or status.port_count == 1:
        return status.selected_port
    client.set_polling(True)
    time.sleep(SETTLE_S)
    for n in range(status.port_count):
        if client.status(n if status.multiprobe else None).target is TargetState.PRESENT:
            return n
    raise SystemExit("no port reads a target with polling on: put a board on one")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", help="the probe's USB serial (default: the only one on USB)")
    args = parser.parse_args(argv)
    try:
        client = pick(args.serial)
        found = client.polling()
    except SwdProbeError as e:
        print(f"FAIL  can't reach the probe: {e}")
        print("FAIL (1 of 1)")
        return 1
    walk: Walk | None = None
    try:
        walk = Walk(client, chosen_port(client))
        print(f"Probe {client.serial}, port {walk.chosen}. Answer y or n for each state.")
        walk.run()
    except (SwdProbeError, dap.DapError) as e:
        print(f"FAIL  stopped: {e}")
        if walk is not None:
            walk.results.append(("stopped", str(e)))
    finally:
        restore_safely(lambda: restore(client, found))
    results = walk.results if walk is not None else [("stopped", "no walk")]
    failed = sum(wrong is not None for _, wrong in results)
    if failed or not results:
        print(f"FAIL ({failed} of {len(results)})")
        return 1
    print(f"PASS ({len(results)}/{len(results)})")
    return 0


def restore_safely(put_back: Callable[[], None]) -> None:
    """Run `put_back`, reporting rather than raising if the probe is gone."""
    try:
        put_back()
    except SwdProbeError as e:
        print(f"couldn't put polling back: {e}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
