"""The rig fixtures the hardware tests take, each over the probe builds a test applies to,
and the `--clock-sweep` and `--testbins` options."""

import pytest
from pytest_hwi import rig_fixture

from .rigs import multiport_lines, multiprobe, single_port

#: Any build: the test runs once per probe.
probe = rig_fixture(single_port, multiport_lines, multiprobe)
#: A build with one CMSIS-DAP interface, whose port DAP_Vendor2 selects.
selecting_probe = rig_fixture(single_port, multiport_lines)
#: A build with several ports, however it reaches them.
multiport_probe = rig_fixture(multiport_lines, multiprobe)
#: Lines mode: each board on its own SWDIO, one selected at a time, so a
#: deselected board stays wired and powered.
lines_probe = rig_fixture(multiport_lines)
#: One CMSIS-DAP interface per port, each fixed to its board and usable at once.
multiprobe_probe = rig_fixture(multiprobe)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--clock-sweep",
        action="store_true",
        help="run the SWD clock sweep (test_clock_sweep.py), which skips otherwise",
    )
    parser.addoption(
        "--testbins",
        action="store_true",
        help="run the testbins/ programs and check their RTT logs (test_testbins.py), "
        "which skips otherwise",
    )
