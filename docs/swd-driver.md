<!-- How the SWD driver clocks SWD through SPI2: the SPI mode, the two-burst transfer
framing and its measured bit counts, the clock speed and how fast it goes, and SWD
multidrop. -->

# SWD driver

How `lib/src/dap/swd.rs` clocks SWD through the ESP32-S3's SPI2 peripheral, the burst
framing it depends on, how fast it can go, and notes on SWD multidrop. Read this before
changing anything in the driver: several of its choices look arbitrary and aren't.

## Wiring and pads

- SWD framing is shifted through SPI2: SCK on the port's `swclk`, MOSI on `swdio`
  (through a 100 Ω series resistor to the target's SWDIO) and MISO on `swdio_sense`, which
  reads SWDIO directly. MOSI and MISO both connect to the target's single SWDIO pin, or
  one pad does both.
- The MOSI pad is **open-drain** (PAD_DRIVER in `GPIO_PINn_REG`), so a `1` is high-Z and
  the target can pull SWDIO low. It is never switched to push-pull, `DAP_SWJ_Sequence` and
  the JTAG-to-SWD switch included. A `1` therefore depends entirely on the target's pull-up,
  and that RC against cable capacitance can exceed a bit period: a 13 kΩ pull-up (nRF52840)
  makes it at 2 MHz; a 50–80 kΩ one (RP2040) needs microseconds and may not. Such a target
  needs a slower clock from its host or an external pull-up on SWDIO.

## Transfers

- SPI runs in **mode 0**. SWD sets up data on the falling edge and samples on the rising
  edge, which is exactly CPHA=0. Mode 1 (CPHA=1) launches MOSI *on* the leading edge, so
  the first and last bit of every burst are lost.
- Each transfer is **two** SPI bursts, because the data phase depends on the ACK: first
  `request + turnaround + ACK`, then, only if the ACK is OK, `Data(32) + Parity(1)` (plus
  the turnaround, which precedes the data on a write and follows it on a read).
- Clocking the data phase after a WAIT or FAULT is a protocol error (ARM IHI0031 B4.2):
  the target ends the transaction at the ACK and starts hunting for the next start bit, so
  the 33 released (high) cycles of a read data phase read as a start bit plus a malformed
  request, and the target stops answering until the next line reset. WAIT is the normal
  answer from a busy AP (flash programming) and FAULT follows any sticky error, so this
  matters during exactly the operations that matter most.
- Trailing idle cycles are driven **low** for the same reason: a released (high) line with
  the clock running is indistinguishable from a start bit.
- `xfer_bits()` drives SPI2 directly (MS_DLEN and the W0..W15 CPU buffer) to clock an
  exact, non-byte-aligned bit count. It backs both transfer phases and the line-reset,
  JTAG-to-SWD and `DAP_SWJ_Sequence` paths.
- `drive_sequence()` services `DAP_SWJ_Sequence`; `capture_sequence()` services
  `DAP_SWD_Sequence`.
- `DAP_SWD_Configure` sets the turnaround period (1–4 cycles) and the data-phase bit,
  which forces a dummy data phase even on WAIT or FAULT. Defaults: 1-cycle turnaround,
  data phase off.
- `SwdDriver` is wrapped by `Adiv5` (`dap/adiv5.rs`), which adds typed DP register access.
  There is no AP or memory layer: the host issues those as raw `DAP_Transfer` packets.

## Burst framing: the ±1 turnarounds

Both burst lengths below are measured on a live DP, not derived. **The MISO capture lags
one cycle**: a burst's last sample is taken from the line *after* its final edge, so every
captured bit sits one index below the cycle that produced it. The target itself uses
nominal SWD framing; this is a property of the probe, so it applies to every target.

| Phase | Length | Why |
|-------|--------|-----|
| A (request/ACK) | `8 + (turnaround-1) + 3` | Stop one edge **short**, so phase B's captures line up: the ACK reads at index 8 and read data at index 0. One cycle longer eats the read's first data bit |
| B (write data) | `(turnaround+1) + 32 + 1` | Put data one edge **late**. Transmit has no capture lag, so the target wants data at the nominal offset, and phase A didn't clock the edge that would get there |

Both were pinned by sweeping: the ACK position for phase A, and the pre-data gap for phase
B (write a distinct pattern per candidate gap, read it back). At `turnaround = 1`, gap 2
reads back exactly; gap 1 reads back `data >> 1`.

A short write gap is **self-sustaining**, so its symptom doesn't point at its cause. The
target latches `data >> n`. For the `0x50000000` CTRL/STAT power-up write, the shifted
value misses both `*PWRUPREQ` bits, so the DP stays unpowered and every AP register reads
`0x00000000` (including `IDR`). The parity mismatch then sets WDATAERR, and the `0x1E`
ABORT that would clear it arrives as `0x07`, with `WDERRCLR` (bit 3) shifted out, so the
flag can never be cleared and the DP FAULTs every later write.

`abandon()` and the bad-ACK backoff in `read()`/`write()` still use the plain `turnaround`
for their released runs. They haven't been re-derived against the measured framing, but
they are recovery paths that end in driven-low idle cycles, so an extra released cycle is
harmless.

## Clock speed

- **Setting it:** `DAP_SWJ_Clock` sets the clock per host session (`probe-rs --speed`, in
  kHz). The session stores it, and `Probe::bind` applies it with the session's other
  settings before every command and poll; `SwdDriver::set_clock` reprograms SPI2 only
  when the speed changes. It goes back to `SWD_DEFAULT_FREQ_HZ` (2 MHz) when the session
  ends. probe-rs sends 1 MHz unless given `--speed`.
- **Which speed:** SPI2 runs at 80 MHz divided by `pre × n` (`pre` 1–16, `n` 2–64), from
  78.125 kHz up. `swd::clock_for` picks the fastest of those at or below the request,
  capped at `SWD_MAX_FREQ_HZ`, and hands esp-hal that exact speed: esp-hal's own divider
  search picks the nearest, which can be faster than asked. A request below 78.125 kHz
  gets 78.125 kHz. Near the top the steps are coarse: 11.43, 10, 8.89, 8, 7.27, 6.67 MHz.
- **The ceiling:** `SWD_MAX_FREQ_HZ` (11.43 MHz, 80 MHz / 7) is the fastest speed the
  hardware tests' clock sweep (`hwtests/test_clock_sweep.py`) saw a board pass at.
- **What limits it:** on every board measured, the SWDIO rise time (above), so it differs
  by board and wiring. Each failing speed failed with no ACK at all (the line read high
  where the target should have answered), never with a shifted ACK or wrong data, which
  a capture lag that changes with speed would give; and boards on the same probe stopped
  at different speeds. The ±1 offsets below held on every board up to its own limit. The
  probe's own limit wasn't reached; a target with a strong pull-up on SWDIO might go past
  11.43 MHz, unmeasured. To sweep past the ceiling, raise it in a local build.
- **What it buys:** a block read's word costs about 20 µs of firmware and USB time besides
  its wire time (about 24 µs at 2 MHz, 4 µs at 11.43 MHz), so throughput grows much more
  slowly than the clock: reads roughly double from 2 MHz to 11.43 MHz. A small image's
  `probe-rs download` is mostly fixed costs (attach, erase), so it gains less: 0.50 s at
  2 MHz, 0.28–0.43 s at each board's fastest.

Measured on 2026-12-03, on the firmware after 0.3.0, on two probes: a
single-port build on one nRF52840 board, and a `multiprobe` build with four boards on
jumper wires. No external pull-ups. Reads are 64 KiB of flash through
`DAP_TransferBlock`; downloads are probe-rs 0.32 flashing a 4 KiB image.

| Board | Fastest passed | Fails at | Reads, KiB/s: 1 MHz / 2 MHz / fastest | Download, s: 1 MHz / 2 MHz / fastest |
|-------|----------------|----------|----------------------------------------|---------------------------------------|
| nRF52840 (single-port) | 2 MHz | 4 MHz | 51 / 82 / 82 | 0.57 / 0.49 / 0.49 |
| nRF52833 (`multiprobe` port 0) | 11.43 MHz | 13.33 MHz | 52 / 82 / 165 | 0.58 / 0.50 / 0.41 |
| nRF54L15 (`multiprobe` port 1) | 11.43 MHz | 13.33 MHz | 52 / 82 / 163 | 0.45 / 0.38 / 0.28 |
| nRF52840 (`multiprobe` port 2) | 8 MHz | 10 MHz | 51 / 80 / 151 | 0.57 / 0.50 / 0.42 |
| nRF52840 (`multiprobe` port 3) | 5 MHz | 8 MHz | 51 / 81 / 127 | 0.57 / 0.51 / 0.43 |

At 100 kHz every board reads 6.8 KiB/s. `--speed 2000` passed on every board measured;
faster takes short wiring or a strong pull-up, so try it and drop back if probe-rs reports
protocol errors or that the target didn't respond.

## SWD multidrop

The probe needs no multidrop support of its own: probe-rs drives the whole selection
through `DAP_SWJ_Sequence` (dormant wake, line reset, then TARGETSEL as a raw 48-bit
sequence, which isn't ACKed and so deliberately avoids `DAP_Transfer`). On an RP2040,
`probe-rs info --target-sel 0x01002927` enumerates the debug tree (DPv2, MemoryAP, ROM
table at `0xe00ff000`), and TARGETSEL tells the cores apart: core 0 (`0x01002927`) reports
instance 0, core 1 (`0x11002927`) instance 1.

On a DPv2 part, **a bare line reset leaves the DP deselected** until a TARGETSEL, so a
silent DP after a line reset is expected, not a fault. Use the full JTAG-to-SWD switch, or
a dormant wake and TARGETSEL, to resync.

The background poll task doesn't implement multidrop selection (see
[known-issues.md](known-issues.md)).
