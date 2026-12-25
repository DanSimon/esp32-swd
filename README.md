# esp32-swd

Firmware that turns an inexpensive **ESP32-S3 board into a CMSIS-DAP v2 USB debug probe**
for ARM Cortex-M targets. [probe-rs](https://probe.rs) sees a standard probe: attach,
flash and debug over SWD with no plugins or host-side changes.

![A host running probe-rs and swdprobe talks CMSIS-DAP over USB to the ESP32-S3 probe, which drives SWD to one or more target boards](images/overview.svg)

## Features

- **A standard probe.** probe-rs drives all AP and memory access, flash programming
  included, through ordinary CMSIS-DAP transfers, so the probe needs no target-specific
  code to flash a part probe-rs knows.
- **SWD through SPI.** The protocol is shifted out by the ESP32-S3's SPI peripheral rather
  than bit-banged, at a clock the host sets from 78 kHz to 80 MHz
  ([docs/swd-driver.md](docs/swd-driver.md)).
- **Several targets on one probe.** A multiport board wires several target boards to one
  probe and serves up to four debuggers at once, each on the board it picks; the host, or a
  button, moves a debugger between boards ([docs/multiport.md](docs/multiport.md)).
- **Current monitor.** An optional INA219, INA226 or INA228 on the target's supply, with an
  optional OLED display, reports current, voltage and power to the host.
- **Status LEDs.** Red with no target, green with one, white blinks on transfers; multiport
  boards can add one LED per port.
- **Updates over USB.** One command reboots the probe into the ROM's download mode for
  espflash: no buttons, no unplugging.
- **Scripting.** `swdprobe`, a Python library and CLI, finds probes, routes ports, reads the
  current monitor and gets a probe ready for probe-rs, for test rigs and CI benches.
- **Your board, your pins.** A YAML board spec gives every pin and part, checked at build
  time, so a new board needs no source edit ([boards/](boards/README.md)).

## Quickstart

### 1. Wire it

Any ESP32-S3 board whose USB connector goes to the chip's native USB pins (GPIO 19/20)
will do, such as the "supermini" boards. Three pins and ground reach the target; nRESET is
optional.

| Signal | ESP32-S3 GPIO |
|--------|---------------|
| SWDIO (SPI MOSI) | 5 → 100 Ω → target SWDIO |
| SWDIO sense (SPI MISO) | 3 → target SWDIO |
| SWCLK (SPI SCK) | 6 |
| nRESET (open-drain) | 7 |

Both data pins go to the target's single SWDIO pin. Parts with a weak SWDIO pull-up, such
as the RP2040, want an external 10 kΩ pull-up on it.

The default build drives a WS2812 status LED on GPIO 48. Some boards have theirs on 38: set
your pin in a board spec, or build `generic-bare`, which has no LED.
[docs/hardware.md](docs/hardware.md) covers remapping, the current monitor and an example
board.

### 2. Build and flash

There are no prebuilt images: releases are tagged source, listed in
[CHANGELOG.md](CHANGELOG.md). Install Espressif's Rust toolchain once (about 1.7 GB; needs
[rustup](https://rustup.rs)):

```bash
cargo install espup --locked
espup install --targets esp32s3 --toolchain-version 1.97.0.0 --name esp-1.97.0.0
cargo install espflash --locked      # on Linux, needs libudev-dev and pkg-config
```

Build, then hold the board's **BOOT** button while plugging it in, and flash:

```bash
. ~/export-esp.sh                    # in each new shell
cargo build --release
espflash flash --chip esp32s3 target/xtensa-esp32s3-none-elf/release/swd-probe
```

The board comes back as the probe, `1209:0001`, a shared test ID (see
[USB identity](#usb-identity)). `BOARDSPEC_BOARD` builds for another board, such as
`BOARDSPEC_BOARD=example-board cargo build --release`; [docs/building.md](docs/building.md)
has the details.

### 3. Debug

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
probe-rs run --chip nRF52840_xxAA firmware.elf
```

## Manage probes with swdprobe

`swdprobe` handles the probe itself and never touches the target; probe-rs does that. Run
it with [uv](https://github.com/astral-sh/uv) from the repo; it needs
[libusb](https://libusb.info/).

```bash
uv run swdprobe list          # every probe, in either mode
uv run swdprobe info          # firmware, features, ports, targets
uv run swdprobe select 2      # route the debugger to port 2
uv run swdprobe current       # the current monitor's reading
uv run swdprobe bootloader    # reboot into update mode, print the serial port
```

From Python, flash the board on port 2 of a multiport probe:

```python
import subprocess

from swdprobe import find_probe

with find_probe().use_port(2) as selector:
    subprocess.run(
        ["probe-rs", "download", "--probe", selector, "--chip", "nRF52840_xxAA", "firmware.elf"],
        check=True,
    )
```

[tools/README.md](tools/README.md) documents the library and the CLI.

### Updating a running probe

```bash
uv run swdprobe bootloader    # prints the port, such as /dev/ttyACM0
espflash flash --chip esp32s3 --port /dev/ttyACM0 target/xtensa-esp32s3-none-elf/release/swd-probe
```

The probe comes back by itself once flashing finishes.

## Compatibility

- **SWD only:** no JTAG, no SWO.
- **Hosts:** Linux. macOS should work but is untested; Windows isn't supported.
- **Debuggers:** probe-rs. OpenOCD and pyOCD speak the same protocol but are untested.
- **Targets:** run on nRF52, nRF54L15, RP2040 (multidrop) and STM32G0 parts, flash
  programming included. [docs/targets.md](docs/targets.md) says which, on which builds and
  firmware.

This is a hobby project: expect rough edges, and see
[docs/known-issues.md](docs/known-issues.md).

## USB identity

The probe uses VID `0x1209`, PID `0x0001`, the [pid.codes](https://pid.codes/1209/0001/)
shared test PID. It is for private testing and **isn't unique**, so the tools also match
the manufacturer string `esp32-swd`. It must not be used on a device that is given away,
sold or manufactured: get your own VID/PID for that and set it where
[docs/cmsis-dap.md](docs/cmsis-dap.md#usb-identity) lists.

## Documentation

- [docs/building.md](docs/building.md): toolchain, feature flags, first flash, updates.
- [docs/hardware.md](docs/hardware.md): pins, remapping, LED, current monitor, example board.
- [docs/multiport.md](docs/multiport.md): several target boards on one probe.
- [docs/targets.md](docs/targets.md): verified targets, hosts and debuggers.
- [docs/troubleshooting.md](docs/troubleshooting.md): symptoms and fixes.
- [docs/known-issues.md](docs/known-issues.md): open problems and limits.
- [docs/cmsis-dap.md](docs/cmsis-dap.md): USB identity, implemented commands, edge cases.
- [docs/vendor-commands.md](docs/vendor-commands.md): the probe's vendor commands.
- [docs/swd-driver.md](docs/swd-driver.md): how SWD is clocked through SPI.
- [docs/architecture.md](docs/architecture.md): how the firmware is put together.
- [hwtests/README.md](hwtests/README.md): the hardware-test suite.
- [docs/releasing.md](docs/releasing.md): versions and how a release is made.

## Contributing

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup and
the checks CI runs.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT license ([LICENSE-MIT](LICENSE-MIT))

at your option.

Unless you explicitly state otherwise, any contribution intentionally submitted for
inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed
as above, without any additional terms or conditions. See
[CONTRIBUTING.md](CONTRIBUTING.md).
