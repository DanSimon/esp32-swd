<!-- Attaching several target boards to one probe: the lines and multiprobe builds, the port
table they share, and the per-port LEDs. -->

# Several target boards on one probe

Two builds attach several target boards to one probe. They share the same wiring and
`PORTS` table, so you pick one by what you flash:

- **Lines mode** (`multiport-lines`): one probe, one board at a time. The host or a button
  switches between ports.
- **Multiprobe** (`multiprobe`): one CMSIS-DAP probe per port, each fixed to its board, all
  usable at the same time.

The two features can't be enabled together.

## Wiring

Each board gets its own SWDIO wire, through a 100 Ω resistor from its `swdio` pad, with its
`swdio_sense` pad straight on the line, or one pad doing both (`swdio_sense` equal to
`swdio` in the table). Boards stay powered and wired while off the wire, so a running board
(a BLE peer, say) is left alone. A port off the wire has its SWCLK held low, so a board with
its own SWCLK sees no clock edges at all. A switch moves SWCLK between SPI2 and the low
GPIO without ever letting it float: a board that pulls SWCLK up, such as the RP2040, would
otherwise see an edge, which with SWDIO high reads as a start bit and desyncs its DP.

Each port's nRESET and enable pins are optional. A port without nRESET can only be reset
over SWD, which is what probe-rs does by default, and answers `DAP_ResetTarget` with
Execute = 0.

## The port table

The port table is `PORTS` in `lib/src/config.rs`, one row per port; the port count is its
length. The default is a table for four boards, each with its own SWCLK and one pad for
SWDIO and sense, with no nRESET and no enables:

| Port | SWCLK | SWDIO = sense |
|------|-------|---------------|
| 0 | 2 | 3 |
| 1 | 1 | 5 |
| 2 | 8 | 9 |
| 3 | 10 | 11 |

Port 2 uses GPIO 8 and 9, the current monitor's I²C pins, so the default table builds
only without an INA chip feature. To use both, move port 2 or the I²C pins.

The build checks the table as it does a single-port one ([hardware.md](hardware.md#pin-checks)),
plus each mode's rules:

- **Lines mode** may share SWCLK or nRESET between ports.
- **Multiprobe** needs every port to have its own SWCLK, and its own nRESET or none, since
  every port's session stays live while another has the wire: a shared SWCLK would
  line-reset an idle port's board, and a shared nRESET would reset it. It allows at most
  4 ports, one per bulk IN endpoint the USB controller has besides EP0.

## Per-port LEDs

With `neopixel`, multiport builds also drive a chain of WS2812s on GPIO 12
(`PIN_PORT_LEDS`, `None` for no strip), one LED per port in port order, nearest the probe
first. Each shows its own port in the status LED's colors, and is off while its port's
polling is off and no host session is open on it; in lines mode only the selected port's LED
is lit, so the whole strip is dark while the selected port's polling is off. The onboard LED
sums them up: green while any port's LED is green, blinking on any port's transfers, else
red while any is red, else off.

Polling is set per port (`swdprobe poll off --port 2`) and, in lines mode, stays with the
port while others are selected.

## Lines mode

```bash
cargo run --release --features multiport-lines
```

The probe presents its ports to the host, with port 0 selected at boot. Pick a port from
the host, or press the button (GPIO 13 to GND, `PIN_PORT_BUTTON`) to advance to the next
one. Selecting a port ends any active debug session and forgets the target, so attach
afterwards.

```bash
uv run swdprobe info            # "ports  4 (port 0 selected)"
uv run swdprobe select 2
probe-rs info
```

Scripts can do the same through the `swdprobe` library, which also keeps other clients
off the port while a flash runs; see [tools/README.md](../tools/README.md).

## Multiprobe

```bash
cargo run --release --features multiprobe
```

The probe has one CMSIS-DAP v2 USB interface per port, named `CMSIS-DAP v2 port <n>`, and
probe-rs sees each as a probe of its own. Debuggers on different ports run at the same
time: the probe moves the wire between ports for each command, and each port keeps its own
session, settings and SWD clock included, so a halted core on one port is left alone while
the others are attached, read or reset, and each debugger's `--speed` applies to its own
board. There is no port switching and no button.

```bash
uv run swdprobe info            # one probe-rs selector per port
probe-rs info --probe 1209:0001-2:F412FAE043A8
```

A probe-rs selector without the `-<n>` matches every port's interface, and probe-rs then
asks which one to use, or fails without a terminal, so scripts must name the port.

Command handlers run one at a time, so a long one on one port (a WAIT-retry loop, a
`DAP_SWJ_Pins` wait, a slow clock) delays the others for its length, at most 3 s.
