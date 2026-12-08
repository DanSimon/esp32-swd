"""`swdprobe` command-line tool: one-shot subcommands over the library. Only presentation lives
here; all probe access goes through the library's public API."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import click

from . import (
    CurrentStats,
    FirmwareTooOld,
    NoCurrentMonitor,
    NotRouted,
    Probe,
    ProbeBusy,
    Status,
    SwdProbeError,
    TargetState,
    find_probe,
    list_probes,
    list_update_devices,
)
from .probe import SERIAL_ENV


class Group(click.Group):
    """Turns library errors into a one-line message and a non-zero exit."""

    def invoke(self, ctx: click.Context) -> Any:
        """Run the command, reporting a `SwdProbeError` as a `click.ClickException`."""
        try:
            return super().invoke(ctx)
        except SwdProbeError as e:
            raise click.ClickException(str(e)) from e


@click.group(cls=Group)
@click.option("--serial", envvar=SERIAL_ENV, help="Probe to use, when several are plugged in.")
@click.pass_context
def cli(ctx: click.Context, serial: str | None) -> None:
    """Manage esp32-swd probes: find them, read their status and current monitor, switch target
    ports and background polling, and reboot them into update mode. On a probe with several
    CMSIS-DAP interfaces, each interface is its own probe-rs probe, routed to one port, and
    `info` lists their selectors and ports."""
    ctx.obj = serial


def table(rows: list[dict[str, str]]) -> None:
    """Print `rows` under their keys, in aligned columns."""
    widths = {k: max(len(k), *(len(r[k]) for r in rows)) for k in rows[0]}
    click.echo("  ".join(k.ljust(w) for k, w in widths.items()).rstrip())
    for row in rows:
        click.echo("  ".join(row[k].ljust(w) for k, w in widths.items()).rstrip())


@cli.command("list")
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
@click.pass_obj
def list_command(serial: str | None, as_json: bool) -> None:
    """List probes, in CMSIS-DAP mode and in update mode. Works while a debugger is attached."""
    found: list[dict[str, Any]] = [
        {
            "serial": p.serial,
            "mode": "probe",
            "usb_path": p.usb_path,
            "interfaces": p.interfaces,
            "tty": None,
        }
        for p in list_probes()
    ] + [
        {
            "serial": d.serial,
            "mode": "update",
            "usb_path": d.usb_path,
            "interfaces": None,
            "tty": d.tty,
        }
        for d in list_update_devices()
    ]
    found = [f for f in found if not serial or f["serial"] == serial]
    if as_json:
        click.echo(json.dumps(found, indent=2))
    elif found:
        table(
            [
                {
                    "SERIAL": f["serial"],
                    "MODE": f["mode"],
                    "USB": f["usb_path"],
                    "IFACES": str(f["interfaces"] or ""),
                    "TTY": f["tty"] or "",
                }
                for f in found
            ]
        )
    else:
        click.echo("no probes found", err=True)


@dataclasses.dataclass(frozen=True)
class InterfaceStatus:
    """One interface of a probe with several, as `info` shows it: its probe-rs selector, its
    port, and what it reports, or None while another client (such as probe-rs) holds it."""

    interface: int
    port: int
    selector: str
    status: Status | None


def interface_statuses(probe: Probe, routes: tuple[int, ...]) -> list[InterfaceStatus]:
    """Return each interface of a probe with several, asked through itself."""
    found = []
    for interface, port in enumerate(routes):
        try:
            status: Status | None = probe.status(port)
        except (ProbeBusy, NotRouted):
            status = None
        found.append(InterfaceStatus(interface, port, probe.interface_selector(interface), status))
    return found


def target_text(status: Status) -> str:
    """Describe a status's target, such as `present, DPIDR 0x2BA01477`."""
    target = status.target.name.lower()
    if status.target is TargetState.PRESENT:
        target += f", DPIDR {status.dpidr:#010X}".replace("0X", "0x")
    elif not status.polling:
        target += " (polling off)"
    return target


def probe_polling(probe: Probe, status: Status) -> list[bool]:
    """Return whether each port is polled. Firmware that can't switch polling polls every port
    exactly when its build has `poll`."""
    try:
        return probe.polling()
    except FirmwareTooOld:
        return [status.poll] * status.port_count


def polling_text(polling: list[bool]) -> str:
    """Describe polling as `on`, `off`, or per port, such as `on for ports 0, 2, off for port 1`."""
    if all(polling):
        return "on"
    if not any(polling):
        return "off"

    def ports(on: bool) -> str:
        found = [str(n) for n, p in enumerate(polling) if p == on]
        return ("port " if len(found) == 1 else "ports ") + ", ".join(found)

    return f"on for {ports(True)}, off for {ports(False)}"


def status_dict(
    probe: Probe, status: Status, polling: list[bool], ports: list[InterfaceStatus] | None = None
) -> dict[str, Any]:
    """Return the JSON form of `info`. A probe with several interfaces has `ports` (one entry
    per interface, with its port) in place of a selected port's target. `polling` has one entry
    per port."""
    info: dict[str, Any] = {
        "serial": probe.serial,
        "usb_path": probe.usb_path,
        "interfaces": probe.interfaces,
        "selector": probe.selector,
    }
    fields = dataclasses.asdict(status) | {
        "target": status.target.name.lower(),
        "polling": polling,
    }
    if ports is None:
        return info | fields
    for key in ("selected_port", "target", "dpidr"):
        del fields[key]
    return (
        info
        | fields
        | {
            "ports": [
                {
                    "interface": p.interface,
                    "port": p.port,
                    "selector": p.selector,
                    "in_use": p.status is None,
                    "target": p.status.target.name.lower() if p.status else None,
                    "dpidr": p.status.dpidr if p.status else None,
                }
                for p in ports
            ]
        }
    )


def info_lines(
    probe: Probe, status: Status, polling: list[bool], ports: list[InterfaceStatus] | None = None
) -> list[tuple[str, str]]:
    """Return the (label, value) lines of `info`."""
    features = [
        name
        for name, on in [
            ("poll", status.poll),
            ("port-switching", status.port_switching),
            ("multi-interface", status.multi_interface),
            ("neopixel", status.led),
            ("port-leds", status.port_leds),
            ("current-monitor", status.current_monitor),
        ]
        if on
    ]
    head = [
        ("serial", probe.serial),
        ("firmware", status.firmware_version),
        ("features", ", ".join(features) or "none"),
    ]
    if ports is None:
        return [
            *head,
            ("ports", f"{status.port_count} (port {status.selected_port} selected)"),
            ("polling", polling_text(polling)),
            ("target", target_text(status)),
            ("probe-rs", probe.selector),
        ]
    routes = ", ".join(f"{p.interface} → port {p.port}" for p in ports)
    return [
        *head,
        ("ports", str(status.port_count)),
        ("interfaces", f"{len(ports)} ({routes})"),
        ("polling", polling_text(polling)),
        *(
            (
                f"interface {p.interface}",
                f"{p.selector}  port {p.port}: "
                + (target_text(p.status) if p.status else "in use"),
            )
            for p in ports
        ),
    ]


@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
@click.pass_obj
def info(serial: str | None, as_json: bool) -> None:
    """Show a probe's firmware, features, ports, polling and target. On a probe with several
    interfaces, show each one's probe-rs selector, port and target, or that another client
    holds it."""
    probe = find_probe(serial)
    status = probe.status()
    polling = probe_polling(probe, status)
    ports = interface_statuses(probe, status.routes) if probe.multi_interface else None
    if as_json:
        click.echo(json.dumps(status_dict(probe, status, polling, ports), indent=2))
        return
    lines = info_lines(probe, status, polling, ports)
    width = max(len(label) for label, _ in lines)
    for label, value in lines:
        click.echo(f"{label.ljust(width)}  {value}")


def current_dict(stats: CurrentStats) -> dict[str, Any]:
    """Return the JSON form of `current`."""
    return {
        "monitor": "ok",
        "samples": len(stats.readings),
        "duration_s": stats.duration_s,
        "current_ma": dataclasses.asdict(stats.current_ma),
        "bus_voltage_mv": dataclasses.asdict(stats.bus_voltage_mv),
        "power_mw": dataclasses.asdict(stats.power_mw),
        "readings": [
            {
                "sample": r.sample,
                "age_ms": r.age_ms,
                "bus_voltage_mv": r.bus_voltage_mv,
                "current_ma": r.current_ma,
                "power_mw": r.power_mw,
            }
            for r in stats.readings
        ],
    }


def current_lines(stats: CurrentStats) -> list[tuple[str, str]]:
    """Return the (label, value) lines of `current`."""
    c = stats.current_ma
    current = f"{c.mean:.4f} mA"
    if len(stats.readings) == 1:
        r = stats.readings[0]
        last = ("reading", f"#{r.sample}, {r.age_ms} ms old")
    else:
        current += f"  (min {c.min:.4f}, max {c.max:.4f}, sd {c.stddev:.4f})"
        last = ("samples", f"{len(stats.readings)} over {stats.duration_s:.1f} s")
    return [
        ("current", current),
        ("bus voltage", f"{stats.bus_voltage_mv.mean:.1f} mV"),
        ("power", f"{stats.power_mw.mean:.3f} mW"),
        last,
    ]


@cli.command()
@click.option(
    "--samples",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="Distinct readings to take and average.",
)
@click.option(
    "--interval",
    type=click.FloatRange(min=0),
    default=0.0,
    show_default=True,
    help="Least time between readings, in seconds (0: every reading the probe takes).",
)
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
@click.pass_obj
def current(serial: str | None, samples: int, interval: float, as_json: bool) -> None:
    """Show the current monitor's reading: current into the target, bus voltage and power. With
    --samples, average that many distinct readings (the probe takes one about every 0.3 s).
    Exits with status 1 if the probe has no current monitor or its chip isn't answering. A
    single-interface build can't be read while a debugger holds the probe."""
    try:
        stats = find_probe(serial).sample_current(samples=samples, interval=interval)
    except NoCurrentMonitor as e:
        if as_json:
            click.echo(json.dumps({"monitor": "absent" if e.built_in else "none"}))
        click.echo(str(e), err=True)
        raise click.exceptions.Exit(1) from e
    if as_json:
        click.echo(json.dumps(current_dict(stats), indent=2))
        return
    lines = current_lines(stats)
    width = max(len(label) for label, _ in lines)
    for label, value in lines:
        click.echo(f"{label.ljust(width)}  {value}")


@cli.command()
@click.argument("port", type=int)
@click.option(
    "--interface",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="Interface to route, on a probe with several.",
)
@click.pass_obj
def select(serial: str | None, port: int, interface: int) -> None:
    """Route an interface to target PORT. Any debug session the interface had on its old port
    is dropped; a port another interface holds is refused. A probe with one interface per port
    has nothing to select: use the port's own probe-rs selector, from `info`."""
    probe = find_probe(serial)
    probe.select_port(port, interface)
    if probe.multi_interface:
        click.echo(f"Routed interface {interface} to port {port}")
    else:
        click.echo(f"Selected port {port}")


@cli.command()
@click.argument("state", type=click.Choice(["on", "off"]), required=False)
@click.option("--port", type=int, help="Switch this port only, not every port.")
@click.option("--json", "as_json", is_flag=True, help="Print JSON: whether each port is polled.")
@click.pass_obj
def poll(serial: str | None, state: str | None, port: int | None, as_json: bool) -> None:
    """Show which ports the probe polls between debug sessions, or switch polling to STATE (on
    or off) for every port, or for one with --port. With polling off the probe leaves the port's
    wire alone, its target reads unknown, and its LED is off except during a debug session.
    Works while a debugger holds a port. Not saved: the probe boots with its build's default."""
    probe = find_probe(serial)
    if state is None:
        if port is not None:
            raise click.UsageError("--port needs on or off")
        polling = probe.polling()
    else:
        polling = probe.set_polling(state == "on", port)
    if as_json:
        click.echo(json.dumps(polling))
        return
    for n, on in enumerate(polling):
        click.echo(f"port {n}  {'on' if on else 'off'}")


@cli.command()
@click.pass_obj
def bootloader(serial: str | None) -> None:
    """Reboot a probe into update mode and print the serial port to pass to espflash."""
    device = find_probe(serial).enter_bootloader()
    click.echo(
        "Probe is in bootloader mode"
        + (f" on {device.tty}." if device.tty else " (no serial port found yet).")
    )
