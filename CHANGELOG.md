# Changelog

Notable changes to esp32-swd, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) as
[docs/releasing.md](docs/releasing.md#versions) applies it. The firmware and `swdprobe`
share one version.

## [Unreleased]

### Added

- Board specs: the firmware is built for a YAML board spec from `boards/`, named by
  `BOARDSPEC_BOARD` (`generic` when unset), which gives the port table and every other pin
  and says whether the board has a status LED, a per-port LED strip, a port button and a
  current monitor. A new board is a spec, not a source edit, and a spec that doesn't fit
  fails the build, naming the fact. The repo ships `generic`, `generic-bare`,
  `example-board` (with `-ina219` and `-ina226` variants), `multiport` and
  `multiport-bare`. See [boards/README.md](boards/README.md).
- The current monitor's chip, I²C pins, shunt resistor and I²C address come from the spec
  (`current_monitor`).

### Changed

- **Breaking:** the firmware's crates are now `swd-probe` (the probe firmware, flashable
  binary included), `swd-client` (the SWD driver and ADIv5 DP access) and `ina2xx-driver`
  (the INA219/226/228 driver). The image to flash is
  `target/xtensa-esp32s3-none-elf/release/swd-probe`, no longer `esp32-swd-bin`, and the
  package flag is `-p swd-probe`. The board-spec schema is `swd-probe/board.schema.yaml`.
- A multiport board can have no port button: a one-interface build then moves between
  ports only when a host asks.
- A board without a status LED can use GPIO 48 in its port table.

### Removed

- **Breaking:** the hardware cargo features. Build for a board spec instead:
  - default features (`neopixel`): `generic`, the default spec;
  - `--no-default-features --features poll`: `BOARDSPEC_BOARD=generic-bare`;
  - `ina219`, `ina226`, `ina228`: a spec with `current_monitor`, such as `example-board`
    (INA228) or `example-board-ina219` / `example-board-ina226`;
  - `multiport`: `BOARDSPEC_BOARD=multiport`, or `multiport-bare` without `neopixel`.

  The default features are `poll` alone. The pin constants in `swd-probe/src/config.rs` are
  generated from the spec, so editing them no longer remaps anything.

## [0.4.0] - 2026-12-18

### Added

- `DAP_SWJ_Clock` sets the SWD clock, so `probe-rs --speed` (and OpenOCD's
  `adapter speed`, pyOCD's `-f`) work: the fastest speed the probe can make at or below the
  request, from 78.125 kHz up to 80 MHz. Each host session has its own clock, back to
  2 MHz when the session ends.
- The background poll finds an RP2040: when no DP answers, it wakes the SWD multidrop bus
  and selects core 0, so the status LED and `DAP_Vendor3` see a freshly powered RP2040.
- Blinky test programs for the nRF52840, nRF52833, nRF54L15 and STM32G030 in `testbins/`,
  alongside the RP2040 one.
- One `multiport` build feature for several target boards, with 1 to 4 CMSIS-DAP
  interfaces (`ESP32_SWD_INTERFACES` at build time, as many as the port table allows by
  default), each routed to one port. Between one interface and one per port, it gives,
  say, two debuggers at once over four or more boards. See
  [docs/multiport.md](docs/multiport.md).
- `DAP_Vendor2` moves the asking interface to another port and refuses one another
  interface is on with the new status `0x01`; `DAP_Vendor1` appends the interface count,
  the asking interface and every interface's port.
- `swdprobe` follows the routes: `use_port` moves a free interface to the port when none is
  there, `select_port` takes `interface=` and raises the new `PortHeld`, `port_selector`
  raises the new `NotRouted` for a port no interface is on, and `Probe.routes()`,
  `Probe.interface_selector()`, `Probe.multi_interface` and `Status.interfaces`, `routes`,
  `port_switching` and `multi_interface` are new. `swdprobe select` takes `--interface`.

### Changed

- `DAP_Vendor3` bit 3 means more ports than interfaces (an interface can move), and bit 4
  more than one interface. Builds equivalent to `multiport-lines` and `multiprobe` set the
  bits those did; a build in between sets both.
- **Breaking:** on a build with one interface per port, `DAP_Vendor2` answers `0x01` for
  another port, rather than `0xFF`.
- A multiport build's enable pins are driven, and its per-port LEDs lit, only for ports an
  interface is on.
- **Breaking:** `swdprobe info` shows the routes, and with several interfaces one line per
  interface (selector, port, target); its JSON gains `interfaces` and `routes`, and its
  `ports` list has one entry per interface, with its `interface` and `port`. Its `features`
  line names bits 3 and 4 `port-switching` and `multi-interface`.
- probe-rs sessions with no `--speed` run at probe-rs's default, 1 MHz, instead of 2 MHz.
- A `DAP_Transfer` or `DAP_TransferBlock` request stops retrying WAITs 3 s after it
  starts, so a slow clock can't run it into the probe's watchdog. Below 1 MHz this can cut
  a large retry count short.

### Deprecated

- `swdprobe`'s `Status.multiport_lines`, `Status.multiprobe` and `Probe.multiprobe`: use
  `Status.port_switching`, `Status.multi_interface` and `Probe.multi_interface`. They go in
  the next release.

### Removed

- **Breaking:** the `multiport-lines` and `multiprobe` build features: build with
  `--features multiport` and `ESP32_SWD_INTERFACES=1` for the first, or no
  `ESP32_SWD_INTERFACES` (one interface per port, up to 4) for the second.

### Fixed

- A multiport port switch no longer floats the SWCLK lines it moves. A board that pulls
  SWCLK up, such as the RP2040, could see the float as a clock edge and lose sync with its
  debug port, most often while other ports were busy.

## [0.3.0] - 2026-12-02

First public release.

[Unreleased]: https://github.com/DanSimon/esp32-swd/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/DanSimon/esp32-swd/releases/tag/v0.4.0
[0.3.0]: https://github.com/DanSimon/esp32-swd/releases/tag/v0.3.0
