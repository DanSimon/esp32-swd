"""A minimal CMSIS-DAP v2 host over pyusb that drives the probe directly, so the tests
send exactly the packets they mean to and count every ACK, with no host library's retries
in between. It covers SWD bring-up, MEM-AP 0 word access, halting the core, and the
probe's vendor commands."""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field
from typing import Any

# pid.codes' shared test PID: not unique, for private testing only, so a probe
# is matched on its manufacturer string and serial too.
VID = 0x1209
PID = 0x0001
MANUFACTURER = "esp32-swd"
# Interface n's bulk endpoints are EP_OUT + n and EP_IN + n. Only a build with several
# interfaces has interfaces past 0.
EP_OUT = 0x01
EP_IN = 0x81
# Bulk max packet size: requests and responses are split into frames this long.
FRAME = 64
# The packet size DAP_Info 0xFF reports. Read exactly this much: a response this size
# ends with no ZLP, so a longer read would wait for one (docs/cmsis-dap.md#usb-framing).
PACKET_SIZE = 512
READ_LEN = PACKET_SIZE
TIMEOUT_MS = 1000
# How long a newly selected board's wire takes to settle before the first SWD
# transfer; swdprobe waits the same.
PORT_SETTLE_S = 0.1

# Command IDs.
DAP_INFO = 0x00
DAP_HOST_STATUS = 0x01
DAP_CONNECT = 0x02
DAP_DISCONNECT = 0x03
DAP_TRANSFER_CONFIGURE = 0x04
DAP_TRANSFER = 0x05
DAP_TRANSFER_BLOCK = 0x06
DAP_WRITE_ABORT = 0x08
DAP_DELAY = 0x09
DAP_SWJ_PINS = 0x10
DAP_SWJ_CLOCK = 0x11
DAP_SWJ_SEQUENCE = 0x12
DAP_SWD_CONFIGURE = 0x13
DAP_SWD_SEQUENCE = 0x1D
DAP_VENDOR1 = 0x81  # port info
DAP_VENDOR2 = 0x82  # port select
DAP_VENDOR3 = 0x83  # probe status
DAP_VENDOR4 = 0x84  # current monitor reading
DAP_VENDOR5 = 0x85  # polling switch
# DAP_Vendor2 statuses: routed, held by another interface, past the last port.
PORT_OK = 0x00
PORT_HELD = 0x01
PORT_INVALID = 0xFF
# A command's status byte.
DAP_OK = 0x00
DAP_ERROR = 0xFF

# DAP_SWJ_Pins bits.
PIN_SWCLK = 1 << 0
PIN_SWDIO = 1 << 1
PIN_NRESET = 1 << 7

# DAP_Info string IDs.
INFO_SERIAL = 0x03
INFO_FIRMWARE_VERSION = 0x09

# DAP_Vendor3 feature bits and target states.
FEATURE_POLL = 1 << 0
FEATURE_CURRENT_MONITOR = 1 << 1
FEATURE_NEOPIXEL = 1 << 2
FEATURE_PORT_SWITCHING = 1 << 3
FEATURE_MULTI_INTERFACE = 1 << 4
FEATURE_PORT_LEDS = 1 << 5
TARGET_UNKNOWN = 0
TARGET_ABSENT = 1
TARGET_PRESENT = 2
# DAP_Vendor4 monitor states, and the response's length.
MONITOR_NONE = 0
MONITOR_NOT_ANSWERING = 1
MONITOR_READING = 2
CURRENT_LEN = 23
# DAP_Vendor5 actions, and the port byte that means every port.
POLL_OFF = 0
POLL_ON = 1
POLL_REPORT = 2
EVERY_PORT = 0xFF

#: TARGETSEL values `read_dpidr` tries before a plain line reset, the
#: firmware's list (`MULTIDROP_TARGETS` in swd-probe/src/poll.rs): RP2040 core 0.
MULTIDROP_TARGETS = (0x0100_2927,)

# DAP_Transfer request bytes: APnDP (bit 0), RnW (bit 1), A[3:2] (bits 2-3).
DP_R_DPIDR = 0x02
DP_W_ABORT = 0x00
DP_R_CTRL_STAT = 0x06
DP_W_CTRL_STAT = 0x04
DP_W_SELECT = 0x08
DP_R_RDBUFF = 0x0E
AP_R_CSW = 0x03
AP_W_CSW = 0x01
AP_W_TAR = 0x05
AP_R_DRW = 0x0F
AP_W_DRW = 0x0D
# AP register 0xFC (IDR) with SELECT.APBANKSEL = 0xF.
AP_R_IDR = 0x0F
# DAP_Transfer request bits the probe doesn't implement, and refuses: value
# match (on a read, followed by the 4-byte match value), match mask (on a
# write, its value being the mask) and timestamp.
XFER_VALUE_MATCH = 1 << 4
XFER_MATCH_MASK = 1 << 5
XFER_TIMESTAMP = 1 << 7

# Transfer response: the ACK of the last transfer, plus the protocol-error bit.
ACK_OK = 0x01
ACK_WAIT = 0x02
ACK_FAULT = 0x04
ACK_NONE = 0x07
PROTOCOL_ERROR = 0x08
# A DPIDR read request with its parity bit flipped: a protocol error, after
# which a DPv2 DP stays silent until a line reset.
BAD_PARITY_READ = 0x85

ABORT_CLEAR_ALL = 0x1E
CSYSPWRUPREQ = 1 << 30
CDBGPWRUPREQ = 1 << 28
CSYSPWRUPACK = 1 << 31
CDBGPWRUPACK = 1 << 29
# MEM-AP CSW: 32-bit accesses, TAR auto-increment, the usual Cortex-M HPROT.
CSW_WORD_INC = 0x2300_0012
# Auto-increment only wraps within a 1 KiB block of TAR.
TAR_INC_BLOCK = 0x400
# Cortex-M Debug Halting Control and Status Register, and its key and bits.
DHCSR = 0xE000_EDF0
DHCSR_KEY = 0xA05F_0000
DHCSR_C_DEBUGEN = 1 << 0
DHCSR_C_HALT = 1 << 1
DHCSR_S_HALT = 1 << 17
DHCSR_S_LOCKUP = 1 << 19
# NVIC interrupt set-enable and priority registers (one byte per IRQ, four per
# word). A system reset clears both.
NVIC_ISER0 = 0xE000_E100
NVIC_IPR0 = 0xE000_E400
# DHCSR reads to allow before a halt request is reported as done.
HALT_POLLS = 20
# DAP_ResetTarget response: (command, status, execute).
DAP_RESET_TARGET = 0x0A


class DapError(Exception):
    """A response that isn't the one CMSIS-DAP requires for the request."""


@dataclass
class Transfer:
    """One DAP_Transfer or DAP_TransferBlock response: how many transfers
    completed, the response byte (last ACK, plus `PROTOCOL_ERROR`) and the
    words read."""

    count: int
    resp: int
    words: list[int] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.resp == ACK_OK


@dataclass
class Status:
    """A DAP_Vendor3 response."""

    status: int
    layout: int
    features: int
    target: int
    dpidr: int


@dataclass
class Routes:
    """The routes in a DAP_Vendor1 response: the interface count, the asking interface,
    and each interface's port (`ports[n]` is interface n's)."""

    interfaces: int
    interface: int
    ports: tuple[int, ...]


@dataclass
class Current:
    """A DAP_Vendor4 response, as the probe sent it."""

    status: int
    monitor: int
    sample: int
    age_ms: int
    bus_voltage_mv: float
    current_ma: float
    power_mw: float
    length: int


def resp_name(resp: int) -> str:
    """Return the response byte as text: `OK`, `WAIT`, `FAULT`, `NO_ACK`,
    `PROTOCOL_ERROR` or the raw value."""
    if resp & PROTOCOL_ERROR:
        return "PROTOCOL_ERROR"
    return {ACK_OK: "OK", ACK_WAIT: "WAIT", ACK_FAULT: "FAULT", ACK_NONE: "NO_ACK"}.get(
        resp, f"{resp:#04x}"
    )


def find(serial: str) -> Any:
    """Return the USB device with this serial and the esp32-swd manufacturer string
    (see `VID`), or None."""
    import usb.core

    def match(dev: Any) -> bool:
        try:
            return bool(dev.manufacturer == MANUFACTURER and dev.serial_number == serial)
        except usb.core.USBError, ValueError:  # no access, or no serial string
            return False

    return usb.core.find(idVendor=VID, idProduct=PID, custom_match=match)


class Dap:
    """A CMSIS-DAP v2 session on bulk interface `iface` of the probe with USB serial
    `serial`. Use as a context manager: entering claims the interface; exiting sends
    DAP_Disconnect and releases it."""

    def __init__(self, serial: str, timeout_ms: int = TIMEOUT_MS, iface: int = 0) -> None:
        self.serial = serial
        self.timeout_ms = timeout_ms
        self.iface = iface
        self.ep_out = EP_OUT + iface
        self.ep_in = EP_IN + iface
        self.dev: Any = None

    def __repr__(self) -> str:
        return f"Dap({self.serial!r}, iface={self.iface})"

    def __enter__(self) -> Dap:
        import usb.util

        dev = find(self.serial)
        if dev is None:
            raise DapError(f"probe {VID:04x}:{PID:04x}:{self.serial} not found")
        if dev.is_kernel_driver_active(self.iface):
            dev.detach_kernel_driver(self.iface)
        usb.util.claim_interface(dev, self.iface)
        self.dev = dev
        self.drain()
        return self

    def __exit__(self, *exc: object) -> None:
        import usb.core
        import usb.util

        try:
            self.command(bytes([DAP_DISCONNECT]))
        except DapError, usb.core.USBError:
            pass
        usb.util.release_interface(self.dev, self.iface)
        usb.util.dispose_resources(self.dev)

    def write_raw(self, packet: bytes) -> None:
        """Send one request as a single bulk OUT transfer of exactly its
        length, as probe-rs does (no ZLP after a whole number of frames)."""
        self.dev.write(self.ep_out, packet, timeout=self.timeout_ms)

    def read_raw(self, timeout_ms: int | None = None) -> bytes:
        """Return one response (one bulk IN transfer)."""
        data = self.dev.read(self.ep_in, READ_LEN, timeout=timeout_ms or self.timeout_ms)
        return bytes(data)

    def drain(self) -> int:
        """Discard any responses still queued on the IN endpoint (after a timeout, say)
        and return how many there were."""
        import usb.core

        n = 0
        while True:
            try:
                self.dev.read(self.ep_in, READ_LEN, timeout=20)
            except usb.core.USBTimeoutError:
                return n
            n += 1

    def command(self, packet: bytes) -> bytes:
        """Send a request and return its response. Raise DapError if the command ID
        doesn't echo back; USB errors (a timeout) propagate as they are."""
        self.write_raw(packet)
        resp = self.read_raw()
        if not resp:
            raise DapError(f"empty response to command {packet[0]:#04x}")
        if resp[0] != packet[0]:
            raise DapError(f"response to command {resp[0]:#04x}, expected {packet[0]:#04x}")
        return resp

    def info_str(self, info_id: int) -> str:
        resp = self.command(bytes([DAP_INFO, info_id]))
        return resp[2 : 2 + resp[1]].decode(errors="replace")

    def connect(self) -> None:
        resp = self.command(bytes([DAP_CONNECT, 1]))
        if resp[1] != 1:
            raise DapError(f"DAP_Connect(SWD) returned {resp[1]}")

    def transfer_configure(self, idle: int = 0, wait_retry: int = 0xFFFF, match_retry: int = 0):
        self.command(
            bytes([DAP_TRANSFER_CONFIGURE, idle])
            + wait_retry.to_bytes(2, "little")
            + match_retry.to_bytes(2, "little")
        )

    def port_info(self) -> tuple[int, int]:
        """Return (port count, this interface's port)."""
        resp = self.command(bytes([DAP_VENDOR1]))
        if resp[1] != PORT_OK:
            raise DapError(f"DAP_Vendor1 failed: {resp.hex()}")
        return resp[2], resp[3]

    def routes(self) -> Routes:
        """Return the routes DAP_Vendor1 reports after the port fields. Raise DapError if
        the response lacks them."""
        resp = self.command(bytes([DAP_VENDOR1]))
        if resp[1] != PORT_OK or len(resp) < 6 or len(resp) < 6 + resp[4]:
            raise DapError(f"DAP_Vendor1 without routes: {resp.hex()}")
        return Routes(resp[4], resp[5], tuple(resp[6 : 6 + resp[4]]))

    def port_select(self, port: int) -> int:
        """Route this interface to `port` and return the status byte (`PORT_OK`,
        `PORT_HELD` or `PORT_INVALID`)."""
        return self.command(bytes([DAP_VENDOR2, port]))[1]

    def select_port(self, port: int) -> None:
        """Route this interface to `port`, raising if the probe refuses it, and let the
        port's wire settle."""
        status = self.port_select(port)
        if status != PORT_OK:
            raise DapError(f"port {port} refused: {status:#04x}")
        time.sleep(PORT_SETTLE_S)

    def status(self) -> Status:
        """Return the probe's status; never touches the SWD wire."""
        resp = self.command(bytes([DAP_VENDOR3]))
        if len(resp) < 9:
            raise DapError(f"short DAP_Vendor3 response: {resp.hex()}")
        return Status(resp[1], resp[2], resp[3], resp[4], int.from_bytes(resp[5:9], "little"))

    def current(self) -> Current:
        """Return the current monitor's latest reading; never touches the SWD wire."""
        resp = self.command(bytes([DAP_VENDOR4]))
        if len(resp) < CURRENT_LEN:
            raise DapError(f"short DAP_Vendor4 response: {resp.hex()}")
        sample, age, bus, current, power = struct.unpack_from("<II3f", resp, 3)
        return Current(resp[1], resp[2], sample, age, bus, current, power, len(resp))

    def polling(self, port: int = EVERY_PORT, action: int = POLL_REPORT) -> int | None:
        """Send DAP_Vendor5 `action` for `port` (`EVERY_PORT` for all) and return the
        polled ports afterwards as a bit mask, or None if the probe refused. Never
        touches the SWD wire."""
        resp = self.command(bytes([DAP_VENDOR5, port, action]))
        if resp[1:] == bytes([DAP_ERROR]):
            return None
        if len(resp) != 6 or resp[1] != DAP_OK:
            raise DapError(f"bad DAP_Vendor5 response: {resp.hex()}")
        return int.from_bytes(resp[2:6], "little")

    def polled(self) -> int:
        """Return which ports are polled, as a bit mask."""
        mask = self.polling()
        if mask is None:
            raise DapError("DAP_Vendor5 report refused: firmware without the polling switch")
        return mask

    def disconnect(self) -> None:
        self.command(bytes([DAP_DISCONNECT]))

    def swj_clock(self, hz: int) -> int:
        """Ask for an SWD clock of `hz` (DAP_SWJ_Clock) and return the status byte."""
        return self.command(bytes([DAP_SWJ_CLOCK]) + hz.to_bytes(4, "little"))[1]

    def set_clock(self, hz: int) -> None:
        """Set the SWD clock to `hz`, raising DapError unless the probe answers DAP_OK."""
        status = self.swj_clock(hz)
        if status != DAP_OK:
            raise DapError(f"DAP_SWJ_Clock {hz} Hz: status {status:#04x}")

    def swj_sequence(self, bits: int, data: bytes) -> None:
        self.command(bytes([DAP_SWJ_SEQUENCE, bits & 0xFF]) + data)

    def swd_capture(self, cycles: int) -> int:
        """Clock `cycles` (1 to 64) with SWDIO released, in one DAP_SWD_Sequence input
        sequence, and return the captured bits, first cycle in bit 0. As in a transfer,
        each captured bit comes from the line one cycle after its own."""
        resp = self.command(bytes([DAP_SWD_SEQUENCE, 1, 0x80 | (cycles & 0x3F)]))
        if resp[1] != 0:
            raise DapError(f"DAP_SWD_Sequence failed: {resp.hex()}")
        return int.from_bytes(resp[2:], "little") & ((1 << cycles) - 1)

    def write_abort(self, value: int = ABORT_CLEAR_ALL) -> None:
        self.command(bytes([DAP_WRITE_ABORT, 0]) + value.to_bytes(4, "little"))

    def swj_pins(self, out: int, select: int, wait_us: int = 0) -> int:
        """Drive the `select`ed pins to their `out` levels (DAP_SWJ_Pins), wait up to
        `wait_us` for them to read so, and return every pin's level."""
        resp = self.command(bytes([DAP_SWJ_PINS, out, select]) + wait_us.to_bytes(4, "little"))
        if len(resp) != 2:
            raise DapError(f"bad DAP_SWJ_Pins response: {resp.hex()}")
        return resp[1]

    def pins(self) -> int:
        """Return every pin's level, through a DAP_SWJ_Pins that drives nothing."""
        return self.swj_pins(0, 0)

    def nreset(self, level: int, wait_us: int = 0) -> int:
        """Drive nRESET (0 asserts it, 1 releases it) and return the pins' levels."""
        return self.swj_pins(PIN_NRESET if level else 0, PIN_NRESET, wait_us)

    def swd_configure(self, config: int) -> None:
        """Send DAP_SWD_Configure: bits 0-1 are the turnaround period less one, bit 2
        asks for a data phase even after WAIT or FAULT."""
        resp = self.command(bytes([DAP_SWD_CONFIGURE, config]))
        if resp[1] != DAP_OK:
            raise DapError(f"DAP_SWD_Configure failed: {resp.hex()}")

    def transfer_packet(self, ops: list[tuple[int, int | None]]) -> bytes:
        """Return the DAP_Transfer request for `ops`: (request byte, value) pairs, the
        value None for a read."""
        body = bytearray([DAP_TRANSFER, 0, len(ops)])
        for req, value in ops:
            body.append(req)
            if value is not None:
                body += value.to_bytes(4, "little")
        return bytes(body)

    def transfer(self, ops: list[tuple[int, int | None]]) -> Transfer:
        """Run one DAP_Transfer of `ops` (see `transfer_packet`)."""
        return self.parse_transfer(self.command(self.transfer_packet(ops)))

    @staticmethod
    def parse_transfer(resp: bytes) -> Transfer:
        count, status = resp[1], resp[2]
        data = resp[3:]
        if len(data) % 4:
            raise DapError(f"DAP_Transfer data is {len(data)} bytes")
        words = [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)]
        return Transfer(count, status, words)

    def transfer_block_read(self, req: int, count: int) -> Transfer:
        """Read one register `count` times in a DAP_TransferBlock."""
        resp = self.command(
            bytes([DAP_TRANSFER_BLOCK, 0]) + count.to_bytes(2, "little") + bytes([req])
        )
        done = int.from_bytes(resp[1:3], "little")
        data = resp[4:]
        if len(data) != 4 * done:
            raise DapError(f"DAP_TransferBlock: {done} words done but {len(data)} data bytes")
        words = [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)]
        return Transfer(done, resp[3], words)

    def transfer_block_write(self, req: int, words: list[int]) -> Transfer:
        """Write each of `words` to one register in a DAP_TransferBlock."""
        body = b"".join(w.to_bytes(4, "little") for w in words)
        resp = self.command(
            bytes([DAP_TRANSFER_BLOCK, 0]) + len(words).to_bytes(2, "little") + bytes([req]) + body
        )
        if len(resp) != 4:
            raise DapError(f"bad DAP_TransferBlock write response: {resp.hex()}")
        return Transfer(int.from_bytes(resp[1:3], "little"), resp[3])

    def jtag_to_swd(self) -> None:
        """Send a line reset, the JTAG-to-SWD select sequence, a line reset and idle."""
        self.swj_sequence(56, b"\xff" * 7)
        self.swj_sequence(16, b"\x9e\xe7")
        self.swj_sequence(56, b"\xff" * 7)
        self.swj_sequence(8, b"\x00")

    def select_multidrop(self, targetsel: int) -> None:
        """Wake a dormant multidrop DP and select the one whose TARGETID is
        `targetsel`, with the bits probe-rs sends (docs/swd-driver.md#swd-multidrop).
        A value no DP matches deselects them all."""
        bits: list[int] = []

        def push(value: int, count: int) -> None:
            bits.extend((value >> i) & 1 for i in range(count))

        push(0x7_FFFF_FFFF_FFFF, 51)  # line reset
        push(0x33BB_BBBA, 31)  # JTAG-to-dormant
        push(0xFF, 8)
        push(0x19BC_0EA2_E3DD_AFE9_8685_2D95_6209_F392, 128)  # selection alert
        push(0x1A0, 12)  # SWD activation
        push(0x7_FFFF_FFFF_FFFF, 54)  # line reset, the last 3 low: idle
        # The TARGETSEL write's header, then its ACK phase released: no DP drives it.
        push(0x1F99, 13)
        push(targetsel, 32)
        push(targetsel.bit_count() & 1, 1)
        push(0, 2)
        # Pieces of 64 bits or fewer, none of them 1 bit long (docs/known-issues.md).
        for start in range(0, len(bits), 64):
            piece = bits[start : start + 64]
            value = sum(b << i for i, b in enumerate(piece))
            self.swj_sequence(len(piece), value.to_bytes((len(piece) + 7) // 8, "little"))

    def read_dpidr(self) -> int:
        """Connect, switch the wire to SWD and return DPIDR, touching nothing past the
        DP, so it works on a board whose debug port is closed, where `attach` fails.
        Tries each of `MULTIDROP_TARGETS` before a plain JTAG-to-SWD switch; that
        order matters (hwtests/README.md#boards)."""
        self.connect()
        self.transfer_configure()
        for targetsel in MULTIDROP_TARGETS:
            self.select_multidrop(targetsel)
            x = self.transfer([(DP_R_DPIDR, None)])
            if x.ok:
                return x.words[0]
        self.jtag_to_swd()
        return self.dp_read(DP_R_DPIDR)

    def attach(self) -> int:
        """Connect, switch the wire to SWD, power the DP up, set MEM-AP 0 up for word
        access and return DPIDR."""
        dpidr = self.read_dpidr()
        self.write_abort()
        self.expect_ok(
            self.transfer([(DP_W_SELECT, 0), (DP_W_CTRL_STAT, CSYSPWRUPREQ | CDBGPWRUPREQ)]),
            "power-up request",
        )
        for _ in range(100):
            cs = self.dp_read(DP_R_CTRL_STAT)
            if cs & (CSYSPWRUPACK | CDBGPWRUPACK) == CSYSPWRUPACK | CDBGPWRUPACK:
                break
        else:
            raise DapError(f"DP never powered up: CTRL/STAT {cs:#010x}")
        self.expect_ok(self.transfer([(AP_W_CSW, CSW_WORD_INC)]), "CSW write")
        return dpidr

    def lock_out(self) -> bool:
        """Send a request with bad parity and return whether the DP then stays silent
        until a line reset, as a DPv2 one does. Leaves it locked out if so."""
        self.swj_sequence(16, bytes([BAD_PARITY_READ, 0x00]))
        return not self.transfer([(DP_R_DPIDR, None)]).ok

    def resync(self) -> None:
        """Get requests and responses back in step after a timeout. A short DAP_Info
        either completes a request the probe is still collecting frames for or gets its
        own reply; whatever comes back is then drained."""
        import usb.core

        try:
            self.write_raw(bytes([DAP_INFO, 0x01]))
            self.read_raw(timeout_ms=200)
        except usb.core.USBTimeoutError:
            pass
        self.drain()

    def reconfigure(self) -> None:
        """Re-send SET_CONFIGURATION to the configured probe, as libusb's
        set_configuration() does; the host resets its bulk data toggles to DATA0, so
        the probe must reset its own. Linux refuses it while another handle holds any
        of the probe's interfaces."""
        import usb.util

        usb.util.release_interface(self.dev, self.iface)
        self.dev.set_configuration()
        usb.util.claim_interface(self.dev, self.iface)

    def port_reset(self) -> None:
        """Reset the probe's USB port, which puts both sides' data toggles back in
        step. On a build with several interfaces it ends every interface's session."""
        self.dev.reset()

    def recover(self) -> int:
        """Recover from a failed transfer: resync the USB framing, clear the DP's
        sticky errors, bring the wire up again and return DPIDR."""
        self.resync()
        return self.attach()

    @staticmethod
    def expect_ok(x: Transfer, what: str) -> Transfer:
        if not x.ok:
            raise DapError(f"{what}: {resp_name(x.resp)} after {x.count} transfer(s)")
        return x

    def dp_read(self, req: int) -> int:
        return self.expect_ok(self.transfer([(req, None)]), f"DP read {req:#04x}").words[0]

    def ap_idr(self) -> int:
        x = self.transfer([(DP_W_SELECT, 0xF0), (AP_R_IDR, None), (DP_W_SELECT, 0)])
        return self.expect_ok(x, "AP IDR read").words[0]

    def read_word(self, addr: int) -> int:
        x = self.transfer([(AP_W_TAR, addr), (AP_R_DRW, None)])
        return self.expect_ok(x, f"read {addr:#010x}").words[0]

    def write_word(self, addr: int, value: int) -> None:
        x = self.transfer([(AP_W_TAR, addr), (AP_W_DRW, value), (DP_R_RDBUFF, None)])
        self.expect_ok(x, f"write {addr:#010x}")

    def halt(self) -> None:
        """Halt the core (C_DEBUGEN + C_HALT) and wait up to `HALT_POLLS` DHCSR reads
        for S_HALT, which can lag the write. Raise DapError if it never comes."""
        self.write_word(DHCSR, DHCSR_KEY | DHCSR_C_DEBUGEN | DHCSR_C_HALT)
        for _ in range(HALT_POLLS):
            if self.is_halted():
                return
        raise DapError(f"core didn't halt: DHCSR {self.read_word(DHCSR):#010x}")

    def debug_enable(self) -> None:
        """Set C_DEBUGEN without halting the core."""
        self.write_word(DHCSR, DHCSR_KEY | DHCSR_C_DEBUGEN)

    def resume(self) -> None:
        """Let the core run and leave debug (clears C_HALT and C_DEBUGEN)."""
        self.write_word(DHCSR, DHCSR_KEY)

    def is_halted(self) -> bool:
        return bool(self.read_word(DHCSR) & DHCSR_S_HALT)

    def reset_target(self) -> int:
        """Send DAP_ResetTarget and return its Execute byte: 1 if the probe pulsed
        nRESET, 0 if the port has no nRESET line."""
        resp = self.command(bytes([DAP_RESET_TARGET]))
        if len(resp) < 3 or resp[1] != 0:
            raise DapError(f"bad DAP_ResetTarget response: {resp.hex()}")
        return resp[2]

    def read_block(self, addr: int, count: int) -> Transfer:
        """Read `count` words from `addr` in one DAP_TransferBlock. Return the block
        response, or the TAR write's if that failed. Raise ValueError if the words
        cross a 1 KiB TAR block."""
        if addr // TAR_INC_BLOCK != (addr + 4 * count - 1) // TAR_INC_BLOCK:
            raise ValueError(f"{count} words at {addr:#x} cross a 1 KiB TAR block")
        tar = self.transfer([(AP_W_TAR, addr)])
        if not tar.ok:
            return tar
        return self.transfer_block_read(AP_R_DRW, count)
