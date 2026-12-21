- Follow the repo's `CONTRIBUTING.md`.
- See `README.md` for an overview.
- Use `docs/` to understand concepts, but only rely on the code itself.

## Layout

- `bin/`: the `esp32-swd-bin` crate, the flashable firmware that joins the probe and the current monitor
- `boards/`: the board specs the firmware is built from (`BOARDSPEC_BOARD`), checked against `lib/board.schema.yaml`
- `current-monitor/`: the optional INA219/226/228 current monitor and SSD1306 display, over I²C
- `docs/`: the firmware's design, the CMSIS-DAP and vendor-command protocols, hardware, building and releasing
- `hwtests/`: the hardware-test suite, a uv project of its own
- `images/`: the example board's schematic and PCB pictures
- `lib/`: the `esp32-swd` crate, the probe itself: SWD over SPI, DP access, CMSIS-DAP and USB
- `scripts/`: the build list, bad-spec and version checks that CI runs
- `testbins/`: small target programs (blinkies for the RP2040, nRF52840, nRF52833, nRF54L15 and STM32G030) to flash through the probe, each a crate of its own
- `tools/`: `swdprobe`, the Python library and CLI that manages probes, never their targets

## Notes

- SWDIO and nRESET are open-drain pins in every configuration; driving either push-pull fights the target.
- The ±1 burst lengths in `lib/src/dap/swd.rs` were measured on a live DP: read `docs/swd-driver.md` before changing them.
- The hardware tests erase every target board they run on.
