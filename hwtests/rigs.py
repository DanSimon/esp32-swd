"""Rigs for the hardware tests: one per probe build (single-port,
multiport-lines, multiprobe), each an esp32-swd probe running that build plus
every board placed on its ports, as the machine's probectl inventory records
them. `Bench` hides how a build reaches a port (selecting it, or opening its own
interface), so a test written against ports runs on every build.

Only probes the inventory labels `esp32-swd = "dut"` are used, and each rig
only those with the right port count for its build: one for single-port, more
for the multiport builds. A rig asks each of them which build it runs and
leases the whole probe running its own, so several such probes, one per build,
can be plugged in at once. The probes run whatever firmware was last flashed to
them: flash each with its build from the tree under test before a run, since
these rigs don't build or flash it.

A probe someone else holds isn't asked; if that leaves a rig with no probe known
to run its build, the rig leases the probes of its port count it couldn't ask,
so the run stops naming their holder (or waits for them), and picks among them
once it holds them. The first test on a rig checks each port's board against
the inventory, by DPIDR and device ID, then erases it and flashes it with the
suite's own image (`known_state`), whatever was on it before.

The tests expect every port polled, so a rig turns polling on everywhere before
its first test and again after each one, and puts back the setting it found
when the session releases the probe."""

from __future__ import annotations

import re
import subprocess
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache

import probectl
from probectl import Pick, ProbeTarget, Resource, describe_holder
from pytest_hwi import BenchRig, BenchWarning, WrongBoard
from pytest_hwi.bench import session_bench
from swdprobe import CurrentStats, Probe, ProbeBusy, Status, SwdProbeError, list_probes

from . import chips, dap

#: The project the rigs find their probe and lease it under, in the probectl inventory.
PROJECT = "esp32-swd"
#: The label (for `PROJECT`) of a probe these tests may flash, reboot and drive.
PROBE_PROFILE = "dut"
#: The RAM word a port's lines-mode and multiprobe tests scribble on (and restore).
#: Every chip the suite has run on has RAM there.
DEFAULT_RAM = 0x2000_0000
#: The size of the suite's image (`known_state`), and the most any test reads from flash.
IMAGE_BYTES = 4096
#: A probe-rs `chip info` memory region line: `NVM: 0x08000000..0x08010000 (64.0 KiB)`.
_REGION = re.compile(r"^\s*(\w+):\s+0x([0-9a-fA-F]+)\.\.0x([0-9a-fA-F]+)")


@cache
def flash_base(chip: str) -> int:
    """Where the suite's image goes in `chip`'s flash: the start of the first
    NVM region in probe-rs's memory map for it that holds the image, so it's
    where `probe-rs download` accepts it, past any boot block the chip needs
    there (`chips.image_offset`). Raises, naming the chip, if there's none, or
    if it isn't on a TAR auto-increment boundary (block reads from it would
    wrap)."""
    try:
        out = subprocess.run(
            ["probe-rs", "chip", "info", chip], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"chip {chip}: probe-rs chip info: {e}") from None
    if out.returncode:
        raise RuntimeError(f"chip {chip}: probe-rs chip info: {last_line(out)}")
    for line in out.stdout.splitlines():
        m = _REGION.match(line)
        if m is None or m[1] != "NVM":
            continue
        start, end = int(m[2], 16) + chips.image_offset(chip), int(m[3], 16)
        if end - start < IMAGE_BYTES:
            continue
        if start % dap.TAR_INC_BLOCK:
            raise RuntimeError(
                f"chip {chip}: flash starts at {start:#x}, not a multiple of {dap.TAR_INC_BLOCK:#x}"
            )
        return start
    raise RuntimeError(
        f"chip {chip}: probe-rs lists no flash region of {IMAGE_BYTES} bytes or more"
    )


@dataclass(frozen=True)
class Port:
    """The board on one probe port: its probe-rs chip name and the DPIDR an
    attach reads, where its main flash starts (where the suite's image goes,
    and where tests read code), plus a RAM word tests may overwrite while the
    core is halted (and restore)."""

    index: int
    chip: str
    dpidr: int
    flash: int
    ram: int = DEFAULT_RAM


def build_name(status: Status) -> str:
    """The rig name of the build a probe reports running."""
    if status.multiprobe:
        return "multiprobe"
    if status.multiport_lines:
        return "multiport-lines"
    return "single-port"


def serial_of(probe: probectl.Probe) -> str:
    """The USB serial in an inventory probe's `VID:PID:SERIAL` selector."""
    return probe.selector.rsplit(":", 1)[-1].upper()


def usb_probe(probe: probectl.Probe) -> Probe | None:
    """The esp32-swd on USB that is the inventory's `probe`, or None."""
    serial = serial_of(probe)
    return next((p for p in list_probes() if p.serial.upper() == serial), None)


#: Each present `dut` probe in the inventory, by name, as the scan found it.
_probes: dict[str, probectl.Probe] = {}
#: Each `dut` probe's build, by inventory name, once asked. A probe's build
#: doesn't change during a session, and asking means claiming the probe, so
#: each one is asked once.
_builds: dict[str, Status] = {}
#: `dut` probes the scan didn't ask, and why: someone held a lease on them, or
#: another client had them claimed. They aren't asked again before this session
#: holds them, so a probe another session is testing stays alone.
_unasked: dict[str, str] = {}


def _scan_builds() -> None:
    """Ask each present `dut` probe not yet asked which build it runs. Probes
    with a port leased by someone else are left alone; nothing else on USB is
    touched, and no target is."""
    bench = session_bench()
    held = bench.status()
    for probe in bench.find_probes(PROJECT, PROBE_PROFILE):
        if probe.name in _builds or probe.name in _unasked or not bench.is_present(probe):
            continue
        _probes[probe.name] = probe
        holders = [h for name, h in held if name.startswith(f"port/{probe.name}.")]
        if holders:
            _unasked[probe.name] = f"leased by {describe_holder(holders[0])}"
            continue
        found = usb_probe(probe)
        if found is None:
            _unasked[probe.name] = "probe-rs lists it, but it isn't an esp32-swd in CMSIS-DAP mode"
            continue
        try:
            _builds[probe.name] = found.status()
        except ProbeBusy as e:
            _unasked[probe.name] = str(e)


def _ask(probe: probectl.Probe) -> Status:
    """The build `probe` runs, asking it now (once this session holds it) if
    the scan couldn't."""
    if probe.name not in _builds:
        found = usb_probe(probe)
        if found is None:
            raise RuntimeError(
                f"probe {probe.name} ({probe.selector}) isn't on USB in CMSIS-DAP mode"
            )
        _builds[probe.name] = found.status()
        _unasked.pop(probe.name, None)
    return _builds[probe.name]


def _known_builds() -> str:
    """What's known of each `dut` probe's build, for messages and the rig
    listing (`probe-a runs multiprobe; probe-b not asked (leased by …)`)."""
    parts = [f"{name} runs {build_name(status)}" for name, status in sorted(_builds.items())]
    parts += [f"{name} not asked ({why})" for name, why in sorted(_unasked.items())]
    return "; ".join(parts)


@dataclass(frozen=True)
class Plan:
    """What a rig leases for the session, worked out once from the build scan:
    the one `dut` probe known to run its build (`known`), else every `dut`
    probe the scan couldn't ask, to pick from once they're held. `problem`
    says why there's nothing to lease, and `here` is the rig's `available()`."""

    probes: tuple[str, ...]
    here: bool | None
    known: bool = False
    problem: str | None = None


class ProbeRig(BenchRig["Bench"]):
    """The `dut` probe running one build, with the boards placed on it.
    `matches` picks the build out of a probe's status; only the port mode
    decides it. Only `dut` probes whose inventory port count fits the build
    are considered: one port if `multiport` is false, several if it's true.
    The rig leases that probe, all its ports, by name. If no `dut` probe is
    known to run the build because one couldn't be asked (someone else held
    it, say), it leases those of the right port count it couldn't ask, so the
    run waits for or names their holders, and `detect` asks them which build
    they run."""

    def __init__(
        self, name: str, matches: Callable[[Status], bool], multiport: bool, description: str
    ) -> None:
        super().__init__(
            name,
            project=PROJECT,
            probe_profile=PROBE_PROFILE,
            description=description,
            settle_s=2.0,
        )
        self.matches = matches
        self.multiport = multiport
        #: The session's plan, from the first `available` or `resources`.
        self._plan: Plan | None = None
        #: What the session's lease got for each probe in the plan, by name.
        self._candidates: dict[str, Pick] = {}
        #: DPIDRs `verify` read, by board name, for boards the inventory has none for.
        self._read: dict[str, int] = {}
        #: Which ports were polled when the session first used the probe, to put back.
        self._found_polling: list[bool] | None = None

    @property
    def label(self) -> str:
        """The inventory label of the probes the rig uses."""
        return f"{PROJECT}={PROBE_PROFILE}"

    def fits(self, name: str) -> bool:
        """Whether the scanned `dut` probe `name` has the port count of this
        rig's build, so a probe wired for another build is never picked, even
        before it's asked which build it runs."""
        probe = _probes.get(name)
        return probe is not None and (probe.ports > 1) == self.multiport

    def plan(self) -> Plan:
        """The session's plan: worked out on first use, then kept until the
        lease is released, so `resources` and `leased` agree on it."""
        if self._plan is None:
            _scan_builds()
            running = sorted(
                name for name, status in _builds.items() if self.fits(name) and self.matches(status)
            )
            unasked = sorted(name for name in _unasked if self.fits(name))
            if len(running) == 1:
                self._plan = Plan((running[0],), True, known=True)
            elif running:
                self._plan = Plan(
                    (),
                    None,
                    problem=f"several {self.label} probes run the {self.name} build: {', '.join(running)}",
                )
            elif unasked:
                self._plan = Plan(tuple(unasked), None)
            else:
                known = _known_builds() or "none is on USB"
                self._plan = Plan(
                    (),
                    False,
                    problem=f"no {self.label} probe {self._ports_text()} runs the "
                    f"{self.name} build ({known})",
                )
        return self._plan

    def _ports_text(self) -> str:
        """The port count this rig's probes have, for messages."""
        return "with several ports" if self.multiport else "with one port"

    def resources(self) -> list[Resource]:
        """Every probe in the plan, whole."""
        return [ProbeTarget(name) for name in self.plan().probes]

    def available(self) -> bool | None:
        """True when one `dut` probe on USB runs this build. None when that
        isn't known, so the run selects the rig and the lease or `detect` says
        why: a `dut` probe couldn't be asked, or several run the build. Else
        False."""
        if not super().available():
            return False
        return self.plan().here

    def leased(self, lease: probectl.Lease | None) -> None:
        """Take the plan's probes from the session's lease, and the rig's own
        if it's known; forget the plan and the DPIDRs read once released."""
        self._read = {}
        if lease is None:
            self._restore_polling()
            self._plan = None
            self._candidates = {}
            self._pick = None
            return
        plan = self.plan()
        self._candidates = {
            name: lease.picks[ProbeTarget(name)]
            for name in plan.probes
            if ProbeTarget(name) in lease.picks
        }
        self._pick = self._candidates.get(plan.probes[0]) if plan.known else None

    def _poll_everywhere(self, client: Probe) -> None:
        """Turn polling on for every port, noting first (once a session) which
        ports were polled, for `_restore_polling`."""
        if self._found_polling is None:
            self._found_polling = client.polling()
        client.set_polling(True)

    def _restore_polling(self) -> None:
        """Put polling back as the session found it, on the probe it used. A
        probe that has gone from USB keeps whatever it has, with a warning."""
        found, self._found_polling = self._found_polling, None
        if found is None or self._pick is None:
            return
        client = usb_probe(self.probe)
        try:
            if client is None:
                raise RuntimeError("it isn't on USB")
            if len(set(found)) == 1:
                client.set_polling(found[0])
            else:
                for port, on in enumerate(found):
                    client.set_polling(on, port)
        except (RuntimeError, SwdProbeError) as e:
            warnings.warn(
                f"rig {self.name}: couldn't put polling back on probe {self.probe.name} "
                f"({', '.join('on' if on else 'off' for on in found)}): {e}",
                BenchWarning,
                stacklevel=2,
            )

    def _choose(self) -> Pick:
        """Of the leased probes the scan couldn't ask, the one running this
        build, asking each now that the session holds it."""
        mine, found = [], []
        for name, pick in sorted(self._candidates.items()):
            try:
                status = _ask(pick.probe)
            except (RuntimeError, SwdProbeError) as e:
                found.append(f"{name}: {e}")
                continue
            found.append(f"{name} runs {build_name(status)}")
            if self.matches(status):
                mine.append(name)
        if len(mine) == 1:
            return self._candidates[mine[0]]
        if mine:
            raise RuntimeError(
                f"several {self.label} probes run the {self.name} build: {', '.join(mine)}"
            )
        raise RuntimeError(f"no {self.label} probe runs the {self.name} build ({'; '.join(found)})")

    def _boards(self) -> list[probectl.Board]:
        """The boards on the leased probe's ports, in port order. Every port
        needs one."""
        boards = self.boards
        missing = [self.probe.port_name(n) for n in range(self.probe.ports) if n not in boards]
        if missing:
            raise RuntimeError(
                f"no board is placed on {', '.join(missing)} (see `probectl probe list`)"
            )
        return [boards[n] for n in range(self.probe.ports)]

    def ports(self) -> list[Port]:
        """The leased probe's ports, from the boards placed on them. A board's
        DPIDR is the inventory's, else what `verify` read on it."""
        ports = []
        for n, board in enumerate(self._boards()):
            dpidr = board.dpidr if board.dpidr is not None else self._read.get(board.name)
            if dpidr is None:
                raise RuntimeError(f"board {board.name}'s DPIDR isn't known before `verify`")
            ports.append(Port(n, board.chip, dpidr, flash_base(board.chip)))
        return ports

    def detect(self) -> bool:
        plan = self.plan()
        if plan.problem:
            raise RuntimeError(plan.problem)
        if self._pick is None:
            self._pick = self._choose()
        name = self.probe.name
        status = _ask(self.probe)
        if not self.matches(status):
            raise RuntimeError(f"probe {name} runs the {build_name(status)} build, not {self.name}")
        found = usb_probe(self.probe)
        if found is None:
            raise RuntimeError(f"probe {name} ({self.probe.selector}) isn't on USB any more")
        if status.port_count != self.probe.ports:
            raise RuntimeError(
                f"probe {name} has {status.port_count} port(s) in this build, "
                f"the inventory says {self.probe.ports}"
            )
        if status.multiprobe and found.interfaces != status.port_count:
            raise RuntimeError(
                f"probe {name} has {found.interfaces} USB interface(s) for {status.port_count} ports"
            )
        self._boards()
        return True

    def verify(self) -> None:
        """Check each port's board against the inventory, then put them all in
        the known state (`known_state`). An unpowered or unwired board fails
        here, naming its port. A DPIDR the inventory records must match; one it
        doesn't is noted as read, for `ports`. A recorded device ID must match
        too, before anything is erased if it can be read then (a closed debug
        port hides it), and otherwise once the erase has opened the port; one
        that still can't be read is only a warning."""
        from . import known_state  # which imports this module

        found = usb_probe(self.probe)
        if found is None:
            raise RuntimeError(f"probe {self.probe.name} ({self.probe.selector}) isn't on USB")
        self._poll_everywhere(found)
        bench = Bench(self.name, found, [])
        boards = self._boards()
        where = [
            f"{self.probe.port_name(n)} ({board.name}, {board.chip})"
            for n, board in enumerate(boards)
        ]
        try:
            for n, board in enumerate(boards):
                try:
                    with bench.dap(n) as p:
                        got = p.read_dpidr()
                except dap.DapError as e:
                    raise RuntimeError(f"{where[n]}: {e}") from None
                if board.dpidr is not None and got != board.dpidr:
                    raise WrongBoard(
                        f"{where[n]} reads DPIDR {got:#010x}, the inventory says "
                        f"{board.dpidr:#010x}; run `probectl scan`"
                    )
                self._read[board.name] = got
            unread = [
                n for n, board in enumerate(boards) if not self._device_id_matches(found, n, board)
            ]
            ports = self.ports()
            known_state.flash(bench, list(zip(ports, where, strict=True)))
            for n, board in enumerate(boards):
                if n in unread and not self._device_id_matches(found, n, board):
                    warnings.warn(
                        f"rig {self.name}: couldn't read the device ID on "
                        f"{self.probe.port_name(n)}, so it isn't checked to be {board.name}",
                        BenchWarning,
                        stacklevel=2,
                    )
                known_state.check(bench, ports[n], where[n])
        finally:
            bench.reset_selection()

    def _device_id_matches(self, client: Probe, port: int, board: probectl.Board) -> bool:
        """Check, by its device ID, that `port` has `board`, raising if it has
        another. False if the ID can't be read; True, unchecked, if the
        inventory doesn't record one."""
        if board.device_id is None:
            return True
        name = self.probe.port_name(port)
        inventory = session_bench()
        with client.use_port(port) as selector:
            got = inventory.probe_rs.read_device_id(selector, board.chip)
        if got is None:
            return False
        if got == board.device_id:
            return True
        other = inventory.inventory.board_with_device_id(got)
        what = other.name if other is not None else f"an unknown board (device ID {got})"
        raise WrongBoard(f"{name} has {what}, not {board.name}; run `probectl scan`")

    def where(self) -> str:
        """The `dut` probe on USB running this build, with its boards, or what
        each `dut` probe on USB runs. Asks the probes nobody holds."""
        bench = session_bench()
        present = [p for p in bench.find_probes(PROJECT, PROBE_PROFILE) if bench.is_present(p)]
        if not present:
            return super().where()
        _scan_builds()
        mine = [
            p
            for p in present
            if p.name in _builds and self.fits(p.name) and self.matches(_builds[p.name])
        ]
        if mine:
            shown = "; ".join(f"{p.name} ({_boards_text(bench, p)})" for p in mine)
            return f"{self.label}: {shown}"
        known = _known_builds()
        if any(self.fits(name) for name in _unasked):
            return f"{self.label}: build not known ({known})"
        return (
            f"not on this machine (no {self.label} probe {self._ports_text()} "
            f"runs this build: {known})"
        )

    def open(self) -> Bench:
        found = usb_probe(self.probe)
        if found is None:
            raise RuntimeError(f"probe {self.probe.name} ({self.probe.selector}) isn't on USB")
        self._poll_everywhere(found)
        return Bench(self.name, found, self.ports())

    def close(self, value: Bench) -> None:
        """Leave port 0 selected and every port polled, so every test starts
        from the same place."""
        value.reset_selection()
        value.poll_everywhere()


def _boards_text(bench: probectl.Bench, probe: probectl.Probe) -> str:
    """The boards placed on `probe`, by port, for the rig listing."""
    on = bench.boards_on(probe)
    return ", ".join(f"{probe.port_name(n)} {on[n].name}" for n in sorted(on)) or "no boards placed"


class Bench:
    """What a test gets: one probe (by serial), its swdprobe client and the
    boards on its ports. A port is reached through `dap(port)` and
    `probe_rs(..., port=)`, which select it on a build with one interface and
    open its own interface on a multiprobe build."""

    def __init__(self, rig: str, client: Probe, ports: list[Port]) -> None:
        self.rig = rig
        self.client = client
        self.serial = client.serial
        #: One CMSIS-DAP interface per port, each fixed to its board.
        self.multiprobe = client.multiprobe
        self.ports = ports

    def __repr__(self) -> str:
        return f"Bench({self.rig!r}, serial={self.serial!r}, ports={len(self.ports)})"

    def selector(self, port: int = 0) -> str:
        """The probe-rs selector reaching `port`, for `--probe` and
        `$PROBE_RS_PROBE`: `VID:PID-PORT:SERIAL` on a multiprobe build, else
        `VID:PID:SERIAL`, which reaches the selected port."""
        return self.client.port_selector(port)

    @contextmanager
    def dap(self, port: int | None = None, timeout_ms: int = dap.TIMEOUT_MS) -> Iterator[dap.Dap]:
        """A raw CMSIS-DAP session on `port` (`with bench.dap(n) as p:`). On a
        multiprobe build it's the port's own interface (port 0's for None).
        Elsewhere it's the probe's one interface, with `port` selected first
        unless it already is (None leaves the selection alone)."""
        if self.multiprobe:
            with dap.Dap(self.serial, timeout_ms, iface=port or 0) as p:
                yield p
            return
        with dap.Dap(self.serial, timeout_ms) as p:
            if port is not None and p.port_info()[1] != port:
                p.select_port(port)
            yield p

    def current(self, samples: int = 20, interval: float = 0.0) -> CurrentStats:
        """`samples` distinct current-monitor readings and their summaries,
        through swdprobe (outside a raw session, which would hold the
        interface on a build with one). Raises `NoCurrentMonitor` on a build
        without a monitor, or when its chip isn't answering."""
        return self.client.sample_current(samples=samples, interval=interval)

    def select(self, port: int) -> None:
        """Route the probe to `port`, through swdprobe (outside a raw session).
        Only a build with one interface has ports to select."""
        self.client.select_port(port)

    def reset_selection(self) -> None:
        """Select port 0 again, on a build that selects ports."""
        if self.multiprobe:
            return
        try:
            self.client.select_port(0)
        except SwdProbeError:
            pass  # a test that rebooted the probe leaves it on port 0 anyway

    def poll_everywhere(self) -> None:
        """Turn polling on for every port, as the rig leaves it between tests."""
        try:
            self.client.set_polling(True)
        except SwdProbeError:
            pass  # gone from USB: the next test's `open` turns it on, or fails

    def probe_rs(
        self, command: str, *args: str, port: int = 0, timeout: float = 30
    ) -> subprocess.CompletedProcess[str]:
        """`probe-rs <command> --probe <port's selector> <args>` on `port`
        (selected first, on a build with one interface), so it never picks
        another probe on the bus or another port. Returns the
        CompletedProcess, output as text."""
        with self.client.use_port(port) as selector:
            return subprocess.run(
                ["probe-rs", command, "--probe", selector, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )

    def probe_rs_read(self, port: Port, addr: int, words: int) -> subprocess.CompletedProcess[str]:
        """`probe-rs read b32` of `words` words at `addr` on `port`."""
        return self.probe_rs(
            "read", "--chip", port.chip, "b32", hex(addr), str(words), port=port.index
        )


def read_words(stdout: str) -> list[int]:
    """The words in `probe-rs read b32` output (`addr: word word ...` lines)."""
    words = []
    for line in stdout.splitlines():
        _, sep, rest = line.partition(":")
        if sep:
            words += [int(w, 16) for w in rest.split()]
    return words


def last_line(out: subprocess.CompletedProcess[str]) -> str:
    """A failed command's last line of stderr, for an assert message."""
    lines = (out.stderr or "").strip().splitlines()
    return lines[-1] if lines else f"exit {out.returncode}"


#: The probe running the single-port build (no port-mode bit), and its board.
single_port = ProbeRig(
    "single-port",
    lambda s: not s.multiport_lines and not s.multiprobe,
    False,
    "esp32-swd single-port build and its board",
)
#: The probe running the multiport-lines build (lines bit set), and its boards.
multiport_lines = ProbeRig(
    "multiport-lines",
    lambda s: s.multiport_lines,
    True,
    "esp32-swd multiport-lines build and its boards",
)
#: The probe running the multiprobe build (one interface per port), and its boards.
multiprobe = ProbeRig(
    "multiprobe",
    lambda s: s.multiprobe,
    True,
    "esp32-swd multiprobe build (one CMSIS-DAP interface per port) and its boards",
)
