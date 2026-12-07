"""Host-side library for managing esp32-swd probes: find them, read their status and current
monitor, get a target port ready for probe-rs and reboot them into update mode. The `swdprobe`
CLI (`swdprobe.cli`) is built on it. It never touches the target, which stays with probe-rs:

    from swdprobe import find_probe

    probe = find_probe()
    with probe.use_port(2) as selector:
        subprocess.run(
            ["probe-rs", "download", "--chip", chip, elf],
            env=os.environ | {"PROBE_RS_PROBE": selector},
            check=True,
        )
"""

from .device import USB_PID, USB_VID, UpdateDevice
from .errors import (
    AmbiguousProbe,
    FirmwareTooOld,
    InvalidPort,
    NoCurrentMonitor,
    NoPortSwitching,
    NotRouted,
    PortHeld,
    PortInUse,
    ProbeAccessDenied,
    ProbeBusy,
    ProbeNotFound,
    ProbeTimeout,
    ProtocolError,
    SwdProbeError,
    TargetNotFound,
    UsbError,
)
from .probe import (
    CurrentStats,
    Probe,
    Status,
    Summary,
    find_probe,
    list_probes,
    list_update_devices,
)
from .protocol import CurrentReading, MonitorState, PortInfo, TargetState

__all__ = [
    "USB_PID",
    "USB_VID",
    "AmbiguousProbe",
    "CurrentReading",
    "CurrentStats",
    "FirmwareTooOld",
    "InvalidPort",
    "MonitorState",
    "NoCurrentMonitor",
    "NoPortSwitching",
    "NotRouted",
    "PortHeld",
    "PortInUse",
    "PortInfo",
    "Probe",
    "ProbeAccessDenied",
    "ProbeBusy",
    "ProbeNotFound",
    "ProbeTimeout",
    "ProtocolError",
    "Status",
    "Summary",
    "SwdProbeError",
    "TargetNotFound",
    "TargetState",
    "UpdateDevice",
    "UsbError",
    "find_probe",
    "list_probes",
    "list_update_devices",
]
