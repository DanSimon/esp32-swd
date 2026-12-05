<!-- What testbins/ holds: small target programs for trying the probe on a board, and how to
     build and flash them. -->

# Test programs

Small programs for target boards, to try the probe with a real flash and run. Each is a
standalone crate with its own toolchain file, outside the firmware's workspace and CI.

| Program | Board | What it does |
|---------|-------|--------------|
| `rp2040-blinky` | Raspberry Pi Pico (RP2040) | Toggles GPIO 25, the Pico's LED, about twice a second. No HAL: registers only, on the boot ROM's clock |

## Running one

With [probe-rs](https://probe.rs) installed, from the program's directory, and the probe
selected by its USB ID, `1209:0001` (a shared test PID, for private testing only: see
[docs/cmsis-dap.md](../docs/cmsis-dap.md#usb-identity)):

```bash
PROBE_RS_PROBE=1209:0001:<serial> cargo run --release
```

`cargo run` builds the program, flashes it and runs it through `probe-rs run`; Ctrl-C
detaches and leaves it running. On a `multiprobe` build, name the port in the selector
(`1209:0001-<port>:<serial>`); `uv run swdprobe info` lists them. rustup installs the
target the first time.

The RP2040's LED pin is `LED` in `rp2040-blinky/src/main.rs`: boards other than the Pico
may use another GPIO.
