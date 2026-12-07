<!-- Wiring a probe: default and remapped pins with their build-time checks, the SWD line
electrics, the status LED, the current monitor, and an example board. -->

# Hardware

Wiring a probe: the default pins and how to change them, the electrical choices on the SWD
lines, the status LED, the optional current monitor, and an example board. Several target
boards on one probe are covered in [multiport.md](multiport.md).

## Pins

The default single-port wiring:

| Signal | GPIO |
|--------|------|
| SWCLK (SPI SCK) | 6 |
| SWDIO (SPI MOSI, open-drain) | 5 → 100 Ω → target SWDIO |
| SWDIO sense (SPI MISO) | 3 → target SWDIO |
| nRESET (open-drain, optional) | 7 |
| Status LED (WS2812, `neopixel` feature) | 48 |
| Current-monitor I²C SCL / SDA (INA features) | 9 / 8 |
| USB D− / D+ (fixed in the chip) | 19 / 20 |

Since SWD has a single bidirectional data line, both SPI data pins go to the target's
SWDIO: MOSI through a 100 Ω resistor, which limits the current if a pin is ever
misconfigured, and MISO straight on the line.

### Changing pins

Every pin lives in `lib/src/config.rs`, and editing it is all a remap needs, in every
build:

- The SWD pins are the `PORTS` table: one `Port` row (`swclk`, `swdio`, `swdio_sense`,
  `nreset`, `enable`) on a single-port build. Set `nreset` to `None` for a board without a
  reset line; `enable` is an optional board-enable pin, driven high while the port is in
  use.
- The other pins are the `PIN_*` constants: `PIN_NEOPIXEL`, `PIN_PORT_LEDS`,
  `PIN_PORT_BUTTON`, `PIN_I2C_SCL`, `PIN_I2C_SDA`. The USB pins (`PIN_USB_DM`,
  `PIN_USB_DP`) are fixed in the chip; they're listed only so the checks keep everything
  else off them.

Every build starts SPI2 on no pads and connects port 0's row through the GPIO matrix at
boot (SWDIO open-drain from the start). The LED, strip, button and I²C pins are taken by
number too.

### Pin checks

`lib/src/pins.rs` checks every pin at build time, in every build, and refuses:

- a pin the ESP32-S3 doesn't have, or one on USB or the flash;
- the same pin in two uses (the LED and a port's SWCLK, say);
- a single-port table with more than one row;
- a multiport table that breaks the rules for its interface count, or an interface count
  past what the table and USB allow (see [multiport.md](multiport.md#the-port-table)).

The checks stand in for typed pin ownership, since the firmware takes pads by number. A
build that enables a current-monitor chip with the default multiport table fails here: the
table uses GPIO 8 and 9, the I²C pins.

## SWDIO and the pull-up

The SWDIO pad is open-drain: a `1` is high-Z, and the line's rising edge is left to the
target's own pull-up. That is about 13 kΩ on an nRF52840 (fine at 2 MHz) but 50–80 kΩ on
some parts such as the RP2040, where the RC rise time against cable capacitance can exceed
a bit period. A 10 kΩ external pull-up on SWDIO is recommended; without one, a target with
a weak pull-up may need a slower clock from its host (`probe-rs --speed 500`, say). The
same rise time is what limits how fast any target can be clocked
([swd-driver.md](swd-driver.md#clock-speed)).

Details of the driver are in [swd-driver.md](swd-driver.md).

## nRESET

nRESET is open-drain: the probe pulls it low to assert and releases it to deassert, relying
on the target to pull its own reset line up (near-universal, but worth knowing). Push-pull
would back-power an unpowered target through that pin, so it could never get a clean
power-on reset, and would short the ESP32 output to ground whenever a board's reset button
ties the reset net to GND (the Raspberry Pi Pico's RUN button does exactly this).

A port with `nreset: None` has no reset line: `DAP_ResetTarget` answers Execute = 0 and
probe-rs resets the target over SWD.

## Status LED

A WS2812 shows probe status: red when no target answers, green when one does, blinking
white while transfers are in flight, purple in update mode. It's on by default
(`neopixel` feature) on GPIO 48 (`PIN_NEOPIXEL`), as on the ESP32-S3-DevKitC-1 v1.0 and
many ESP32-S3 "supermini" boards. **This isn't universal**: the DevKitC-1 v1.1 and some
other boards use 38. Set `PIN_NEOPIXEL` to your board's LED pin, or build without the LED
(`--no-default-features --features poll`) to leave the pin alone.

Red and green come from the background poll, which reads each polled port's DPIDR every
100 ms between host sessions. Polling can be turned off per port (`swdprobe poll off`). A
port with polling off is left alone, and its LED is off, except while a host session is open
on it (from `DAP_Connect` to the session's end), when it is green, blinking white on
transfers. A debugger killed mid-session sends no `DAP_Disconnect`, so the LED stays green
until the next session on that port ends.

Polling isn't saved. Every boot starts with every port polled in a build with the `poll`
feature (the default), and none polled without it, so a build without `poll` is dark until a
session opens or a host turns polling on.

Multiport builds also drive a per-port LED strip; see [multiport.md](multiport.md).

## Current monitor

An optional INA219, INA226 or INA228 current-sense chip on the target's supply, with an
optional SSD1306 128×32 OLED display, both on one I²C bus. It's off by default: build with
the feature for your chip, such as `--features ina228`.

- **I²C pins:** GPIO 9 (SCL) and 8 (SDA) by default, `PIN_I2C_SCL` and `PIN_I2C_SDA` in
  `lib/src/config.rs`.
- **Shunt:** `SHUNT_OHMS` in `current-monitor/src/lib.rs`, 0.1 Ω by default (the example
  board's). Set it to your shunt's value; it's a build-time constant.
- **Readings:** the chip is read every 300 ms while it answers. A chip or display that's
  missing, or stops answering, is probed for again (every 1 s, backing off to 2 s) rather
  than stopping the probe, and every I²C transaction has a 20 ms timeout, so a bus held low
  can't hang the probe.
- **Host access:** the latest reading (bus voltage, current, power) is available over USB
  through `DAP_Vendor4`; `swdprobe current --samples 20` averages twenty of them.

Only the INA228 has been run on hardware; the INA219 and INA226 drivers build but are
untested.

## Example board

The schematic, layout and BOM below show one way to wire a probe: an ESP32-S3 supermini
with the SWD lines, the SWDIO pull-up, an INA228 current monitor and an SSD1306 display.
They are an example of the wiring, not a design to build from. Its firmware build is
`--features ina228`.

![schematic](../images/schematic.png)

![pcb](../images/pcb.png)

All the basic passives are 0603.

| Designator | Value |
|------------|-------|
| R1, R2, R7 | 10 kΩ |
| R4, R5 | 10 Ω |
| R6 | 100 Ω |
| C1, C2 | 100 nF |
| R3 | 100 mΩ current-sense resistor (KRL3216T4A-M-R100-F-T1) |
| CN1 | 4-pin JST 1.25 mm connector |
| J3 | 128×32 SSD1306 OLED display |
| U1 | INA228AQDGSRQ1 |
