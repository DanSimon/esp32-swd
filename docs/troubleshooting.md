<!-- Common set-up problems by symptom, each with its likely cause and fix. -->

# Troubleshooting

Common problems, by symptom, with the likely cause and what to do. Each links to the
section that explains it.

## The probe isn't listed, or `ProbeAccessDenied`

On Linux, your user needs access to the USB device. Install the udev rule and replug the
probe:

```bash
sudo cp tools/70-esp32-swd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

`swdprobe` and probe-rs also need [libusb](https://libusb.info/). `lsusb` should show
`1209:0001` (or `303a:1001` in update mode); if it shows neither, check the cable carries
data and the board is on its native USB port (GPIO 19/20), not a USB-UART bridge.

## No serial port to flash through

A probe running this firmware has USB on the OTG controller, so there is no serial port.
Run `uv run swdprobe bootloader` and flash the port it names, or use the BOOT button. See
[building.md](building.md#updating-a-running-probe).

## The probe shows up as `303a:1001`

It's in update mode: something asked it to reboot there, or the firmware panicked or hung
(the LEDs blink purple). `espflash reset --chip esp32s3` restarts it as a probe; if it lands
in update mode again, the build panics or hangs at start-up: flash a known-good one. See
[building.md](building.md#panics-and-hangs).

## probe-rs reports protocol errors, or a target never attaches

Most often the SWDIO line rises too slowly: the pad is open-drain and relies on the
target's pull-up, which can be too weak for the clock asked for, over a cable or on some
parts (the RP2040, for one). Lower the clock (`probe-rs --speed 500`,
say; probe-rs's default is 1 MHz), or add a 10 kΩ pull-up on SWDIO. See
[hardware.md](hardware.md#swdio-and-the-pull-up).

Also check the wiring: SWDIO through 100 Ω from the `swdio` pad, the `swdio_sense` pad
straight on SWDIO, and a common ground.

## `probe-rs info` says the chip "could not automatically be determined"

probe-rs can't identify every chip from its debug registers (the nRF54L15, for one), even
when the probe reaches it. Name the chip instead: `probe-rs read --chip nRF54L15 b32 0x0 4`,
say. `uv run swdprobe info` shows whether the probe sees a target and its DPIDR.

## The status LED never lights, or the wrong one does

The LED pin is `PIN_NEOPIXEL` in `lib/src/config.rs`, GPIO 48 by default. Some boards use
38 (the ESP32-S3-DevKitC-1 v1.1, for one). Set it to your board's pin, or build without
the LED. See [hardware.md](hardware.md#status-led).

## The status LED is off, but the probe answers

Polling is probably off: `uv run swdprobe info` shows a `polling` line. A port with polling
off shows no light except during a host session, and a probe with polling off on every port
shows none at all, the onboard LED included. `uv run swdprobe poll on` turns it back on. A
build without the `poll` feature starts that way at every boot. See
[hardware.md](hardware.md#status-led).

## The LED stays red while the host is attached

The target is probably a multidrop part other than the RP2040: the background poll only
selects the multidrop parts it knows. The host session is unaffected. See
[known-issues.md](known-issues.md#swd).

## `probe-rs info` fails on a freshly powered RP2040

Probably polling is off on that port: turn it on (`uv run swdprobe poll on`), or run the
command again, which works once anything has woken the DP. See
[known-issues.md](known-issues.md#targets).

## A target goes silent for a while after probe-rs detaches

Its application probably sleeps deeply once debug is released. Attach again, or attach
under reset if nRESET is wired. See [known-issues.md](known-issues.md#targets).

## probe-rs asks which probe to use, or fails without a terminal

On a `multiport` build with several interfaces, each interface is its own probe, and a
selector without the interface (`1209:0001:<serial>`) matches them all. Name the
interface: `--probe 1209:0001-<n>:<serial>`. `uv run swdprobe info` lists the selectors
and the port each interface is on. See [multiport.md](multiport.md#selectors).

## probe-rs reaches the wrong board

Where a build has fewer interfaces than ports, a selector names an interface, which
reaches whichever port it's on when probe-rs runs; someone may have moved it since you
looked. Check `uv run swdprobe info`, or let `swdprobe`'s `use_port` route and hold it. See
[multiport.md](multiport.md#selectors).

## A current-monitor build with `multiport` refuses to build

The default multiport port table uses GPIO 8 and 9, which are also the current monitor's
I²C pins, and the build-time pin check refuses a pin used twice. Move port 2's pins or the
I²C pins (`PIN_I2C_SCL`, `PIN_I2C_SDA`) in `lib/src/config.rs`. See
[multiport.md](multiport.md#the-port-table).

## Windows doesn't see the probe

Windows isn't supported: CMSIS-DAP v2 needs a WinUSB descriptor that the firmware doesn't
have. Use Linux (tested) or macOS (untested). See [known-issues.md](known-issues.md).
