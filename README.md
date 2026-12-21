# esp32-swd

An **ESP32-S3 firmware that turns the board into a CMSIS-DAP v2 USB debug probe**, so
[probe-rs](https://probe.rs) can debug and flash ARM Cortex-M targets over SWD with no
host-side changes.

The SWD protocol is shifted through the ESP32-S3's SPI peripheral rather than bit-banged,
and the probe carries no target-specific knowledge: probe-rs drives all AP and memory
access, including flash programming, through standard CMSIS-DAP transfers. One probe can
also serve several target boards, with up to four debuggers at once, each on the board it
picks ([docs/multiport.md](docs/multiport.md)).

```
Host (probe-rs)
      │  USB bulk (CMSIS-DAP v2)
ESP32-S3 USB-OTG ── CMSIS-DAP command handling ── SWD over SPI2
      │
Target (SWD)
```

Limits, up front:

- **SWD only:** no JTAG, no SWO.
- **SWD clock:** the host sets it (`probe-rs --speed`, in kHz), from 78.125 kHz up to
  80 MHz; probe-rs defaults to 1 MHz. How fast a target goes depends on its SWDIO
  pull-up and wiring ([docs/swd-driver.md](docs/swd-driver.md#clock-speed)).
- **Hosts:** developed and tested on Linux. macOS should work but is untested. Windows
  isn't supported: CMSIS-DAP v2 needs a WinUSB descriptor the firmware doesn't have.
- **Debuggers:** probe-rs is what everything is tested with. OpenOCD and pyOCD speak the
  same protocol but are untested.

This is a hobby project: expect rough edges.

## What's verified

| Target | single-port | `multiport-lines` | `matrix` | `multiprobe` |
|--------|-------------|-------------------|----------|--------------|
| nRF54L15 | earlier | tested | tested | tested |
| nRF52833 | tested | tested | tested | tested |
| nRF52840 | by hand | tested | tested | tested |
| nRF52810, nRF52832 | by hand | | | |
| RP2040 (SWD multidrop) | by hand | earlier | earlier | earlier |
| STM32G030 | earlier | tested | tested | tested |

The multiport columns are the hardware suite's rigs, builds of the `multiport` board with
one interface, two interfaces over four ports, and one interface per port.

- **tested:** the [hardware-test suite](hwtests/README.md) passes on it, on firmware
  0.4.0. That covers attach, DP and memory reads, reset and **flash programming**: each
  run erases every board (the RP2040 only where the image goes), downloads a 4 KiB image
  with verify, and reads it back word for word.
- **earlier:** the suite passed on it on firmware 0.3.0, or for the RP2040 on a build
  between 0.3.0 and 0.4.0, and hasn't run on it since.
- **by hand:** checked manually with probe-rs on an earlier firmware (attach, flash, and for
  the RP2040 multidrop enumeration of both cores); not covered by the suite.
- The current monitor is tested with an INA228 only. nRESET handling is tested on a pad
  with a pull-up, not on a board's reset line. The single-port runs used a port without
  nRESET wired and a build with no nRESET pin, so probe-rs reset the boards over SWD and
  the nRESET tests skipped.

The host drives everything target-specific, so other Cortex-M parts with SWD should work.
The probe's own chip-specific code is limited to what it does without a host, such as finding
an RP2040 between sessions. [docs/known-issues.md](docs/known-issues.md) lists what doesn't
work.

## Wiring

Any ESP32-S3 board whose USB connector goes to the chip's native USB pins (GPIO 19/20)
will do, such as the inexpensive "supermini" boards. Only three pins are needed; nRESET is
optional:

| Signal | ESP32-S3 GPIO |
|--------|---------------|
| SWDIO (SPI MOSI) | 5 → 100 Ω → target SWDIO |
| SWDIO sense (SPI MISO) | 3 → target SWDIO |
| SWCLK (SPI SCK) | 6 |
| nRESET (open-drain) | 7 |

Connect the target's ground too. Both SPI data pins go to the target's single SWDIO pin;
the 100 Ω resistor protects against a misconfigured pin. The SWDIO pad is open-drain, so
the line's rising edge comes from the target's pull-up: add a 10 kΩ pull-up on SWDIO for
parts with a weak one, such as the RP2040.

**Check your status LED pin.** The default build drives a WS2812 status LED on GPIO 48 (red:
no target, green: target, white blink: transfers). Many boards have it there, but not all:
some use 38. Write a board spec with your LED pin, or build `generic-bare`, which has no
LED.

The pins and parts come from a board spec in [boards/](boards/README.md), checked at build
time. See [docs/hardware.md](docs/hardware.md) for remapping, the current monitor and an
example board.

## Build and flash

Releases are tagged source, listed in [CHANGELOG.md](CHANGELOG.md); there are no prebuilt
images, so you build the firmware yourself.

**Toolchain** (once): the ESP32-S3 needs Espressif's Rust fork, installed by `espup`
(about 1.7 GB). You need [rustup](https://rustup.rs) first.

```bash
cargo install espup --locked
espup install --targets esp32s3 --toolchain-version 1.97.0.0 --name esp-1.97.0.0
cargo install espflash --locked      # on Linux, needs libudev-dev and pkg-config
```

**Source `~/export-esp.sh` in each new shell** before building:

```bash
. ~/export-esp.sh
cargo build --release
```

**First flash:** hold the board's **BOOT** button while plugging it in (or hold BOOT and
tap RESET), so it starts in the ROM's download mode, then:

```bash
espflash flash --chip esp32s3 target/xtensa-esp32s3-none-elf/release/esp32-swd-bin
```

espflash resets the board when it finishes, and it re-enumerates as the probe
(`1209:0001`): its serial port goes away. If it stays in download mode, press RESET or
replug it.

**Updating a running probe** needs no button: the probe reboots into download mode on
request ([uv](https://github.com/astral-sh/uv) runs the repo's `swdprobe` tool, which
needs [libusb](https://libusb.info/): see [tools/README.md](tools/README.md#setup)).

```console
$ uv run swdprobe bootloader
Probe is in bootloader mode on /dev/ttyACM0.
$ espflash flash --chip esp32s3 --port /dev/ttyACM0 target/xtensa-esp32s3-none-elf/release/esp32-swd-bin
```

The probe comes back by itself once flashing finishes. `espflash reset --chip esp32s3
--port /dev/ttyACM0` leaves update mode without flashing.

`BOARDSPEC_BOARD` picks the board spec to build for: its LED, current monitor and number of
target boards, such as `BOARDSPEC_BOARD=example-board cargo build --release`. The `poll`
feature, on by default, starts the background target poll at boot. See
[docs/building.md](docs/building.md).

## Use

On Linux, install the udev rule so you can open the probe without root, then replug it:

```bash
sudo cp tools/70-esp32-swd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

Then use it like any CMSIS-DAP probe:

```bash
probe-rs list
probe-rs info --protocol swd
probe-rs download --chip nRF52840_xxAA firmware.elf
```

`swdprobe` lists probes, shows what each was built with and its target, switches ports and
background polling, and reads the current monitor; see [tools/README.md](tools/README.md).
It needs [libusb](https://libusb.info/).

```bash
uv run swdprobe list
uv run swdprobe info
```

## USB identity

The probe uses VID `0x1209`, PID `0x0001`, the [pid.codes](https://pid.codes/1209/0001/)
shared test PID. It is for private testing and **isn't unique**, so the tools also match
the manufacturer string `esp32-swd`. It must not be used on a device that is given away,
sold or manufactured: get your own VID/PID for that and set it where
[docs/cmsis-dap.md](docs/cmsis-dap.md#usb-identity) lists.

## More documentation

- [docs/building.md](docs/building.md): toolchain, feature flags, first flash, updates.
- [docs/hardware.md](docs/hardware.md): pins, remapping, LED, current monitor, example board.
- [docs/multiport.md](docs/multiport.md): several target boards on one probe.
- [docs/troubleshooting.md](docs/troubleshooting.md): symptoms and fixes.
- [docs/known-issues.md](docs/known-issues.md): open problems and limits.
- [docs/cmsis-dap.md](docs/cmsis-dap.md): USB identity, implemented commands, edge cases.
- [docs/vendor-commands.md](docs/vendor-commands.md): the probe's vendor commands.
- [docs/swd-driver.md](docs/swd-driver.md): how SWD is clocked through SPI.
- [docs/architecture.md](docs/architecture.md): how the firmware is put together.
- [hwtests/README.md](hwtests/README.md): the hardware-test suite.
- [docs/releasing.md](docs/releasing.md): versions and how a release is made.

## CI

GitHub Actions (`.github/workflows/ci.yml`) checks every pull request: `rustfmt`, clippy
and rustdoc on every supported feature combination with warnings as errors, a release
build that links warning-free, `cargo deny check` (`deny.toml`), that the version files
and the changelog agree, ruff, mypy on `swdprobe` and the hardware tests, and the
`swdprobe` unit tests. [CONTRIBUTING.md](CONTRIBUTING.md#checks) lists the commands to run
them locally. CI type-checks the hardware tests but doesn't run them, since they need a
bench.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT license ([LICENSE-MIT](LICENSE-MIT))

at your option.

Unless you explicitly state otherwise, any contribution intentionally submitted for
inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed
as above, without any additional terms or conditions. See
[CONTRIBUTING.md](CONTRIBUTING.md).
