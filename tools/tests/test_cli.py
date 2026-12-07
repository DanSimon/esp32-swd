"""The `swdprobe` CLI over a fake USB bus."""

import json

import pytest
from click.testing import CliRunner

from swdprobe.cli import cli

from .conftest import SERIAL, FakeBus, FakeProbe


def run(*args: str) -> tuple[int, str]:
    """Run the CLI; returns its exit code and combined output."""
    result = CliRunner().invoke(cli, args)
    return result.exit_code, result.output


def test_list_shows_both_modes(bus: FakeBus) -> None:
    bus.add_probe()
    bus.add_update_device(serial="34:B7:DA:11:C0:2E", ports=(2, 4))
    code, output = run("list")
    assert code == 0
    assert output.splitlines() == [
        "SERIAL        MODE    USB    IFACES  TTY",
        f"{SERIAL}  probe   6-2.1  1",
        "34B7DA11C02E  update  6-2.4",
    ]


def test_list_json(bus: FakeBus) -> None:
    bus.add_probe()
    code, output = run("list", "--json")
    assert code == 0
    assert json.loads(output) == [
        {"serial": SERIAL, "mode": "probe", "usb_path": "6-2.1", "interfaces": 1, "tty": None}
    ]


def test_list_empty(bus: FakeBus) -> None:
    assert run("list") == (0, "no probes found\n")
    assert json.loads(run("list", "--json")[1]) == []


def test_list_filters_by_serial(bus: FakeBus) -> None:
    bus.add_probe()
    bus.add_update_device(serial="34:B7:DA:11:C0:2E", ports=(2, 4))
    _code, output = run("--serial", "34B7DA11C02E", "list", "--json")
    assert [p["serial"] for p in json.loads(output)] == ["34B7DA11C02E"]


def test_info(bus: FakeBus) -> None:
    bus.add_probe()
    code, output = run("info")
    assert code == 0
    assert output.splitlines() == [
        f"serial    {SERIAL}",
        "firmware  0.2.0",
        "features  poll, port-switching, neopixel",
        "ports     3 (port 0 selected)",
        "polling   on",
        "target    present, DPIDR 0x2BA01477",
        f"probe-rs  1209:0001:{SERIAL}",
    ]


def test_info_absent_target(bus: FakeBus) -> None:
    fake = bus.add_probe(target=1, features=0)
    fake.polled = 0b111
    output = run("info")[1]
    assert "target    absent\n" in output
    assert "features  none\n" in output


def test_info_with_polling_off(bus: FakeBus) -> None:
    fake = bus.add_probe()
    fake.polled = 0b101
    output = run("info")[1]
    assert "polling   on for ports 0, 2, off for port 1\n" in output
    fake.polled = 0b110
    assert "target    unknown (polling off)\n" in run("info")[1]
    fake.polled = 0
    assert "polling   off\n" in run("info")[1]


def test_info_on_firmware_without_the_polling_command(bus: FakeBus) -> None:
    fake = bus.add_probe(features=0)
    fake.vendor5 = False
    code, output = run("info")
    assert code == 0
    assert "polling   off\n" in output
    assert json.loads(run("info", "--json")[1])["polling"] == [False, False, False]


def test_info_port_leds(bus: FakeBus) -> None:
    bus.add_multiprobe(features=0b11_0101)
    assert "features     poll, multi-interface, neopixel, port-leds\n" in run("info")[1]


def test_info_multiprobe(bus: FakeBus) -> None:
    fake = bus.add_multiprobe()
    fake.busy = {2}
    code, output = run("info")
    assert code == 0
    assert output.splitlines() == [
        f"serial       {SERIAL}",
        "firmware     0.2.0",
        "features     poll, multi-interface, neopixel",
        "ports        4",
        "interfaces   4 (0 → port 0, 1 → port 1, 2 → port 2, 3 → port 3)",
        "polling      on",
        f"interface 0  1209:0001-0:{SERIAL}  port 0: present, DPIDR 0x2BA01477",
        f"interface 1  1209:0001-1:{SERIAL}  port 1: present, DPIDR 0x2BA01477",
        f"interface 2  1209:0001-2:{SERIAL}  port 2: in use",
        f"interface 3  1209:0001-3:{SERIAL}  port 3: present, DPIDR 0x2BA01477",
    ]


def test_info_matrix(bus: FakeBus) -> None:
    fake = bus.add_matrix()
    fake.routes = [1, 3]
    fake.polled = 0b0111
    code, output = run("info")
    assert code == 0
    assert output.splitlines() == [
        f"serial       {SERIAL}",
        "firmware     0.2.0",
        "features     poll, port-switching, multi-interface, neopixel",
        "ports        4",
        "interfaces   2 (0 → port 1, 1 → port 3)",
        "polling      on for ports 0, 1, 2, off for port 3",
        f"interface 0  1209:0001-0:{SERIAL}  port 1: present, DPIDR 0x2BA01477",
        f"interface 1  1209:0001-1:{SERIAL}  port 3: unknown (polling off)",
    ]


def test_info_json_matrix(bus: FakeBus) -> None:
    fake = bus.add_matrix()
    fake.routes = [3, 0]
    info = json.loads(run("info", "--json")[1])
    assert (info["interfaces"], info["routes"]) == (2, [3, 0])
    assert (info["port_switching"], info["multi_interface"]) == (True, True)
    assert [(p["interface"], p["port"], p["selector"]) for p in info["ports"]] == [
        (0, 3, f"1209:0001-0:{SERIAL}"),
        (1, 0, f"1209:0001-1:{SERIAL}"),
    ]


def test_info_json_multiprobe(bus: FakeBus) -> None:
    fake = bus.add_multiprobe(ports=2)
    fake.busy = {0}
    info = json.loads(run("info", "--json")[1])
    assert info["interfaces"] == 2
    assert info["multiprobe"] is True
    assert "target" not in info and "selected_port" not in info
    assert info["polling"] == [True, True]
    assert info["ports"] == [
        {
            "interface": 0,
            "port": 0,
            "selector": f"1209:0001-0:{SERIAL}",
            "in_use": True,
            "target": None,
            "dpidr": None,
        },
        {
            "interface": 1,
            "port": 1,
            "selector": f"1209:0001-1:{SERIAL}",
            "in_use": False,
            "target": "present",
            "dpidr": 0x2BA01477,
        },
    ]


def test_select_on_multiprobe(bus: FakeBus) -> None:
    bus.add_multiprobe()
    code, output = run("select", "2")
    assert code == 1
    assert f"1209:0001-2:{SERIAL}" in output


def test_info_json(bus: FakeBus) -> None:
    bus.add_probe()
    info = json.loads(run("info", "--json")[1])
    assert info["serial"] == SERIAL
    assert info["selector"] == f"1209:0001:{SERIAL}"
    assert info["target"] == "present"
    assert info["dpidr"] == 0x2BA01477
    assert info["port_count"] == 3
    assert info["polling"] == [True, True, True]


def test_poll_shows_each_port(bus: FakeBus) -> None:
    fake = bus.add_probe()
    fake.polled = 0b101
    assert run("poll") == (0, "port 0  on\nport 1  off\nport 2  on\n")
    assert json.loads(run("poll", "--json")[1]) == [True, False, True]


def test_poll_switches_every_port(bus: FakeBus) -> None:
    fake = bus.add_probe()
    assert run("poll", "off") == (0, "port 0  off\nport 1  off\nport 2  off\n")
    assert fake.polled == 0
    assert json.loads(run("poll", "on", "--json")[1]) == [True, True, True]
    assert fake.polled == 0b111


def test_poll_switches_one_port(bus: FakeBus) -> None:
    fake = bus.add_multiprobe()
    fake.busy = {1}
    assert run("poll", "off", "--port", "1")[0] == 0
    assert fake.polled == 0b1101


def test_poll_port_needs_a_state(bus: FakeBus) -> None:
    bus.add_probe()
    code, output = run("poll", "--port", "1")
    assert code == 2
    assert "--port needs on or off" in output


def test_poll_invalid_port(bus: FakeBus) -> None:
    fake = bus.add_probe()
    code, output = run("poll", "off", "--port", "3")
    assert code == 1
    assert output == "Error: invalid port 3: probe has 3 port(s)\n"
    assert fake.polled == 0b111


def test_poll_on_older_firmware(bus: FakeBus) -> None:
    fake = bus.add_probe()
    fake.vendor5 = False
    code, output = run("poll")
    assert code == 1
    assert "update the firmware" in output
    assert len(output.splitlines()) == 1


def test_select(bus: FakeBus) -> None:
    fake = bus.add_probe()
    assert run("select", "2") == (0, "Selected port 2\n")
    assert fake.selected == 2


def test_select_an_interface(bus: FakeBus) -> None:
    fake = bus.add_matrix()
    assert run("select", "3", "--interface", "1") == (0, "Routed interface 1 to port 3\n")
    assert fake.routes == [0, 3]


def test_select_a_held_port(bus: FakeBus) -> None:
    fake = bus.add_matrix()
    code, output = run("select", "1")
    assert code == 1
    assert "held by interface 1" in output
    assert fake.routes == [0, 1]


def test_failures_are_one_line_and_non_zero(bus: FakeBus) -> None:
    bus.add_probe()
    code, output = run("select", "7")
    assert code == 1
    assert output == "Error: invalid port 7: probe has 3 port(s)\n"


def test_no_probe(bus: FakeBus) -> None:
    code, output = run("info")
    assert code == 1
    assert output == "Error: no probes found\n"


def test_serial_from_the_environment(bus: FakeBus, monkeypatch: pytest.MonkeyPatch) -> None:
    bus.add_probe(serial="AAAAAAAAAAAA", ports=(1,))
    bus.add_probe(serial="BBBBBBBBBBBB", ports=(2,))
    monkeypatch.setenv("SWDPROBE_SERIAL", "BBBBBBBBBBBB")
    assert "serial    BBBBBBBBBBBB\n" in run("info")[1]


def test_bootloader(bus: FakeBus, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = bus.add_probe()

    def reboot(request: bytes) -> None:
        bus.devices.remove(fake)
        bus.add_update_device(ports=fake.port_numbers)

    fake.after_request = reboot
    monkeypatch.setattr("glob.glob", lambda pattern: ["/sys/bus/usb/devices/6-2.1:1.0/tty/ttyACM0"])
    assert run("bootloader") == (0, "Probe is in bootloader mode on /dev/ttyACM0.\n")


def monitored(bus: FakeBus) -> FakeProbe:
    """Add a probe whose monitor takes a new reading on every DAP_Vendor4 request: 1, 2, 3 mA."""
    fake = bus.add_probe()
    fake.monitor = 2
    fake.monitor_age_ms = 80
    fake.monitor_sample = 1
    fake.monitor_values = (3301.0, 1.0, 3.301)

    def next_reading(request: bytes) -> None:
        if request == b"\x84":
            fake.monitor_sample += 1
            fake.monitor_values = (3301.0, float(fake.monitor_sample), 3.301 * fake.monitor_sample)

    fake.after_request = next_reading
    return fake


def test_current(bus: FakeBus) -> None:
    monitored(bus)
    code, output = run("current")
    assert code == 0
    assert output.splitlines() == [
        "current      1.0000 mA",
        "bus voltage  3301.0 mV",
        "power        3.301 mW",
        "reading      #1, 80 ms old",
    ]


def test_current_samples(bus: FakeBus) -> None:
    monitored(bus)
    code, output = run("current", "--samples", "3")
    assert code == 0
    lines = output.splitlines()
    assert lines[0] == "current      2.0000 mA  (min 1.0000, max 3.0000, sd 1.0000)"
    assert lines[3].startswith("samples      3 over ")


def test_current_json(bus: FakeBus) -> None:
    monitored(bus)
    code, output = run("current", "--json", "--samples", "2", "--interval", "0.01")
    assert code == 0
    found = json.loads(output)
    assert found["monitor"] == "ok"
    assert found["samples"] == 2
    assert found["duration_s"] >= 0.01
    assert found["current_ma"] == {"mean": 1.5, "min": 1.0, "max": 2.0, "stddev": 0.5**0.5}
    assert found["bus_voltage_mv"]["mean"] == 3301.0
    assert [r["sample"] for r in found["readings"]] == [1, 2]
    assert found["readings"][0] == {
        "sample": 1,
        "age_ms": 80,
        "bus_voltage_mv": 3301.0,
        "current_ma": 1.0,
        "power_mw": pytest.approx(3.301),
    }


@pytest.mark.parametrize(
    ("state", "name", "message"),
    [
        (0, "none", "no current monitor in this build"),
        (1, "absent", "current monitor's chip on probe F412FAE043A8 isn't answering"),
    ],
)
@pytest.mark.parametrize("as_json", [False, True])
def test_current_without_a_reading(
    bus: FakeBus, state: int, name: str, message: str, as_json: bool
) -> None:
    bus.add_probe().monitor = state
    result = CliRunner().invoke(cli, ["current", *(["--json"] if as_json else [])])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert message in result.stderr
    assert len(result.stderr.splitlines()) == 1
    assert result.stdout == (json.dumps({"monitor": name}) + "\n" if as_json else "")


def test_current_on_older_firmware(bus: FakeBus) -> None:
    bus.add_probe().vendor4 = False
    code, output = run("current")
    assert code == 1
    assert "update the firmware" in output
    assert len(output.splitlines()) == 1
