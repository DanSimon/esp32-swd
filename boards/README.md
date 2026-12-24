<!-- The board specs the firmware is built from: the facts, adding a board, and building
for one. -->

# Board specs

Each YAML file here is a board spec: what one probe board has and how it's wired. The
firmware is built for one spec, which gives it the port table, every other pin, and which
parts the board has. The specs use the [boardspec](https://github.com/DanSimon/embedded-tools)
format: a file can `extends` one other spec and `include` more, and its own facts override
theirs.

| Spec | Board |
|------|-------|
| `generic` | Default wiring, nRESET on GPIO7, WS2812 status LED on GPIO48. The build's default |
| `generic-bare` | `generic` without the status LED |
| `example-board` | The [example board](../docs/hardware.md#example-board): no nRESET, status LED, INA228 current monitor |
| `example-board-ina219`, `example-board-ina226` | `example-board` with an INA219 or INA226 |
| `multiport` | Four target ports, status LED, per-port LED strip on GPIO12, port button on GPIO13 |
| `multiport-bare` | The same four ports, with no LEDs and no port button |

`blocks/` holds building blocks, not boards: `single-port` (the default SWD pads),
`multiport-4` (the four-port table) and `status-led`.

## Building for a board

`BOARDSPEC_BOARD` names the spec; with it unset, the build uses `generic`.

```bash
cargo build --release                                   # generic
BOARDSPEC_BOARD=example-board cargo build --release
BOARDSPEC_BOARD=multiport cargo run --release           # build and flash
```

`.cargo/config.toml` points `BOARDSPEC_DIR` at this directory, overriding any value the
shell sets. To build from a spec kept elsewhere, give the directory on the command line:

```bash
BOARDSPEC_BOARD=myboard cargo build --release \
    --config 'env.BOARDSPEC_DIR.value="/abs/path/to/specs"' \
    --config env.BOARDSPEC_DIR.relative=false
```

Changing the spec, or `BOARDSPEC_BOARD`, rebuilds the firmware.

## Facts

[`swd-probe/board.schema.yaml`](../swd-probe/board.schema.yaml) declares the facts the firmware reads
and which ones depend on which. A part is present when its group is, and then every fact
of the group but the optional ones is required.

| Fact | Means |
|------|-------|
| `chip.model` | `esp32s3`, the only chip the firmware runs on |
| `port.N.swclk`, `port.N.swdio`, `port.N.swdio_sense` | Target port *N*'s SWD pads, *N* = 0, 1, … with no gaps, at most 32 rows. `swdio_sense` may be the `swdio` pad |
| `port.N.nreset` | Optional open-drain reset line. Without it the port resets its target over SWD only |
| `port.N.enable` | Optional board-enable pin, driven high while an interface is routed to the port |
| `led.model`, `led.data_pin` | The status LED: `ws2812` |
| `port_leds.model`, `port_leds.data_pin` | A per-port WS2812 strip (`ws2812`), one LED per port. Only on a board with more than one port and a status LED |
| `port_button.pin` | A button to GND that moves a one-interface build to the next port. Only on a board with more than one port |
| `current_monitor.model` | The current monitor's chip: `ina219`, `ina226` or `ina228` |
| `current_monitor.scl_pin`, `current_monitor.sda_pin` | Its I²C bus, shared with the SSD1306 display |
| `current_monitor.shunt_ohms` | The shunt resistor, in ohms |
| `current_monitor.addr` | The chip's 7-bit I²C address, `0x40` or decimal |

Pins are written as esp-hal names them: `GPIO48`, not `48`. The firmware ignores the
free-text `board.description`. A board with more than one port is a multiport board
([multiport.md](../docs/multiport.md)).

## Adding a board

Write a spec here that extends a block and includes the parts it has, then adds or
overrides its own facts:

```yaml
extends: blocks/single-port
include: blocks/status-led
board:
  description: My ESP32-S3 board, with the LED on GPIO38 and nRESET on GPIO7
port:
  0:
    nreset: GPIO7
led:
  data_pin: GPIO38
```

A spec can override a fact it inherits but not remove one, which is why the blocks carry
no optional part: a board adds nRESET, the LED and the rest itself.

The build checks the spec, and a spec that doesn't fit fails it, naming the fact: against
the schema, then for gaps in the port table and pins not written `GPIOn`, then in
[`swd-probe/src/pins.rs`](../swd-probe/src/pins.rs) for pins the chip doesn't have, pins on USB or the
flash, and a pin in two uses ([hardware.md](../docs/hardware.md#pin-checks)). A spec the
schema allows but misspells an optional fact in (`port.0.nrest`) still builds, without it.

A new spec here also needs a row in `scripts/feature-combos.sh`, so CI builds it.
