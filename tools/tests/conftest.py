"""Test fixtures: a fake USB bus under `swdprobe.device`, holding devices that behave like the
probe's firmware, so the library runs with no hardware and no libusb."""

from __future__ import annotations

import errno
import struct
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import usb.core
import usb.util

from swdprobe import USB_PID, USB_VID, device, probe
from swdprobe.device import UPDATE_PID, UPDATE_VID

SERIAL = "F412FAE043A8"
DPIDR = 0x2BA01477
# Poll, the LED and port switching (one interface over several ports), with no current monitor.
FEATURES = 0b1101
# Poll, the LED and several interfaces (one per port).
MULTIPROBE_FEATURES = 0b1_0101
# Poll, the LED, port switching and several interfaces (fewer interfaces than ports).
MATRIX_FEATURES = 0b1_1101
BUSY = usb.core.USBError("Resource busy", errno=errno.EBUSY)


def timeout_error() -> usb.core.USBTimeoutError:
    """Return what pyusb raises when a transfer times out."""
    return usb.core.USBTimeoutError("Operation timed out", errno=errno.ETIMEDOUT)


class FakeDevice:
    """A USB device on the fake bus."""

    def __init__(
        self, vid: int, pid: int, manufacturer: str, serial: str, ports: tuple[int, ...]
    ) -> None:
        self.idVendor = vid
        self.idProduct = pid
        self.bus = 6
        self.port_numbers = ports
        self._manufacturer = manufacturer
        self.serial_number = serial
        # What reading a string descriptor raises, if not None.
        self.string_error: Exception | None = None

    @property
    def manufacturer(self) -> str:
        if self.string_error is not None:
            raise self.string_error
        return self._manufacturer


class FakeProbe(FakeDevice):
    """A probe in CMSIS-DAP mode, answering what the firmware answers. `firmware` is the
    bytes it replies to a request, and None means no reply. Interface n is on endpoints n+1 OUT /
    0x81+n IN and starts routed to port n."""

    def __init__(
        self,
        serial: str = SERIAL,
        manufacturer: str = "esp32-swd",
        ports: tuple[int, ...] = (2, 1),
        port_count: int = 3,
        target: int = 2,
        features: int = FEATURES,
        interfaces: int = 1,
    ) -> None:
        super().__init__(USB_VID, USB_PID, manufacturer, serial, ports)
        self.port_count = port_count
        # Each interface's port.
        self.routes = list(range(interfaces))
        # False: firmware from before the route fields of DAP_Vendor1 and the held status of
        # DAP_Vendor2, whose interfaces each stay on their own port.
        self.vendor1_routes = True
        self.target = target
        self.features = features
        self.interfaces = interfaces
        # Responses queued on each interface's IN endpoint; `inbox` is interface 0's.
        self.inboxes: dict[int, deque[bytes]] = {n: deque() for n in range(interfaces)}
        self.inbox = self.inboxes[0]
        self.requests: list[bytes] = []
        # The interface each request came in on.
        self.request_interfaces: list[int] = []
        # The interface of the request being answered.
        self.interface = 0
        self.claims = 0
        # Interfaces this host holds, and interfaces another client holds (claiming them is
        # refused as busy).
        self.held: set[int] = set()
        self.busy: set[int] = set()
        self.resets = 0
        # Requests to ignore until the next port reset, as a probe does whose data toggles
        # are out of step with the host's.
        self.deaf = False
        # How many more requests to absorb without a reply, as a packet loop does while it
        # collects the rest of a request an aborted client left unfinished.
        self.swallow = 0
        # What claiming raises, if not None.
        self.claim_error: Exception | None = None
        # Run after each request, to change what the probe does next.
        self.after_request: Callable[[bytes], None] = lambda _: None
        # The current monitor, as DAP_Vendor4 reports it: state (0 none, 1 not answering,
        # 2 reading), sample count, age and (bus mV, current mA, power mW). `vendor4` false is
        # firmware from before the command.
        self.vendor4 = True
        self.monitor = 0
        self.monitor_sample = 0
        self.monitor_age_ms = 0
        self.monitor_values = (0.0, 0.0, 0.0)
        # Polling, as DAP_Vendor5 reports it: bit n set while port n is polled, every port at
        # boot on a build with `poll`. `vendor5` false is firmware from before the command.
        self.vendor5 = True
        self.polled = (1 << port_count) - 1 if features & 1 else 0

    def __getitem__(self, index: int) -> SimpleNamespace:
        """Return configuration descriptor `index`, as pyusb reads it from its cache."""
        if index != 0:
            raise IndexError(index)
        return SimpleNamespace(bNumInterfaces=self.interfaces)

    @property
    def claimed(self) -> bool:
        """Whether this host holds any interface."""
        return bool(self.held)

    @property
    def selected(self) -> int:
        """Interface 0's port."""
        return self.routes[0]

    @selected.setter
    def selected(self, port: int) -> None:
        self.routes[0] = port

    def is_kernel_driver_active(self, interface: int) -> bool:
        return False

    def reset(self) -> None:
        self.resets += 1
        self.deaf = False
        self.held.clear()

    def set_configuration(self) -> None:
        raise AssertionError("set_configuration() on a configured probe desyncs its toggles")

    def _interface(self, endpoint: int, base: int) -> int:
        """Return the interface an endpoint belongs to, asserting this host holds it."""
        interface = endpoint - base
        assert interface in self.held, f"endpoint {endpoint:#04x} without its interface's claim"
        return interface

    def write(self, endpoint: int, data: bytes, timeout: int) -> None:
        interface = self._interface(endpoint, 0x01)
        self.requests.append(bytes(data))
        self.request_interfaces.append(interface)
        self.interface = interface
        if self.swallow:
            self.swallow -= 1
        elif not self.deaf:
            reply = self.firmware(bytes(data))
            if reply is not None:
                self.inboxes[interface].append(reply)
        self.after_request(bytes(data))

    def read(self, endpoint: int, size: int, timeout: int) -> bytes:
        inbox = self.inboxes[self._interface(endpoint, 0x81)]
        if not inbox:
            raise timeout_error()
        return inbox.popleft()

    def firmware(self, request: bytes) -> bytes | None:
        # The port the wire is on for this request: the asking interface's.
        port = self.routes[self.interface]
        match request[0]:
            case 0x00 if request[1] == 0x09:
                return b"\x00\x05" + b"0.2.0"
            case 0x80:
                return b"\x80\x00"
            case 0x81:
                head = bytes([0x81, 0x00, self.port_count, port])
                if not self.vendor1_routes:
                    return head
                return head + bytes([self.interfaces, self.interface, *self.routes])
            case 0x82:
                to = request[1]
                if to >= self.port_count:
                    return b"\x82\xff"
                if to != port and to in self.routes:
                    return b"\x82\x01" if self.vendor1_routes else b"\x82\xff"
                self.routes[self.interface] = to
                return b"\x82\x00"
            case 0x83:
                polled = self.polled >> port & 1 or not self.vendor5
                target = self.target if polled else 0
                dpidr = DPIDR if target == 2 else 0
                head = bytes([0x83, 0x00, 2, self.features, target])
                return head + dpidr.to_bytes(4, "little")
            case 0x84 if self.vendor4:
                reading = self.monitor == 2
                age = self.monitor_age_ms if reading else 0
                values = self.monitor_values if reading else (0.0, 0.0, 0.0)
                head = bytes([0x84, 0x00, self.monitor])
                return head + struct.pack("<II3f", self.monitor_sample, age, *values)
            case 0x85 if self.vendor5:
                which, action = request[1], request[2]
                if action > 2 or (which != 0xFF and which >= self.port_count):
                    return b"\x85\xff"
                bits = (1 << self.port_count) - 1 if which == 0xFF else 1 << which
                if action == 0:
                    self.polled &= ~bits
                elif action == 1:
                    self.polled |= bits
                return b"\x85\x00" + self.polled.to_bytes(4, "little")
            case _:
                return bytes([request[0], 0xFF])


class FakeBus:
    """The devices on the fake USB bus, and what's been done to them."""

    def __init__(self) -> None:
        self.devices: list[FakeDevice] = []

    def add_update_device(
        self, serial: str = "F4:12:FA:E0:43:A8", ports: tuple[int, ...] = (2, 1)
    ) -> FakeDevice:
        dev = FakeDevice(UPDATE_VID, UPDATE_PID, "Espressif", serial, ports)
        self.devices.append(dev)
        return dev

    def add_probe(self, **kwargs: Any) -> FakeProbe:
        probe = FakeProbe(**kwargs)
        self.devices.append(probe)
        return probe

    def add_multiprobe(self, ports: int = 4, **kwargs: Any) -> FakeProbe:
        """Add a probe with one interface per port."""
        kwargs.setdefault("features", MULTIPROBE_FEATURES)
        return self.add_probe(port_count=ports, interfaces=ports, **kwargs)

    def add_matrix(self, ports: int = 4, interfaces: int = 2, **kwargs: Any) -> FakeProbe:
        """Add a probe with fewer interfaces than ports."""
        kwargs.setdefault("features", MATRIX_FEATURES)
        return self.add_probe(port_count=ports, interfaces=interfaces, **kwargs)


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeBus]:
    """Yield a fake bus with no devices, and a private lock directory."""
    fake = FakeBus()

    def find(find_all: bool, idVendor: int, idProduct: int) -> Iterator[FakeDevice]:
        assert find_all
        return iter([d for d in fake.devices if (d.idVendor, d.idProduct) == (idVendor, idProduct)])

    def claim_interface(dev: FakeProbe, interface: int) -> None:
        assert 0 <= interface < dev.interfaces, f"no interface {interface}"
        if dev.claim_error is not None:
            raise dev.claim_error
        if interface in dev.busy:
            raise BUSY
        assert not dev.held, "a second interface claimed in one session"
        dev.held.add(interface)
        dev.claims += 1

    def release_interface(dev: FakeProbe, interface: int) -> None:
        dev.held.discard(interface)

    monkeypatch.setattr(usb.core, "find", find)
    monkeypatch.setattr(usb.util, "claim_interface", claim_interface)
    monkeypatch.setattr(usb.util, "release_interface", release_interface)
    monkeypatch.setattr(usb.util, "dispose_resources", lambda dev: None)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("SWDPROBE_SERIAL", raising=False)
    # Keep waits on a busy claim or a missing tty short.
    monkeypatch.setattr(device, "CLAIM_TIMEOUT_S", 0.02)
    monkeypatch.setattr(device, "CLAIM_POLL_S", 0.001)
    monkeypatch.setattr(probe, "TTY_TIMEOUT_S", 0.02)
    monkeypatch.setattr(probe, "POLL_S", 0.001)
    monkeypatch.setattr(probe, "PORT_SETTLE_S", 0.0)
    yield fake
