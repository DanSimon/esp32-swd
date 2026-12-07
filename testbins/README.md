<!-- What testbins/ holds: small target programs for trying the probe on a board, and how to
     build and flash them. -->

# Test programs

Small programs for target boards, to try the probe with a real flash and run. Each is a
standalone crate with its own toolchain file, outside the firmware's workspace and CI. The
hardware tests run each one and check its RTT log (`--testbins` in
[hwtests](../hwtests/README.md)).

## Running one

With [probe-rs](https://probe.rs) installed, from the program's directory, and the probe
selected by its USB ID, `1209:0001` (a shared test PID, for private testing only: see
[docs/cmsis-dap.md](../docs/cmsis-dap.md#usb-identity)):

```bash
PROBE_RS_PROBE=1209:0001:<serial> cargo run --release
```

`cargo run` builds the program, flashes it and runs it through `probe-rs run`, which
shows the program's RTT log: a line at boot, one each time the LED changes and the message
of any panic. Ctrl-C detaches and leaves the program running. On a build with several
interfaces, name the interface on the board's port in the selector
(`1209:0001-<interface>:<serial>`); `uv run swdprobe info` lists them, with each one's port. rustup installs the target the first time.

## What the nRF programs do first

A blinky that only toggles a pin would lock out the next flash on newer nRF chips, so the
nRF programs set a few things up before they blink:

- **nRF52840 and nRF52833: the debug port.** Newer revisions (build code F and later on the
  nRF52840, B and later on the nRF52833) close the debug port at every reset unless the
  firmware opens it, and then only an erase-all reopens it. On those revisions the program
  writes `UICR.APPROTECT` to leave the port to firmware, and opens it at each boot.
- **nRF52840: REG0 at 3.3 V.** With an erased UICR, REG0 gives 1.8 V, too little to light
  the nice!nano's LED. The program sets `UICR.REGOUT0` to 3.3 V.
- **nRF54L15: debug access.** With an erased UICR, the chip permits debug only if the
  firmware does, through the TAMPC signals, which the program sets at each boot.

UICR is read only at reset, so a program that writes it then restarts the chip once. The
first `cargo run` after an erase reports this as `Firmware exited unexpectedly`; the
program carries on blinking, and later runs don't restart.
