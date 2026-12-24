<!-- How the SWD driver clocks SWD through SPI2: the SPI mode, the two-burst transfer
framing and its measured bit counts, the clock speed, and SWD multidrop. -->

# SWD driver

How `swd-client/src/swd.rs` clocks SWD through the ESP32-S3's SPI2 peripheral, the burst
framing it depends on, the clock speed, and notes on SWD multidrop. Read this before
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
- Every SPI2 signal is routed through the GPIO matrix, forced even on SPI2's own IO MUX
  pads (GPIO 11–13, 35–37), which would otherwise bypass it silently. The burst framing
  below was measured on the matrix path, so a pad on the direct IO MUX path would need
  it measured again.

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
- `SwdDriver` is wrapped by `Adiv5` (`swd-client/src/adiv5.rs`), which adds typed DP register access.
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
- **Which speed:** SPI2 runs at 80 MHz, or 80 MHz divided by `pre × n` (`pre` 1–16, `n`
  2–64), from 78.125 kHz up. `swd::clock_for` picks the fastest of those at or below the
  request and hands esp-hal that exact speed: esp-hal's own divider search picks the
  nearest, which can be faster than asked. A request above 80 MHz gets 80 MHz, and one
  below 78.125 kHz gets 78.125 kHz. Near the top the steps are coarse: 80, 40, 26.67, 20,
  16, 13.33, 11.43, 10 MHz.
- **How fast a target goes:** the probe doesn't cap the clock below SPI2's own range, but
  a target is limited well before that by its wiring and the SWDIO rise time (above).
  Try a speed, and drop back if probe-rs reports protocol errors or that the target
  didn't respond. The hardware tests' clock sweep (`hwtests/test_clock_sweep.py`) finds
  the fastest speed each board on a rig passes at.

## SWD multidrop

The probe needs no multidrop support of its own: probe-rs drives the whole selection
through `DAP_SWJ_Sequence` (dormant wake, line reset, then TARGETSEL as a raw 48-bit
sequence, which isn't ACKed and so deliberately avoids `DAP_Transfer`). On an RP2040,
`probe-rs info --target-sel 0x01002927` enumerates the debug tree (DPv2, MemoryAP, ROM
table at `0xe00ff000`), and TARGETSEL tells the cores apart: core 0 (`0x01002927`) reports
instance 0, core 1 (`0x11002927`) instance 1.

A multidrop DP **powers up dormant**: it ignores line resets and the JTAG-to-SWD switch
until it sees the selection alert, so a cold RP2040 is silent to a line reset and DPIDR
read. Once woken and selected, a DP stays selected through line resets until it's powered
off or sent dormant (`0xE3BC` after a line reset): on an RP2040, a line reset and DPIDR
read answers from whichever DP the last TARGETSEL picked, the Rescue DP (`0x10212927`)
included. A TARGETSEL that matches no DP silences them only until the next line reset.

The poll task wakes and selects a DP itself (`SwdDriver::select_multidrop`, the same bits
probe-rs sends) when a line reset and DPIDR read gets no answer, trying each TARGETSEL in
`MULTIDROP_TARGETS` (`swd-probe/src/poll.rs`): core 0 of the RP2040. The DP it leaves selected
doesn't matter to a host, which makes its own selection.
