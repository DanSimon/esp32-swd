"""The rig fixtures the hardware tests take, each over the probe builds a test applies to,
and the `--clock-sweep` and `--testbins` options."""

import pytest
from pytest_hwi import rig_fixture

from .rigs import matrix, multiport_lines, multiprobe, single_port

#: Any build: the test runs once per probe.
probe = rig_fixture(single_port, multiport_lines, multiprobe, matrix)
#: A build with one CMSIS-DAP interface, which DAP_Vendor2 moves to any port.
selecting_probe = rig_fixture(single_port, multiport_lines)
#: A build with several ports, however it reaches them.
multiport_probe = rig_fixture(multiport_lines, multiprobe, matrix)
#: More ports than interfaces, so an interface moves between ports and a board no
#: interface is routed to stays wired and powered.
switching_probe = rig_fixture(multiport_lines, matrix)
#: Several CMSIS-DAP interfaces, each on its own port and usable at once.
multi_interface_probe = rig_fixture(multiprobe, matrix)
#: One CMSIS-DAP interface per port, so no interface can move.
multiprobe_probe = rig_fixture(multiprobe)
#: Several interfaces routed among more ports.
matrix_probe = rig_fixture(matrix)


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
