<!-- Attaching several target boards to one probe: multiport boards, their interfaces and
the ports they're routed to, the port table, and the per-port LEDs. -->

# Several target boards on one probe

A multiport board attaches several target boards to one probe: its board spec has more
than one row in the port table ([boards/README.md](../boards/README.md)). The probe has N
target ports, one per row, and M CMSIS-DAP interfaces, M ≤ N, set at build time. Each interface is routed to one port at a time, and debuggers on different interfaces
run at the same time. A host can move its interface to another port that no interface is
on.

```bash
BOARDSPEC_BOARD=multiport cargo run --release                          # as many interfaces as allowed
BOARDSPEC_BOARD=multiport ESP32_SWD_INTERFACES=1 cargo run --release   # one interface
```

`ESP32_SWD_INTERFACES` is 1 to 4, and at most the port count; unset, it is the port count up
to 4, the ESP32-S3's USB controller having 4 bulk IN endpoints besides EP0. Its value gives
three shapes of the same build:

| Interfaces | Debuggers at once | Moving an interface | Shown as |
|------------|-------------------|---------------------|----------|
| 1 | one | to any port | port switching |
| one per port | one per port | never: every port is held | multi-interface |
| in between (say 2 over 4 ports) | M | to a port no interface is on | both |

With one interface, a host (or the port button) picks which board it reaches. With one per
port, every board has its own debugger and nothing moves. In between, M debuggers share N
boards.

## Wiring

Each board gets its own SWDIO wire, through a 100 Ω resistor from its `swdio` pad, with its
`swdio_sense` pad straight on the line, or one pad doing both (`swdio_sense` equal to
`swdio` in the spec). Boards stay powered and wired while off the wire, so a running board
(a BLE peer, say) is left alone. A port off the wire has its SWCLK held low, so a board with
its own SWCLK sees no clock edges at all. A switch moves SWCLK between SPI2 and the low
GPIO without ever letting it float: a board that pulls SWCLK up, such as the RP2040, would
otherwise see an edge, which with SWDIO high reads as a start bit and desyncs its DP.

Each port's nRESET and enable pins are optional. A port without nRESET can only be reset
over SWD, which is what probe-rs does by default, and answers `DAP_ResetTarget` with
Execute = 0.

## The port table

The port table is the spec's `port.N` rows, `port.0` up with no gaps; the port count is
their number. The `multiport` and `multiport-bare` specs share a table for four boards
(`boards/blocks/multiport-4.yaml`), each with its own SWCLK and one pad for SWDIO and
sense, with no nRESET and no enables:

| Port | SWCLK | SWDIO = sense |
|------|-------|---------------|
| 0 | 2 | 3 |
| 1 | 1 | 5 |
| 2 | 8 | 9 |
| 3 | 10 | 11 |

Port 2 uses GPIO 8 and 9, the default current-monitor I²C pins, so a board on this table
with a current monitor puts its I²C bus on other pins.

The build checks the table as it does a single-port one ([hardware.md](hardware.md#pin-checks)),
plus a rule that depends on the interface count:

- **One interface** may share SWCLK or nRESET between ports.
- **Several interfaces** need every port to have its own SWCLK, and its own nRESET or none,
  since every interface's session stays live while another has the wire: a shared SWCLK
  would line-reset an idle port's board, and a shared nRESET would reset it. Each port
  then costs at least two pads, SWCLK and SWDIO.

The table holds up to 32 ports. A wider probe only pays off with more ports than
interfaces: eight boards over four interfaces, say, a spec that extends
`blocks/multiport-4` with four more rows:

```yaml
extends: blocks/multiport-4
port:
  4:
    swclk: GPIO14
    swdio: GPIO15
    swdio_sense: GPIO15
  5:
    swclk: GPIO16
    swdio: GPIO17
    swdio_sense: GPIO17
  6:
    swclk: GPIO18
    swdio: GPIO21
    swdio_sense: GPIO21
  7:
    swclk: GPIO38
    swdio: GPIO39
    swdio_sense: GPIO39
```

## Routes

At boot interface *n* is on port *n*; the ports past the last interface have no interface.

- A host moves the interface it talks through with `DAP_Vendor2`
  ([vendor-commands.md](vendor-commands.md#dap_vendor2-0x82-port-select)), or
  `swdprobe select`. Moving ends that interface's debug session and forgets its target, so
  attach afterwards. Sessions on other interfaces carry on.
- A port another interface is on is refused, and nothing moves. No command moves another
  host's interface, so a debugger's board is never taken from under it.
- A port's enable pin is driven, and its board powered, while an interface is on it.
- A port no interface is on has its SWCLK held low and is never polled, and its LED is off.
- `DAP_Vendor1` reports every interface's port, and `swdprobe info` shows them:

```bash
uv run swdprobe info            # "interfaces  2 (0 → port 0, 1 → port 1)"
uv run swdprobe select 3 --interface 1
```

With one interface, the port button (a switch to GND on `port_button.pin`, GPIO 13 on the
`multiport` spec) moves it to the next port. A board without one switches ports only when
a host asks. With several interfaces the button is unused: whoever pressed it couldn't tell
which debugger they'd be cutting off.

### Selectors

Each interface is its own CMSIS-DAP probe to probe-rs. With one interface its selector is
`1209:0001:<serial>`; with several, `1209:0001-<n>:<serial>` for interface *n*, since a
selector without the `-<n>` matches every interface, and probe-rs then asks which one to
use, or fails without a terminal.

A selector names an interface, not a board: it reaches whichever port the interface is on
when probe-rs runs. Where interfaces can move, a selector is only good while nothing moves
its interface, so:

- scripts take it from `swdprobe`'s `use_port`, which routes an interface to the port and
  keeps it there for the block ([tools/README.md](../tools/README.md));
- by hand, check the route with `swdprobe info` first;
- a tool that maps port *n* to interface *n* works only where every port has its own
  interface: with fewer interfaces than ports it can reach the wrong board after a move.

```bash
uv run swdprobe info            # one probe-rs selector per interface
probe-rs info --probe 1209:0001-1:F412FAE043A8
```

### Interface names

The USB interface strings say what each interface is: `CMSIS-DAP v2` with one interface,
`CMSIS-DAP v2 port <n>` with one per port (which is fixed to port *n*), and
`CMSIS-DAP v2 interface <n>` in between.

## Several debuggers at once

With several interfaces, the probe moves the wire to an interface's port for each of its
commands, and each interface keeps its own session, settings and SWD clock included: a
halted core on one port is left alone while the others are attached, read or reset, and
each debugger's `--speed` applies to its own board.

Command handlers run one at a time, so a long one on one interface (a WAIT-retry loop, a
`DAP_SWJ_Pins` wait, a slow clock) delays the others for its length, at most 3 s.

## Per-port LEDs

A multiport board with a status LED can also have a chain of WS2812s (`port_leds`, on
GPIO 12 on the `multiport` spec), one LED per port in port order, nearest the probe
first. A port with an interface on it shows its state in the status LED's colors, and is
off while its polling is off and no host session is open on it; a port no interface is on
is off. The onboard LED sums them up: green while any port's LED is green, blinking on any
port's transfers, else red while any is red, else off.

Polling is set per port (`swdprobe poll off --port 2`) and stays with the port while no
interface is on it; it takes effect again once one is.
