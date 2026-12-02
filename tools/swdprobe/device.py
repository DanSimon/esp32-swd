"""USB access to probes: finding them on the bus, and the claim rule that lets the client share
a probe with probe-rs. A `Session` holds one CMSIS-DAP interface only as long as one client
call, and listing never claims one, so it works while another host is attached."""

from __future__ import annotations

import errno
import glob
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import usb.core
import usb.util

from .errors import (
    ProbeAccessDenied,
    ProbeBusy,
    ProbeNotFound,
    ProbeTimeout,
    SwdProbeError,
    UsbError,
)
from .protocol import check_echo

# The USB IDs of a probe in CMSIS-DAP mode: pid.codes' shared test PID, 1209:0001. It is for
# private testing only: it is not unique, so other test devices may use it too, and it must not
# be used on any device that is redistributed, sold or manufactured (such a device needs its own
# VID/PID, here and in the firmware's lib/src/usb.rs).
USB_VID = 0x1209
USB_PID = 0x0001
# In update mode the probe's PHY is switched to the chip's built-in USB-Serial-JTAG, which
# enumerates with Espressif's own IDs. Any ESP32-S3 in that mode looks the same.
UPDATE_VID = 0x303A
UPDATE_PID = 0x1001

# 1209:0001 alone doesn't identify this firmware: any test device may use the shared PID, so a
# probe is also matched on its manufacturer string.
MANUFACTURER = "esp32-swd"

# The CMSIS-DAP v2 bulk interfaces: interface n has endpoints n+1 OUT and 0x81+n IN. Only a
# `multiprobe` build has more than interface 0, one per target port.
EP_OUT = 0x01
EP_IN = 0x81
INTERFACE = 0
# DAP_Info 0xFF reports 512, and a response that size ends with no zero-length packet, so
# read exactly that much: a longer read would wait for one.
READ_LEN = 512
# How long a command may take, and how long to look for leftover responses.
TIMEOUT_MS = 2000
DRAIN_TIMEOUT_MS = 20
# What `Session._resync` sends (DAP_Info, vendor name: short and harmless), and how long it
# waits for the reply.
RESYNC_REQUEST = bytes([0x00, 0x01])
RESYNC_TIMEOUT_MS = 200
# Another client's call is brief, so a failed claim is worth retrying for this long.
CLAIM_TIMEOUT_S = 1.0
CLAIM_POLL_S = 0.05

# What to say when the OS refuses access to a device.
ACCESS_HINT = (
    "permission denied opening the USB device: install the udev rule "
    "(tools/70-esp32-swd.rules in the esp32-swd repo)"
)


@dataclass(frozen=True)
class UpdateDevice:
    """A USB-Serial-JTAG device, which is what a probe becomes in update mode. `serial` is the
    chip's MAC in the same form as a probe's serial. `tty` is the serial port to pass to
    `espflash --port`, or None if there isn't one yet or this isn't Linux."""

    serial: str
    usb_path: str
    tty: str | None


def _find_all(vid: int, pid: int) -> list[Any]:
    """The USB devices with these IDs."""
    try:
        return list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid))
    except usb.core.NoBackendError as e:
        raise SwdProbeError("libusb not found: install it with your package manager") from e


def _usb_path(dev: Any) -> str:
    """Where the device is plugged in, such as `6-2.1`, as sysfs names it."""
    ports = ".".join(str(p) for p in dev.port_numbers or ())
    return f"{dev.bus}-{ports}"


def _read_strings(dev: Any) -> tuple[str | None, str | None] | None:
    """The device's (manufacturer, serial), or None if it left the bus while being read.

    pyusb raises a `ValueError` about langid when it can't read string descriptors, which on
    Linux nearly always means a permissions problem. Passing that off as "no such strings"
    would make a missing udev rule look like "no probes".
    """
    try:
        return dev.manufacturer, dev.serial_number
    except ValueError as e:
        raise ProbeAccessDenied(ACCESS_HINT) from e
    except usb.core.USBError as e:
        if e.errno == errno.EACCES:
            raise ProbeAccessDenied(ACCESS_HINT) from e
        return None


def _interface_count(dev: Any) -> int:
    """How many CMSIS-DAP interfaces the device has, from its cached configuration descriptor
    (no USB traffic). Every interface this firmware has is one, so it's the descriptor's
    interface count; 1 if the descriptor can't be read."""
    try:
        return max(1, int(dev[0].bNumInterfaces))
    except (usb.core.USBError, IndexError, ValueError):
        return 1


@dataclass(frozen=True)
class ProbeDevice:
    """A probe on the bus, from its descriptors alone: its serial, where it's plugged in, and
    how many CMSIS-DAP interfaces it has (one per port on a `multiprobe` build, else 1)."""

    serial: str
    usb_path: str
    interfaces: int


def list_probe_devices() -> list[ProbeDevice]:
    """Each probe running this firmware in CMSIS-DAP mode."""
    found = []
    for dev in _find_all(USB_VID, USB_PID):
        strings = _read_strings(dev)
        if strings is not None and strings[0] == MANUFACTURER and strings[1] is not None:
            found.append(ProbeDevice(strings[1], _usb_path(dev), _interface_count(dev)))
        usb.util.dispose_resources(dev)
    return found


def _tty_for(dev: Any) -> str | None:
    """The serial port Linux gave the device's first interface, or None (best-effort)."""
    for path in glob.glob(f"/sys/bus/usb/devices/{_usb_path(dev)}:1.0/tty/*"):
        return "/dev/" + os.path.basename(path)
    return None


def normalize_serial(serial: str) -> str:
    """A USB-Serial-JTAG serial in a probe's form: `F4:12:FA:E0:43:A8` to `F412FAE043A8`."""
    return serial.replace(":", "").upper()


def list_update_devices() -> list[UpdateDevice]:
    """The USB-Serial-JTAG devices on the bus."""
    found = []
    for dev in _find_all(UPDATE_VID, UPDATE_PID):
        strings = _read_strings(dev)
        usb.util.dispose_resources(dev)
        if strings is not None and strings[1] is not None:
            found.append(UpdateDevice(normalize_serial(strings[1]), _usb_path(dev), _tty_for(dev)))
    return found


class Session:
    """A probe with one of its CMSIS-DAP interfaces claimed: the first of `interfaces` that no
    other client holds. Never calls `set_configuration()`: on a configured probe that resets the
    host's bulk data toggles, which only recent firmware follows."""

    def __init__(self, serial: str, path: str, interfaces: Sequence[int] = (INTERFACE,)) -> None:
        """Name the probe by serial and USB path; nothing is claimed until `open()`."""
        self.serial = serial
        self.path = path
        self.interfaces = tuple(interfaces)
        # The claimed interface, once open.
        self.interface = self.interfaces[0]
        self.dev: Any = None

    @property
    def ep_out(self) -> int:
        """The claimed interface's bulk OUT endpoint address."""
        return EP_OUT + self.interface

    @property
    def ep_in(self) -> int:
        """The claimed interface's bulk IN endpoint address."""
        return EP_IN + self.interface

    def open(self) -> None:
        """Claim an interface and discard anything an earlier client left unread on it."""
        self.dev = self._find()
        self._claim()
        self._drain()

    def close(self) -> None:
        """Release the interface, tolerating a probe that has already left the bus."""
        try:
            usb.util.release_interface(self.dev, self.interface)
        except usb.core.USBError:
            pass
        usb.util.dispose_resources(self.dev)

    def _find(self) -> Any:
        """The USB device of this probe."""
        for dev in _find_all(USB_VID, USB_PID):
            if _usb_path(dev) != self.path:
                continue
            strings = _read_strings(dev)
            if strings is not None and strings[1] == self.serial:
                return dev
        raise ProbeNotFound(f"probe {self.serial} isn't at USB {self.path} any more")

    def _claim(self) -> None:
        """Claim the first free interface, waiting briefly for another client to finish."""
        deadline = time.monotonic() + CLAIM_TIMEOUT_S
        while True:
            for interface in self.interfaces:
                try:
                    if self.dev.is_kernel_driver_active(interface):
                        self.dev.detach_kernel_driver(interface)
                    usb.util.claim_interface(self.dev, interface)
                    self.interface = interface
                    return
                except usb.core.USBError as e:
                    if e.errno == errno.EACCES:
                        raise ProbeAccessDenied(ACCESS_HINT) from e
                    if e.errno != errno.EBUSY:
                        raise UsbError(f"can't claim probe {self.serial}: {e}") from e
                    busy = e
            if time.monotonic() >= deadline:
                raise ProbeBusy(
                    f"{self._what()} is in use by another client, such as probe-rs"
                ) from busy
            time.sleep(CLAIM_POLL_S)

    def _what(self) -> str:
        """The probe, and the interface(s) this session may claim when it isn't just 0."""
        if self.interfaces == (INTERFACE,):
            return f"probe {self.serial}"
        if len(self.interfaces) == 1:
            return f"probe {self.serial} interface {self.interfaces[0]}"
        return f"every interface of probe {self.serial}"

    def _drain(self) -> None:
        """Discard any responses queued on the IN endpoint."""
        while True:
            try:
                self.dev.read(self.ep_in, READ_LEN, timeout=DRAIN_TIMEOUT_MS)
            except usb.core.USBTimeoutError:
                return
            except usb.core.USBError as e:
                raise UsbError(f"can't read probe {self.serial}: {e}") from e

    def _exchange(self, request: bytes) -> bytes:
        """Send one request as a single bulk transfer and read its response."""
        self.dev.write(self.ep_out, request, timeout=TIMEOUT_MS)
        return bytes(self.dev.read(self.ep_in, READ_LEN, timeout=TIMEOUT_MS))

    def _port_reset(self) -> None:
        """Reset the probe's USB port and claim the same interface again. The bus reset puts
        both sides' data toggles back in step, and holding the claim on a one-interface probe
        means no other host is mid-session."""
        try:
            self.dev.reset()
        except usb.core.USBError as e:
            raise UsbError(f"can't reset probe {self.serial}: {e}") from e
        self.close()
        self.interfaces = (self.interface,)
        self.open()

    def _resync(self) -> None:
        """Get this interface's requests and responses back in step without touching the
        others: send a short DAP_Info, which either completes a request the probe is still
        collecting frames for or gets its own reply, then drain whatever came back."""
        self.dev.write(self.ep_out, RESYNC_REQUEST, timeout=TIMEOUT_MS)
        try:
            self.dev.read(self.ep_in, READ_LEN, timeout=RESYNC_TIMEOUT_MS)
        except usb.core.USBTimeoutError:
            pass
        self._drain()

    def _recover(self) -> None:
        """Recover from a timed-out request. A `multiprobe` probe has every build's toggle
        fix, and a bus reset there would end every other interface's session, so it only
        resyncs this interface. A one-interface probe may be old firmware whose toggles a
        repeat SET_CONFIGURATION desynced, which only a bus reset fixes."""
        if _interface_count(self.dev) > 1:
            self._resync()
        else:
            self._port_reset()

    def command(self, request: bytes) -> bytes:
        """Send `request` and return its response, checked to echo the command ID. A timeout
        gets one recovery (`_recover`) and one retry, so `request` must be safe to repeat."""
        try:
            try:
                response = self._exchange(request)
            except usb.core.USBTimeoutError:
                self._recover()
                response = self._exchange(request)
        except usb.core.USBTimeoutError as e:
            raise ProbeTimeout(f"probe {self.serial} didn't answer {request.hex()}") from e
        except usb.core.USBError as e:
            raise UsbError(f"probe {self.serial}: {e}") from e
        check_echo(request, response)
        return response

    def command_rebooting(self, request: bytes) -> bytes | None:
        """`command` for a request that reboots the probe. Returns None if no response came:
        a probe that resets promptly may never deliver one, so only what appears on the bus
        afterwards tells whether it worked."""
        try:
            return self.command(request)
        except (ProbeTimeout, ProbeNotFound, UsbError):
            return None


@contextmanager
def claimed(serial: str, path: str, interfaces: Sequence[int] = (INTERFACE,)) -> Iterator[Session]:
    """Claim the first free one of the probe's `interfaces` for the length of the block."""
    session = Session(serial, path, interfaces)
    session.open()
    try:
        yield session
    finally:
        session.close()
