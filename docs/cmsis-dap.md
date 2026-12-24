<!-- The probe's USB identity and CMSIS-DAP v2 framing, which commands it implements and how
it handles their edge cases, and what it leaves out. -->

# CMSIS-DAP implementation

What the probe looks like on USB and how it answers CMSIS-DAP v2 requests: the commands it
implements, the edge cases it pins down, and what it leaves out. The probe's own vendor
commands are specified in [vendor-commands.md](vendor-commands.md).

## USB identity

- VID `0x1209`, PID `0x0001`: [pid.codes](https://pid.codes/1209/0001/)' shared test PID,
  for private testing only. It isn't unique, so `swdprobe` and `hwtests/dap.py` also match
  the manufacturer string `esp32-swd`. A device that's given away or sold needs its own
  VID/PID, set in `swd-probe/src/usb.rs` (`VID`, `PID`), `tools/swdprobe/device.py` (`USB_VID`,
  `USB_PID`), `tools/70-esp32-swd.rules` and `hwtests/dap.py`.
- Interface string `"CMSIS-DAP v2"` (bulk transport, class FF/00/00). A multiport build
  with several interfaces names each: `"CMSIS-DAP v2 port <n>"` with one interface per
  port, else `"CMSIS-DAP v2 interface <n>"` ([multiport.md](multiport.md#interface-names)).
- Bulk endpoints EP1 OUT / EP81 IN, 64-byte max packet; with several interfaces, interface
  *n* uses EP *n*+1.
- Serial: the chip's base MAC as 12 uppercase hex digits, such as `F412FAE043A8` (also
  `DAP_Info` 0x03).
- In update mode the probe is the ROM's USB-Serial-JTAG device, `303a:1001`, whose serial
  is the same MAC with colons (`F4:12:FA:E0:43:A8`). `swdprobe` uses this to find the same
  probe in both modes.

probe-rs identifies the probe as CMSIS-DAP v2 and uses the bulk endpoints. With several
interfaces it sees one probe per interface, selected as `1209:0001-<n>:<serial>`; a bare
`1209:0001:<serial>` matches them all, and probe-rs then prompts, or fails without a
terminal.

## Implemented commands

`DAP_Info` (including `0x09`, the firmware version), `DAP_HostStatus`, `DAP_Connect`,
`DAP_Disconnect`, `DAP_TransferConfigure`, `DAP_Transfer`, `DAP_TransferBlock`,
`DAP_WriteAbort`, `DAP_Delay`, `DAP_ResetTarget`, `DAP_SWJ_Pins`, `DAP_SWJ_Clock`,
`DAP_SWJ_Sequence`, `DAP_SWD_Configure`, `DAP_SWD_Sequence`, and the vendor commands
`DAP_Vendor0` to `DAP_Vendor5`.

Not implemented: JTAG commands, `DAP_SWO_*`, the value-match, match-mask and timestamp bits
of `DAP_Transfer` (refused, below), and driving SWCLK or SWDIO from `DAP_SWJ_Pins`.

## Behavior

- **Requests:** one shorter than its own length runs nothing and gets its command's
  smallest valid answer (`DAP_ERROR`, or nothing done); bytes past its length are ignored.
  Unknown commands answer `DAP_ERROR`.
- **`DAP_Transfer`:** a request with value match, match mask or timestamp set ends the
  command with a protocol error (bit 3), counting the transfers before it. A request whose
  last transfer was a write, and every `DAP_TransferBlock` write, ends with an RDBUFF read
  whose ACK is the status, as Arm's reference firmware does, so a write's WAIT or FAULT is
  reported on its own request.
- **`DAP_TransferConfigure`:** the WAIT retry count is applied; the idle cycle count is
  stored but not applied between transfers.
- **WAIT retries** stop 3 s after a `DAP_Transfer` or `DAP_TransferBlock` request starts,
  as well as when the retry count runs out, and the transfer then ends with WAIT. A request
  runs without the firmware's other tasks getting a turn, and the probe's watchdog resets
  it after 5 s of that. From 1 MHz up a single transfer's 65535 retries run out first;
  below 1 MHz a large retry count can be cut short.
- **`DAP_WriteAbort`** answers `DAP_ERROR` if the ABORT write isn't ACKed OK.
- **`DAP_SWJ_Clock`** sets the SWD clock for the interface's session: the fastest speed
  SPI2 can make at or below the request, from 78.125 kHz up to 80 MHz. SPI2 divides
  80 MHz by a whole number, so the speeds near the top are coarse (80, 40, 26.67, 20,
  16 MHz, ...), and finer further down. A request above 80 MHz gets 80 MHz, a request
  below 78.125 kHz gets 78.125 kHz (faster than asked), and a request of 0 answers
  `DAP_ERROR`. Until a host sends one, and once its session ends, the clock is
  `SWD_DEFAULT_FREQ_HZ` (2 MHz); the background poll uses the session's clock. See
  [swd-driver.md](swd-driver.md#clock-speed).
- **`DAP_ResetTarget`:** on a port with no nRESET (no `port.N.nreset` in the board spec) it does
  nothing and answers Execute = 0 (probe-rs resets over SWD anyway); elsewhere Execute = 1.
- **`DAP_SWJ_Pins`** drives nRESET only (SWCLK and SWDIO stay with SPI2), and ignores the
  nRESET bit on a port without one. It waits until nRESET reads as driven or the wait (at
  most 3 s) runs out, and answers real levels: nRESET from its pad (1 on a port without
  one), SWDIO from the sense pad, SWCLK 0.
- **`DAP_Connect`** doesn't perform a line reset (probe-rs sends its own through
  `DAP_SWJ_Sequence`). It releases nRESET, as the reference firmware does; hosts assert it
  after connecting, so connect-under-reset works.
- **Sessions:** `DAP_Disconnect`, disabled endpoints (bus reset, SET_CONFIGURATION 0) and
  moving the interface to another port end the interface's session: nRESET released, and
  `DAP_TransferConfigure`, `DAP_SWD_Configure` and `DAP_SWJ_Clock` back to their defaults
  (100 WAIT retries, 1-cycle turnaround, no forced data phase, 2 MHz). Each interface's
  session state is its own.

## USB framing

- **Packets:** 512 bytes (`DAP_Info` 0xFF reports one packet).
- **Requests:** a request ends on a short packet, or on a full one once it holds a whole
  command; hosts send no ZLP.
- **Responses:** a response that fills whole packets ends with a ZLP, unless it fills the
  512-byte packet: a response of exactly 512 bytes ends with no ZLP, so a host reads 512
  bytes, not more.
- **SET_CONFIGURATION:** the probe resets every bulk endpoint's data toggle (`SD0PID`) on
  each SET_CONFIGURATION, because `embassy-usb-synopsys-otg` re-enables the endpoints
  without doing so, and the host's and probe's toggles would then disagree until a bus
  reset. Linux sends the request whenever a host calls `set_configuration()` on a
  configured device. `hwtests/test_reads.py::test_reconfigure` covers it.
