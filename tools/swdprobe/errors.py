"""Exceptions raised by the swdprobe library. All derive from `SwdProbeError`, so callers can
catch everything the probe or its USB connection can throw with one clause."""

from __future__ import annotations


class SwdProbeError(Exception):
    """Base class of every swdprobe error."""


class ProbeNotFound(SwdProbeError):
    """No probe matches, or the probe has left the bus."""


class AmbiguousProbe(SwdProbeError):
    """Several probes match and nothing says which one to use."""


class ProbeAccessDenied(SwdProbeError, PermissionError):
    """The OS won't let this user open the probe (usually a missing udev rule)."""


class ProbeBusy(SwdProbeError):
    """Another client, such as probe-rs, holds the probe's USB interface."""


class PortInUse(SwdProbeError):
    """Another process holds the probe's lock, so its port can't be changed."""


class InvalidPort(SwdProbeError, ValueError):
    """The port number is past the end of the probe's ports, or isn't the selected one."""


class NoPortSwitching(SwdProbeError):
    """The probe has one CMSIS-DAP interface per port (a `multiprobe` build), so there's no port
    to select: each port is reached through its own interface and probe-rs selector."""


class TargetNotFound(SwdProbeError):
    """The probe didn't see a target in time, or can't look for one."""


class NoCurrentMonitor(SwdProbeError):
    """The probe has no current reading: its build has no current monitor (`built_in` false),
    or the monitor's chip isn't answering (`built_in` true)."""

    def __init__(self, message: str, built_in: bool) -> None:
        """`built_in` says whether the probe's build has a current monitor at all."""
        super().__init__(message)
        self.built_in = built_in


class ProbeTimeout(SwdProbeError, TimeoutError):
    """The probe didn't answer, or didn't reach the expected state, in time."""


class ProtocolError(SwdProbeError):
    """The probe's response wasn't what the protocol promises."""


class FirmwareTooOld(ProtocolError):
    """The probe's firmware is from before a command this call needs: update the firmware."""


class UsbError(SwdProbeError):
    """A USB transfer failed for a reason other than a timeout."""
