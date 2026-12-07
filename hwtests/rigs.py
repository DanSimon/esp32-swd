"""Rigs for the hardware tests: one per probe build, each a `dut` probe from the probectl
inventory running that build, plus the boards on its ports. `Bench` reaches a port the same
way on every build; hwtests/README.md (Probes and rigs, Boards, Polling) describes how a
rig finds, leases and sets up its probe."""

from __future__ import annotations

import re
import subprocess
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache

import probectl
from probectl import Pick, ProbeTarget, Resource, describe_holder
from pytest_hwi import BenchRig, BenchWarning, WrongBoard
from pytest_hwi.bench import session_bench
from swdprobe import CurrentStats, Probe, ProbeBusy, Status, SwdProbeError, list_probes

from . import chips, dap

#: The probectl inventory project the rigs find and lease their probe under.
PROJECT = "esp32-swd"
#: The label (for `PROJECT`) of a probe these tests may flash, reboot and drive.
PROBE_PROFILE = "dut"
#: The RAM word tests overwrite (and restore) on a port while its core is halted; every
#: board needs RAM there.
DEFAULT_RAM = 0x2000_0000
#: The size of the suite's image (`known_state`), and the most any test reads from flash.
IMAGE_BYTES = 4096
#: A probe-rs `chip info` memory region line: `NVM: 0x08000000..0x08010000 (64.0 KiB)`.
_REGION = re.compile(r"^\s*(\w+):\s+0x([0-9a-fA-F]+)\.\.0x([0-9a-fA-F]+)")


@cache
def flash_base(chip: str) -> int:
    """Return where the suite's image goes in `chip`'s flash: the start of the first
    probe-rs NVM region that holds it, past any boot block (`chips.image_offset`).
    Raise RuntimeError, naming the chip, if there's none or it isn't on a TAR
    auto-increment boundary (block reads from it would wrap)."""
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
    """The board on one probe port. `flash` is where the suite's image goes and tests
    read code; `ram` is a word tests may overwrite (and restore) while the core is
    halted."""

    index: int
    chip: str
    dpidr: int
    flash: int
    ram: int = DEFAULT_RAM


def build_name(status: Status) -> str:
    """Return the rig name of the build `status` reports, from its two port-mode bits:
    switching alone is `multiport-lines`, several interfaces alone `multiprobe`, both
    `matrix`."""
    if status.port_switching and status.multi_interface:
        return "matrix"
    if status.multi_interface:
        return "multiprobe"
    if status.port_switching:
        return "multiport-lines"
    return "single-port"


def serial_of(probe: probectl.Probe) -> str:
    """Return the USB serial in an inventory probe's `VID:PID:SERIAL` selector."""
    return probe.selector.rsplit(":", 1)[-1].upper()


def usb_probe(probe: probectl.Probe) -> Probe | None:
    """Return the esp32-swd on USB that is the inventory's `probe`, or None."""
    serial = serial_of(probe)
    return next((p for p in list_probes() if p.serial.upper() == serial), None)


#: Each present `dut` probe in the inventory, by name, as the scan found it.
_probes: dict[str, probectl.Probe] = {}
#: Each `dut` probe's build, by inventory name, once asked. Asking claims the probe, so
#: each is asked once a session.
_builds: dict[str, Status] = {}
#: `dut` probes the scan didn't ask, and why (leased by someone, or claimed by another
#: client). They aren't asked again until this session holds them, so a probe another
#: session is testing is left alone.
_unasked: dict[str, str] = {}


def _scan_builds() -> None:
    """Ask each present `dut` probe not yet asked which build it runs, skipping those
    with a port leased by someone else. Touches no other USB device and no target."""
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
    """Return the build `probe` runs, asking it now if the scan couldn't; the session
    must hold it by then."""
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
    """Return what's known of each `dut` probe's build, for messages and the rig
    listing (`probe-a runs multiprobe; probe-b not asked (leased by …)`)."""
    parts = [f"{name} runs {build_name(status)}" for name, status in sorted(_builds.items())]
    parts += [f"{name} not asked ({why})" for name, why in sorted(_unasked.items())]
    return "; ".join(parts)


@dataclass(frozen=True)
class Plan:
    """What a rig leases for the session: the one `dut` probe known to run its build
    (`known`), else every fitting `dut` probe the scan couldn't ask, to pick from once
    they're held. `problem` says why there's nothing to lease; `here` is the rig's
    `available()`."""

    probes: tuple[str, ...]
    here: bool | None
    known: bool = False
    problem: str | None = None


class ProbeRig(BenchRig["Bench"]):
    """The `dut` probe running one build, with the boards placed on it. The rig's name is
    the build's (`build_name`); `multiport` says whether the build needs an inventory probe
    with several ports or one. See hwtests/README.md#probes-and-rigs for how the rig picks
    and leases its probe."""

    def __init__(self, name: str, multiport: bool, description: str) -> None:
        super().__init__(
            name,
            project=PROJECT,
            probe_profile=PROBE_PROFILE,
            description=description,
            settle_s=2.0,
        )
        self.multiport = multiport
        #: The session's plan, from the first `available` or `resources`.
        self._plan: Plan | None = None
        #: What the session's lease got for each probe in the plan, by name.
        self._candidates: dict[str, Pick] = {}
        #: DPIDRs `verify` read, by board name, for boards the inventory has none for.
        self._read: dict[str, int] = {}
        #: Which ports were polled when the session first used the probe, to put back.
        self._found_polling: list[bool] | None = None

    def matches(self, status: Status) -> bool:
        """Return whether `status` is this rig's build."""
        return build_name(status) == self.name

    @property
    def label(self) -> str:
        """The inventory label of the probes the rig uses."""
        return f"{PROJECT}={PROBE_PROFILE}"

    def fits(self, name: str) -> bool:
        """Return whether the scanned `dut` probe `name` has this rig's port count, so
        a probe wired for another build is never picked, even before it's asked."""
        probe = _probes.get(name)
        return probe is not None and (probe.ports > 1) == self.multiport

    def plan(self) -> Plan:
        """Return the session's plan, worked out on first use and kept until the lease
        is released, so `resources` and `leased` agree on it."""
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
        return "with several ports" if self.multiport else "with one port"

    def resources(self) -> list[Resource]:
        """Return every probe in the plan, whole."""
        return [ProbeTarget(name) for name in self.plan().probes]

    def available(self) -> bool | None:
        """Return True when one `dut` probe on USB runs this build, False when none
        does, and None when that isn't known (a probe couldn't be asked, or several run
        the build), so the run selects the rig and the lease or `detect` says why."""
        if not super().available():
            return False
        return self.plan().here

    def leased(self, lease: probectl.Lease | None) -> None:
        """Take the plan's probes from the session's lease, and the rig's own if it's
        known. On release (None), put polling back and forget the plan and the DPIDRs
        read."""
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
        """Put polling back as the session found it, on the probe it used. A probe gone
        from USB keeps what it has, with a warning."""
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
        """Return the leased candidate running this build, asking each now that the
        session holds it. Raise RuntimeError unless exactly one does."""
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
        """Return the boards on the leased probe's ports, in port order. Raise
        RuntimeError if a port has none."""
        boards = self.boards
        missing = [self.probe.port_name(n) for n in range(self.probe.ports) if n not in boards]
        if missing:
            raise RuntimeError(
                f"no board is placed on {', '.join(missing)} (see `probectl probe list`)"
            )
        return [boards[n] for n in range(self.probe.ports)]

    def ports(self) -> list[Port]:
        """Return the leased probe's ports, from the boards placed on them. A board's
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
        if found.interfaces != status.interfaces:
            raise RuntimeError(
                f"probe {name} has {found.interfaces} USB interface(s), its firmware "
                f"reports {status.interfaces}"
            )
        self._boards()
        return True

    def verify(self) -> None:
        """Check each port's board against the inventory, then put every board in the
        known state (`known_state`). Raise, naming the port, if a board doesn't answer
        or reads a DPIDR or device ID other than the inventory's (hwtests/README.md#boards
        gives the rules). A DPIDR the inventory lacks is kept for `ports`."""
        from . import known_state  # which imports this module

        found = usb_probe(self.probe)
        if found is None:
            raise RuntimeError(f"probe {self.probe.name} ({self.probe.selector}) isn't on USB")
        self._poll_everywhere(found)
        bench = Bench(self.name, found, [], _ask(self.probe).port_switching)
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
            bench.reset_routes()

    def _device_id_matches(self, client: Probe, port: int, board: probectl.Board) -> bool:
        """Return whether `port`'s device ID shows it has `board`: True if it does or
        the inventory records none, False if the ID can't be read. Raise WrongBoard if
        it reads another board's."""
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
        """Return the rig listing's line: the `dut` probe on USB running this build,
        with its boards, else what each `dut` probe runs. Asks the probes nobody holds."""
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
        return Bench(self.name, found, self.ports(), _ask(self.probe).port_switching)

    def close(self, value: Bench) -> None:
        """Leave interface n on port n, as the probe boots, and every port polled, so
        every test starts from the same place."""
        value.reset_routes()
        value.poll_everywhere()


def _boards_text(bench: probectl.Bench, probe: probectl.Probe) -> str:
    """Return the boards placed on `probe`, by port, for the rig listing."""
    on = bench.boards_on(probe)
    return ", ".join(f"{probe.port_name(n)} {on[n].name}" for n in sorted(on)) or "no boards placed"


class Bench:
    """What a test gets: one probe's swdprobe client and the boards on its ports.
    `dap(port)` and `probe_rs(..., port=)` reach a port the same way on every build: with
    one interface they select it, and with several they hold it with `use_port`, which
    takes the interface routed there or moves a free one to it."""

    def __init__(self, rig: str, client: Probe, ports: list[Port], port_switching: bool) -> None:
        self.rig = rig
        self.client = client
        self.serial = client.serial
        #: More than one CMSIS-DAP interface, each usable at once.
        self.multi_interface = client.multi_interface
        #: More ports than interfaces, so an interface moves between ports.
        self.port_switching = port_switching
        self.ports = ports

    def __repr__(self) -> str:
        return f"Bench({self.rig!r}, serial={self.serial!r}, ports={len(self.ports)})"

    def routes(self) -> tuple[int, ...]:
        """Return each interface's port (`routes()[n]` is interface n's), asking through a
        free interface: call it before every interface has a session open."""
        return self.client.routes()

    def routed(self) -> list[Port]:
        """Return the ports an interface is routed to, in port order."""
        routes = self.routes()
        return [pt for pt in self.ports if pt.index in routes]

    def reachable(self, interface: int = 0) -> list[Port]:
        """Return the ports `interface` can be moved to: every port but those the other
        interfaces are routed to. Asks the probe only on a build with several
        interfaces."""
        if not self.multi_interface:
            return list(self.ports)
        held = [port for n, port in enumerate(self.routes()) if n != interface]
        return [pt for pt in self.ports if pt.index not in held]

    @contextmanager
    def dap(self, port: int | None = None, timeout_ms: int = dap.TIMEOUT_MS) -> Iterator[dap.Dap]:
        """Open a raw CMSIS-DAP session reaching `port` (`with bench.dap(n) as p:`): with one
        interface, that interface with `port` selected first; with several, the interface
        `use_port` holds on `port` for the block. None opens interface 0 on whichever port
        it's on."""
        if port is None or not self.multi_interface:
            with dap.Dap(self.serial, timeout_ms) as p:
                if port is not None and p.port_info()[1] != port:
                    p.select_port(port)
                yield p
            return
        with self.client.use_port(port) as selector:
            interface = next(
                n
                for n in range(self.client.interfaces)
                if self.client.interface_selector(n) == selector
            )
            with dap.Dap(self.serial, timeout_ms, iface=interface) as p:
                yield p

    def current(self, samples: int = 20, interval: float = 0.0) -> CurrentStats:
        """Return `samples` distinct current-monitor readings and their summaries.
        Call it outside a raw session, which would hold a one-interface build's only
        interface. Raise `NoCurrentMonitor` on a build without a monitor, or when its
        chip isn't answering."""
        return self.client.sample_current(samples=samples, interval=interval)

    def reset_routes(self) -> None:
        """Route interface n to port n again, as the probe boots, on a build that can
        switch ports. An interface on another's port moves to a free port first."""
        if not self.port_switching:
            return
        try:
            routes = list(self.routes())
            count = self.client.ports().count
            for interface in range(len(routes)):
                if routes[interface] == interface:
                    continue
                if interface in routes:
                    holder = routes.index(interface)
                    spare = next(n for n in range(count) if n not in routes)
                    self.client.select_port(spare, holder)
                    routes[holder] = spare
                self.client.select_port(interface, interface)
                routes[interface] = interface
        except SwdProbeError:
            pass  # a test that rebooted the probe leaves the boot routes anyway

    def poll_everywhere(self) -> None:
        """Turn polling on for every port, as the rig leaves it between tests."""
        try:
            self.client.set_polling(True)
        except SwdProbeError:
            pass  # gone from USB: the next test's `open` turns it on, or fails

    def probe_rs(
        self, command: str, *args: str, port: int = 0, timeout: float = 30
    ) -> subprocess.CompletedProcess[str]:
        """Run `probe-rs <command> --probe <port's selector> <args>` on `port`, held with
        `use_port` for the run, so it never picks another probe or port. Return the
        CompletedProcess, output as text."""
        with self.client.use_port(port) as selector:
            return subprocess.run(
                ["probe-rs", command, "--probe", selector, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )

    def probe_rs_read(self, port: Port, addr: int, words: int) -> subprocess.CompletedProcess[str]:
        """Run `probe-rs read b32` of `words` words at `addr` on `port`."""
        return self.probe_rs(
            "read", "--chip", port.chip, "b32", hex(addr), str(words), port=port.index
        )


def read_words(stdout: str) -> list[int]:
    """Return the words in `probe-rs read b32` output (`addr: word word ...` lines)."""
    words = []
    for line in stdout.splitlines():
        _, sep, rest = line.partition(":")
        if sep:
            words += [int(w, 16) for w in rest.split()]
    return words


def last_line(out: subprocess.CompletedProcess[str]) -> str:
    """Return a failed command's last line of stderr, for an assert message."""
    lines = (out.stderr or "").strip().splitlines()
    return lines[-1] if lines else f"exit {out.returncode}"


#: The probe running the single-port build (neither port-mode bit), and its board.
single_port = ProbeRig("single-port", False, "esp32-swd single-port build and its board")
#: The probe running a one-interface multiport build (port switching only), and its boards.
multiport_lines = ProbeRig(
    "multiport-lines",
    True,
    "esp32-swd multiport build with one CMSIS-DAP interface, and its boards",
)
#: The probe running a multiport build with one interface per port, and its boards.
multiprobe = ProbeRig(
    "multiprobe",
    True,
    "esp32-swd multiport build with one CMSIS-DAP interface per port, and its boards",
)
#: The probe running a multiport build with more than one interface and more ports than
#: interfaces, and its boards.
matrix = ProbeRig(
    "matrix",
    True,
    "esp32-swd multiport build with several CMSIS-DAP interfaces routed among more ports, "
    "and its boards",
)
