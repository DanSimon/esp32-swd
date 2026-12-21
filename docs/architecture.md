<!-- The firmware's structure: its crates, how a CMSIS-DAP command reaches the SWD wire, the
background tasks, update mode, and a map of the modules in lib/. -->

# Architecture

How the firmware is put together: the crates, the path a CMSIS-DAP command takes from
USB to the SWD wire, and what each module in `lib/` does.

The firmware is `no_std` + `no_main`, built on [`esp-hal`](https://github.com/esp-rs/esp-hal)
and the [Embassy](https://embassy.dev) async executor (via `esp-rtos`). It is
target-agnostic: the host drives all AP and memory access, so the firmware carries no
target-specific knowledge. Flash programming is driven entirely by the host: probe-rs
uploads its own flash algorithm to the target's RAM and runs it over `DAP_Transfer` and
`DAP_TransferBlock`.

## Crates

The repository is a Cargo workspace, plus two Python projects:

| Crate | Purpose |
|-------|---------|
| `lib/` (`esp32-swd`) | Core probe library: SWD driver, ADIv5 DP access, CMSIS-DAP handling, USB device. Exposes `run(Peripherals)` |
| `bin/` (`esp32-swd-bin`) | Flashable binary. `main.rs` inits the SoC under `esp-rtos`, then joins `esp32_swd::run()` and, on a board with a current monitor (`esp32_swd::config::CURRENT_MONITOR`), `current_monitor::run()`, whose readings it passes to `esp32_swd::monitor::publish`; its panic handler calls `esp32_swd::on_panic()` |
| `current-monitor/` | Optional INA219/226/228 current-sense driver with SSD1306 OLED readout (I²C). `run(p, config, sink)` picks the driver from `config`'s chip model and hands every reading (or `None` while the chip is missing) to `sink`; it knows nothing of USB |
| `tools/` | `swdprobe`, the Python library and CLI for managing probes: list them, read status and current readings, switch target ports, reboot into update mode ([tools/README.md](../tools/README.md)). Never touches the target |
| `hwtests/` | Hardware tests, run against live probes and their boards; a uv project of its own ([hwtests/README.md](../hwtests/README.md)) |

## How a command flows

```
Host (probe-rs)
      │  USB bulk, CMSIS-DAP v2
usb.rs           one interface and command loop per PortSession
      │
dap/commands.rs  length check, then dispatch against a Ctx
      │
dap/probe.rs     Probe: Wire + PortSessions behind one mutex; bind() routes the wire
      │
dap/adiv5.rs     typed DP registers (poll task, DAP_WriteAbort)
dap/swd.rs       SwdDriver: SWD framing shifted through SPI2
      │
Target (SWD)
```

1. `usb.rs` assembles a request from bulk packets. A request ends on a short packet, or
   on a full one once it holds a whole command.
2. `dap/commands.rs` checks the request against its own length (`request_len`) before
   any handler runs, then runs the handler against a `Ctx`: its session, the wire and the
   probe's serial.
3. `Probe::bind` routes the wire to the session's port (with several interfaces) and
   applies that session's SWD configuration before each command or poll.
4. `dap/swd.rs` clocks each SWD transfer through SPI2 as two bursts; see
   [swd-driver.md](swd-driver.md).

The probe holds one `Wire` (the SWD driver and the port pins) and one `PortSession` per
USB interface (`config::INTERFACES`, one on a single-port build). A session holds the
connected state, the transfer configuration, the `DAP_SWD_Configure` byte and the poll
task's view of its target. Both live behind one mutex, so a command and a poll never
share the wire.

## Background tasks

`lib::run` joins the USB task with the poll task and the optional ones:

- **Poll**: probes each session's port for a target (a DPIDR read, after a JTAG-to-SWD
  switch until a target answers, then a multidrop wake and TARGETSEL for each known
  multidrop part if none does; never a DP power-up) to drive `DAP_Vendor3`. It skips a
  port with polling off (the per-port flags in `Ports`, switched by `DAP_Vendor5`; all on at
  boot with the `poll` feature, all off without), and a port while its host has a DAP
  session active (`DAP_Connect` to `DAP_Disconnect`), so its TARGETSEL can't switch a
  multidrop DP such as the RP2040's away from the one the host selected. After each pass
  it sets every port's LED state: with polling on, green for a present target and red
  otherwise; with it off, green during a session and off otherwise.
- **LED** (a board with a status LED): renders each port's status on the onboard WS2812
  and, on a board with one, the per-port strip.
- **Port button** (a multiport board with a button, built with one interface): moves the
  interface to the next port.

The current monitor runs in `bin`, not `lib`: `bin` publishes each reading to
`lib::monitor`, and `DAP_Vendor4` answers from the latest one.

## Update mode, panics and hangs

`DAP_Vendor0` sets a flag in RTC RAM and resets; on the next boot `bootloader.rs` sees the
flag, switches the USB PHY to the chip's built-in USB-Serial-JTAG device (`303a:1001`) and
blinks the LEDs purple. `espflash` can then flash the probe over USB without the BOOT
button.

A panic takes the same path, once. A panic on a boot already in or headed for update mode
stops the watchdogs (a panic before `esp_hal::init` finds the bootloader's still armed),
switches the PHY itself and spins rather than resetting again, so a crashing build stays
flashable.

A hang takes it too. Before USB init takes the PHY, a normal build arms TIMG1's watchdog
(5 s), and one more future joined into `run()` feeds it every second. Every task shares
one executor, so code that spins anywhere, the current monitor included, starves the feeder
and the watchdog resets the chip. A boot whose reset reason is that watchdog (`CoreMwdt1`,
which neither the ROM's watchdog nor the bootloader's produces) goes to update mode, which
never arms it, so a hang there stays on USB-Serial-JTAG rather than looping. A CMSIS-DAP
command runs without an await, so a transfer request stops retrying WAITs 3 s after it
starts, whatever the clock and however many transfers it holds; `DAP_SWJ_Pins` waits at
most 3 s too. The bring-up test builds never take the PHY off USB-Serial-JTAG, so they
don't arm it.

## `lib/` modules

| Module | Purpose |
|--------|---------|
| `lib.rs` | `run(Peripherals)` and `on_panic()`; picks test or normal mode by feature and joins the USB task with the poll task, the watchdog feeder and the optional LED and port-button tasks. `cfg(probe)` (set by `build.rs`) marks a normal build, neither `test-pins` nor `test-swd`, and gates everything those skip |
| `usb.rs` | USB bulk device: one interface and command loop per `PortSession`, request framing and ZLPs, the MAC-derived serial, and the data-toggle reset on SET_CONFIGURATION (see [cmsis-dap.md](cmsis-dap.md)) |
| `poll.rs` | Background target poll and the LED states it sets, described above |
| `pins.rs` | Compile-time checks on every pin of the board spec, through `config.rs` (see [hardware.md](hardware.md#pin-checks)). They stand in for typed pin ownership, since the firmware takes pads by number |
| `port.rs` | Port pins and per-port settings: `Ports` (enable pins, which port is on the wire, each interface's port, which ports are polled, and with several interfaces each port's nRESET). `Ports::new` connects SPI2 to port 0 at boot and holds every other SWCLK low. `select`, which moves one interface to another port and ends its session; `route(port)`, which moves the wire for one command without touching any session (several interfaces only); the button task (one interface only) |
| `bootloader.rs` | The update-mode flag (an RTC-RAM word, accessed volatile), the PHY switch and the purple blink; the panic path and the hang watchdog above |
| `dap/probe.rs` | `Wire`, `PortSession` and `Probe`. `Probe::bind` routes the wire per command and applies the session's `DAP_SWD_Configure` and clock; `PortSession::end` (on `DAP_Disconnect`, USB disable, a move to another port) releases nRESET and restores the session's defaults |
| `dap/commands.rs` | CMSIS-DAP command parser and dispatcher |
| `dap/swd.rs` | SWD protocol types (`Ack`, `Request`) and the SPI-backed `SwdDriver`, which starts on no pads; `connect_port` puts SPI2 and nRESET on a `PORTS` row. nRESET's pad has its input on, so `DAP_SWJ_Pins` can read it |
| `dap/adiv5.rs` | ADIv5 DP layer: typed DP register access. Never requests DP power-up on its own behalf, and has no AP or memory layer: the host issues those itself as raw `DAP_Transfer` packets |
| `monitor.rs` | The current monitor's latest reading (`Reading`, `publish`, `snapshot`). On a board without a monitor, the snapshot always says the build has none |
| `led.rs` | Probe status API (`ProbeState`, `set_state(port, ..)`, `note_transfer(port)`), kept per port, and the LED task, which also sums the ports up on the onboard LED |
| `config.rs` | The board's wiring and parts, generated by `build.rs` from its spec (`PORTS`, the `PIN_*` part pins, `CURRENT_MONITOR`), the interface count and the SWD clock's default |
| `build.rs` | Reads the board spec ([boards/README.md](../boards/README.md)), checks it against `board.schema.yaml` and its port table for gaps, and writes the constants `config.rs` includes. Sets `cfg(multiport)` for more than one port, boardspec's `spec_*` flags (`spec_led`, `spec_current_monitor`, …) and `cfg(probe)` |
| `pin_test.rs` | Hardware bring-up: blinks port 0's SWDIO, SWCLK and nRESET in turn (`test-pins` feature) |
| `swd_test.rs` | Bare SWD comms test: JTAG-to-SWD switch, DPIDR read, power-up (`test-swd` feature) |

## Current monitor and USB

The display is flushed over async I²C. A blocking flush (a 512-byte frame, about 46 ms at
100 kHz) would stall USB past probe-rs's 50 ms `DAP_Info` timeout when it opens the probe,
which leaves probe-rs's answers one behind (`Unexpected answer to command`).

Command handlers otherwise run to completion on the executor, so a long one (a WAIT-retry
loop, a `DAP_SWJ_Pins` wait) stalls every interface's USB traffic for its length.
