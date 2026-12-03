<!-- Open problems and limits of the firmware, and what is known about each. -->

# Known issues

Open problems and limits of the firmware, with what is known about each. Symptoms and
fixes for common set-up problems are in [troubleshooting.md](troubleshooting.md).

## Not implemented

- **JTAG and SWO:** SWD only.
- **`DAP_Transfer` value match, match mask and timestamp** are refused with a protocol
  error rather than implemented.
- **`DAP_TransferConfigure`'s idle cycle count** is stored but not applied between
  transfers.
- **`DAP_Connect` doesn't perform a line reset.** probe-rs sends its own through
  `DAP_SWJ_Sequence`.
- **Windows:** CMSIS-DAP v2 needs a WinUSB (Microsoft OS) descriptor so Windows binds a
  driver without an INF; the firmware doesn't have one.

## SWD

- **Every host-driven `1` on SWDIO relies on the target's pull-up.** The pad is never
  driven push-pull, `DAP_SWJ_Sequence` and the JTAG-to-SWD switch included. A target with a
  weak pull-up may need a slower clock from its host (`probe-rs --speed`) or an external
  pull-up on SWDIO (see [hardware.md](hardware.md#swdio-and-the-pull-up)).
- **A 1-bit `DAP_SWJ_Sequence` can corrupt the bits around it.** A DPIDR request header
  sent by hand in pieces reads back fine when every piece is 2 bits or more. A 1-bit piece
  of value 0 makes the DP drop the request every time, and a 1-bit piece of value 1 does so
  only sometimes. The cause is unknown, possibly how SPI2 clocks a 1-bit `MS_DLEN`. probe-rs
  doesn't send 1-bit sequences, so it isn't affected.
- **The status LED doesn't detect multidrop targets.** The background poll doesn't
  implement multidrop selection (dormant wake and a TARGETSEL sweep), so on a multidrop
  part such as the RP2040 the status LED stays red even while the host is attached and
  working.
- **Command handlers block the executor while they run**, so a WAIT-retry loop or a
  `DAP_SWJ_Pins` wait stalls every interface's USB traffic for its length, up to 3 s.
- **Below 1 MHz, a transfer's WAIT retries can stop short of `DAP_TransferConfigure`'s
  count:** a request stops retrying 3 s after it starts, which keeps it inside the
  watchdog (see [cmsis-dap.md](cmsis-dap.md#behavior)).

## Targets

- **`probe-rs info` fails on a freshly power-cycled RP2040.** Fully unplugging and
  reattaching the board makes probe-rs report protocol errors consistently until something
  else has talked to the DP once, after which it works for the rest of the session. The
  probe's side looks correct in isolation: from cold, a bare line reset and DPIDR read is
  silent (expected: a cold DPv2 DP is deselected), and a full dormant wake and TARGETSEL
  answers `ack=OK dpidr=0x0BC12477 parity=ok` on both cores. So the difference is in
  probe-rs's own bring-up sequence; the next step is to compare the `DAP_SWJ_Sequence`
  payloads it sends with that working sequence. Driving an already-selected DP dormant
  does **not** reproduce the cold state (it comes back still selected), so only a real
  power cycle shows it. The open-drain rise-time theory is ruled out: transfers embed 1↔0
  transitions inside a single burst at 2 MHz and decode correctly every time. The
  open-drain nRESET (below) is a possible cause, not yet shown to be it.
- **A target whose application sleeps deeply can go silent on SWD after a probe-rs
  session.** probe-rs clears `C_DEBUGEN` and powers the DP down on detach; an nRF54L15
  running one such application then stopped answering DPIDR for anywhere from under a
  second to about 45 s (SWDIO stayed pulled up, so the DP itself wasn't responding), while
  another nRF54L15 running different code answered within 30 ms, and a held host session
  (or a halted core) never missed. A bare DP power-down doesn't reproduce it, nor does a
  minimal `SLEEPDEEP` + `wfi` image, and it is the same in every build, so it's the
  application, not the probe. Attach again, or attach under reset where nRESET is wired.
- **nRESET is open-drain**, on the assumption that the target pulls its own reset line up
  (near-universal). A port with `nreset: None` has no reset line, so this doesn't apply to
  it. Push-pull would back-power an unpowered target through that pin and short the ESP32
  output whenever a reset button ties the net to GND (see
  [hardware.md](hardware.md#nreset)).

## Dependencies

- **`embassy-usb-synopsys-otg` doesn't reset the bulk data toggles on a repeat
  SET_CONFIGURATION.** The probe does it itself in `usb.rs` (`Handler::configured`); see
  [cmsis-dap.md](cmsis-dap.md#usb-framing). When upgrading the driver, check whether it now
  does this; `hwtests/test_reads.py::test_reconfigure` fails without the fix.
