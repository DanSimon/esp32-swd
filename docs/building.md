<!-- Installing the Xtensa toolchain, the build features, flashing a bare board and updating
a running probe, reading panics, and the checks CI runs. -->

# Building and flashing

Installing the toolchain, building the firmware with the features you need, flashing a
board for the first time, and updating a probe that already runs this firmware.

## Toolchain

The ESP32-S3 is an Xtensa chip, which upstream Rust doesn't target, so the firmware builds
with Espressif's Rust fork, installed by [`espup`](https://github.com/esp-rs/espup). You
need [rustup](https://rustup.rs) first.

```bash
cargo install espup --locked
espup install --targets esp32s3 --toolchain-version 1.97.0.0 --name esp-1.97.0.0   # about 1.7 GB under ~/.rustup
cargo install espflash --locked      # on Linux, needs libudev-dev and pkg-config
```

`espup install` downloads the Xtensa Rust toolchain, its LLVM and the Xtensa GCC
toolchain, and writes `~/export-esp.sh`, which sets `PATH` and `LIBCLANG_PATH` for them.
**Source it in each new shell before building:**

```bash
. ~/export-esp.sh
```

`rust-toolchain.toml` pins the toolchain to one esp release, named `esp-<version>`, and
`.cargo/config.toml` sets the target (`xtensa-esp32s3-none-elf`) and builds `core` from
source, so a plain `cargo build` in the repo does the right thing once the script is sourced.
The release is pinned because a new one can bring new lints; CI installs the same one. Without
that release installed under that name, cargo fails with "custom toolchain 'esp-…' … is not
installed": run the `espup install` above.

## Building

```bash
cargo build --release                       # default: status LED + background poll
cargo build --release --features ina228     # add the INA228 current monitor
```

The binary is `target/xtensa-esp32s3-none-elf/release/esp32-swd-bin`.

`cargo run --release` builds and flashes in one step: the runner is
`espflash flash --monitor --chip esp32s3`. espflash picks the serial port itself when
there's one candidate; set `ESPFLASH_PORT=/dev/ttyACM0` (say) when there are several.

### Feature flags

| Feature | Effect |
|---------|--------|
| *(default)* | `neopixel` + `poll`: status LED, and every port polled from boot. Needs nothing on the board beyond the SWD pins |
| `neopixel` | WS2812 status LED on `PIN_NEOPIXEL`: red = no target, green = target, white blink = transfers, off = polling off (see [hardware.md](hardware.md#status-led)). On multiport builds also the per-port strip on `PIN_PORT_LEDS`. Off → the LED code and the RMT peripheral are compiled out, and the pin is left alone |
| `poll` | Every port is polled from boot. The background target poll is a DPIDR read (after a JTAG-to-SWD switch until a target answers) every 100 ms on each polled port with no host session active. It never requests DP power-up, so it leaves the target's power state alone. Every build can poll, and a host switches it per port at run time (`swdprobe poll`). Off → polling starts off on every port, so the probe never drives the wire unless a host asks it to, turning polling on included |
| `ina219` / `ina226` / `ina228` | Enable the current monitor and select its chip (none by default). See [hardware.md](hardware.md#current-monitor) |
| `multiport` | Several target boards, with as many CMSIS-DAP interfaces as `ESP32_SWD_INTERFACES` says, each routed to one board at a time and usable at once. See [multiport.md](multiport.md) |
| `test-pins` | Skips USB; blinks port 0's SWDIO, SWCLK and nRESET in turn, for hardware bring-up |
| `test-swd` | Skips USB; loops a bare SWD comms test (JTAG-to-SWD switch, DPIDR read, power-up) |

An internal feature, enabled by the ones above: `current-monitor` (by a chip feature).

`ESP32_SWD_INTERFACES`, read at build time, sets a `multiport` build's interface count:
1 to 4 and at most the port count, defaulting to the port count up to 4. With 1 a host
switches one interface between the boards; with one per port every board has its own
interface. A single-port build refuses any value but 1. Cargo rebuilds when it changes.

The `bin` crate depends on `esp32-swd` with `default-features = false`, so its own
`neopixel` and `poll` features are what turn the library's LED on and its polling on at boot.

Every feature combination builds warning-free, except the ones that refuse to build on
purpose: two INA chips, and the default multiport port table with an INA chip (its pins
overlap the I²C bus).

```bash
cargo run --release --features ina228                # the example board
cargo run --release --no-default-features            # bare probe: no LED, polling off, no monitor
cargo run --release --no-default-features --features ina226   # current monitor only
cargo run --release --features multiport             # several boards, one interface each
ESP32_SWD_INTERFACES=1 cargo run --release --features multiport   # several boards, one at a time
ESP32_SWD_INTERFACES=2 cargo run --release --features multiport   # two at a time
cargo run --release --features test-swd
```

## First flash

A board that isn't running this firmware has to be put in its ROM download mode by hand:

1. Hold the **BOOT** button (GPIO 0) while plugging the board into USB, or hold BOOT and
   tap **RESET**. A board with blank flash starts in download mode without the button.
2. The board appears as Espressif's USB-Serial-JTAG device (`303a:1001`), a serial port
   such as `/dev/ttyACM0`.
3. Flash it:

   ```bash
   . ~/export-esp.sh
   cargo build --release
   espflash flash --chip esp32s3 target/xtensa-esp32s3-none-elf/release/esp32-swd-bin
   ```

   Add `--port /dev/ttyACM0` if espflash asks which port to use. espflash resets the
   board when it finishes; some boards stay in download mode until RESET is pressed or
   the board is replugged.

Once the firmware starts, it moves the USB port from the USB-Serial-JTAG device to the
chip's OTG controller and the board re-enumerates as the CMSIS-DAP probe (`1209:0001`), so
the serial port disappears. That's also why `cargo run`'s monitor shows only the ESP-IDF
second-stage bootloader's log and then loses the port: the firmware has no serial console
to watch.

## Updating a running probe

A probe running this firmware has no serial port, but it can reboot itself into download
mode on request, so it can be updated without touching the board:

```bash
uv run swdprobe bootloader
```

which prints the serial port the probe came up on:

```
Probe is in bootloader mode on /dev/ttyACM0.
```

Pass that port to espflash:

```bash
espflash flash --chip esp32s3 --port /dev/ttyACM0 target/xtensa-esp32s3-none-elf/release/esp32-swd-bin
```

espflash resets the chip when it finishes, and the probe comes back in CMSIS-DAP mode;
a separate `espflash reset` afterwards fails to connect. `espflash reset --chip
esp32s3 --port /dev/ttyACM0` on its own returns a probe in update mode to CMSIS-DAP mode
without flashing.
`espflash read-flash` resets the chip when it finishes, so enter update mode again before
flashing after it. With several probes plugged in, name one: `uv run swdprobe --serial
<serial> bootloader`. `uv run swdprobe info` shows what a probe was built with.

### Panics and hangs

A panic reboots the probe into update mode (`303a:1001`, LEDs blinking purple), so a
crashing build stays flashable this way. One that panics again before or while in update
mode doesn't reset again but stays in update mode. A hang does the same: if the firmware
stops running its tasks for 5 s, a watchdog resets it into update mode, once. Only a build
whose USB device stops answering while its tasks still run (a deadlock, say) needs the BOOT
button.

## Checks and CI

CI (`.github/workflows/ci.yml`) runs on GitHub-hosted runners with no secrets, so it
checks outside pull requests too. [CONTRIBUTING.md](../CONTRIBUTING.md#checks) lists the
commands, each as CI runs it; this section says what they cover.

- **Toolchain version:** CI installs the esp toolchain release `rust-toolchain.toml` pins,
  so local builds and CI check with the same one ([Toolchain](#toolchain)). Moving to a
  new release is a change to that file, together with the install command here and in the
  README.
- **MSRV:** CI also builds the firmware with the oldest esp release matching
  `rust-version` in `Cargo.toml`, without denying warnings, since older toolchains lint
  differently. The job fails if its version stops matching `rust-version`.
- **Python versions:** the `swdprobe` unit tests run on Python 3.12, the oldest it
  supports, and on 3.14, the repo's own.
- **Feature combinations:** `scripts/feature-combos.sh` lists them; a new feature needs a
  row there. The combinations that refuse to build on purpose are left out.
  `scripts/clippy-features.sh` runs clippy on each, and `scripts/rustdoc-features.sh`
  rustdoc.
- **Rustdoc** runs with `--document-private-items`, since most modules are `pub(crate)`,
  and documents the probe library and the current monitor with the features the binary
  builds them with. Broken intra-doc links fail it: a bit range like `A[3:2]` in a doc
  comment needs backticks.
- **Linker warnings** only show on a link, and `-D warnings` doesn't cover them, so the
  release build adds `-D linker-messages`. The one ld always gives with esp-hal's linker
  script, an RWX `LOAD` segment, is turned off in `bin/build.rs`, which says why.
- **cargo deny** allows permissive licenses and crates.io only, and fails on advisories
  and yanked crates; the ones `deny.toml` ignores carry their reason. It also runs weekly.
- **Version check:** `scripts/check-version.sh` fails unless the workspace version,
  `swdprobe`'s and the newest release in `CHANGELOG.md` are the same
  ([releasing.md](releasing.md)). Until the first release, the changelog has no release
  to compare, so only the two manifests must agree.
- `ruff format` runs on the package directories only: on `tools/` it would reformat the
  code in its README.

`uv run pre-commit install` runs `cargo fmt` and the Python checks on each commit. The
hardware tests in [`hwtests/`](../hwtests/README.md) need a probe and boards, so CI
type-checks them but doesn't run them.
