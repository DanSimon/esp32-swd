# Changelog

Notable changes to esp32-swd, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) as
[docs/releasing.md](docs/releasing.md#versions) applies it. The firmware and `swdprobe`
share one version.

## [Unreleased]

### Added

- `DAP_SWJ_Clock` sets the SWD clock, so `probe-rs --speed` (and OpenOCD's
  `adapter speed`, pyOCD's `-f`) work: the fastest speed the probe can make at or below the
  request, from 78.125 kHz up to 80 MHz. Each host session has its own clock, back to
  2 MHz when the session ends.
- The background poll finds an RP2040: when no DP answers, it wakes the SWD multidrop bus
  and selects core 0, so the status LED and `DAP_Vendor3` see a freshly powered RP2040.
- Blinky test programs for the nRF52840, nRF52833, nRF54L15 and STM32G030 in `testbins/`,
  alongside the RP2040 one.

### Changed

- probe-rs sessions with no `--speed` run at probe-rs's default, 1 MHz, instead of 2 MHz.
- A `DAP_Transfer` or `DAP_TransferBlock` request stops retrying WAITs 3 s after it
  starts, so a slow clock can't run it into the probe's watchdog. Below 1 MHz this can cut
  a large retry count short.

### Fixed

- A multiport port switch no longer floats the SWCLK lines it moves. A board that pulls
  SWCLK up, such as the RP2040, could see the float as a clock edge and lose sync with its
  debug port, most often while other ports were busy.

## [0.3.0] - 2026-12-02

First public release.

[Unreleased]: https://github.com/DanSimon/esp32-swd/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/DanSimon/esp32-swd/releases/tag/v0.3.0
