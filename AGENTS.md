- Follow the repo's `CONTRIBUTING.md`.
- See `README.md` for an overview.
- Use `docs/` to understand concepts, but only rely on the code itself.

## Layout

- `boards/`: the board specs the firmware is built from (`BOARDSPEC_BOARD`), checked against `swd-probe/board.schema.yaml`
- `docs/`: the firmware's design, the CMSIS-DAP and vendor-command protocols, hardware, building and releasing
- `hwtests/`: the hardware-test suite, a uv project of its own
- `images/`: the example board's schematic and PCB pictures
- `ina2xx-driver/`: the INA219/226/228 register driver, on `embedded-hal` alone
- `scripts/`: the build list, bad-spec and version checks that CI runs
- `swd-client/`: the SWD wire driver over SPI2 and ADIv5 DP access, with no board spec
- `swd-probe/`: the probe firmware, library and flashable binary: board spec, CMSIS-DAP, USB, ports and nRESET, LEDs, update mode and the current monitor
- `testbins/`: small target programs (blinkies for the RP2040, nRF52840, nRF52833, nRF54L15 and STM32G030) to flash through the probe, each a crate of its own
- `tools/`: `swdprobe`, the Python library and CLI that manages probes, never their targets

## Notes

- SWDIO and nRESET are open-drain pins in every configuration; driving either push-pull fights the target.
- The ±1 burst lengths in `swd-client/src/swd.rs` were measured on a live DP: read `docs/swd-driver.md` before changing them.
- The hardware tests erase every target board they run on.
