<!-- The wire format of the probe's vendor commands (DAP_Vendor0 to DAP_Vendor5) and its
DAP_Info string IDs. -->

# Vendor commands

esp32-swd adds six commands to CMSIS-DAP, in the range the specification reserves for
vendors, plus the standard string IDs in `DAP_Info`. They manage the probe itself and report
its current monitor. None of them touches the SWD wire, except that selecting a port changes
which board the wire reaches, and switching polling decides whether the background poll
reaches a port.

Hosts send them like any other CMSIS-DAP command, over the bulk endpoints (EP1 OUT, EP81 IN).
A `multiprobe` build has one CMSIS-DAP interface per port, interface *n* on EP *n*+1 OUT/IN,
and answers these on every interface, so a host can manage the probe through whichever one is
free. A response always starts with the command ID. Firmware that doesn't implement a command
answers `[id, 0xFF]`.

The [`swdprobe`](../tools/README.md) library wraps all of these.

## `DAP_Vendor0` (0x80): enter update mode

Reboots the probe into firmware-update mode, with its USB PHY switched to the chip's built-in
USB-Serial-JTAG device.

| Direction | Bytes |
|-----------|-------|
| Request   | `[0x80]` |
| Response  | `[0x80, 0x00]` |

The probe resets straight after replying, so the response may never reach the host. Treat the
command as having worked only when the update-mode device appears on the bus. That device is
`303a:1001`, and its serial is the same MAC as the probe's own serial, written with colons.

The selected port returns to 0 with the reboot. On a `multiprobe` build the reboot ends every
port's session, whichever interface sent it.

## `DAP_Vendor1` (0x81): port info

| Direction | Bytes |
|-----------|-------|
| Request   | `[0x81]` |
| Response  | `[0x81, 0x00, port_count, selected]` |

`selected` is the port the wire is on. On a `multiprobe` build that is always the asking
interface's own port, since each interface is fixed to one. A probe built without either
multiport mode reports a single port 0.

## `DAP_Vendor2` (0x82): port select

| Direction | Bytes |
|-----------|-------|
| Request   | `[0x82, port]` |
| Response  | `[0x82, status]` |

`status` is `0x00` for OK and `0xFF` for an invalid port, which leaves the selection alone.

Selecting a different port ends any active host session and forgets the target, since the
wire now goes to another board. Selecting the current port changes nothing.

Only lines mode switches ports. Every other build answers `0x00` for the one port the asking
interface has (its own port on a `multiprobe` build, port 0 otherwise) and `0xFF` for any other.

## `DAP_Vendor3` (0x83): probe status

| Direction | Bytes |
|-----------|-------|
| Request   | `[0x83]` |
| Response  | See below |

| Byte | Field    | Values |
|------|----------|--------|
| 0    | Command  | `0x83` |
| 1    | Status   | `0x00` OK |
| 2    | Layout   | Layout version, currently 2 |
| 3    | Features | Bit 0 polling on at boot (`poll`), bit 1 current monitor, bit 2 `neopixel`, bit 3 `multiport-lines`, bit 4 `multiprobe`, bit 5 per-port LEDs |
| 4    | Target   | 0 unknown, 1 absent, 2 present |
| 5–8  | DPIDR    | Little-endian, 0 unless the target is present |

New fields get appended, so hosts should ignore any bytes they don't know. The layout version
changes only for an incompatible layout.

The feature bits say how the firmware was built. Bit 0 means every port is polled from boot;
every build can poll, and `DAP_Vendor5` switches it per port. The current-monitor bit means a monitor is
compiled in, whose readings `DAP_Vendor4` reports; the chip itself may still be missing. Bit 3
means lines mode: several ports, one selected at a time, each on its own SWDIO pads, so a
deselected board stays wired up and powered, and a port may have no nRESET line
(`DAP_ResetTarget` then answers Execute = 0). Bit 4 means one CMSIS-DAP interface per port, each
fixed to its own board and usable at the same time as the others. A build sets at most one of
bits 3 and 4; with neither, it has a single port. Bit 5 means a multiport build drives a status
LED strip with one LED per port.

The target field reports what the background poll task last saw on the asking interface's
port:

- **Unknown**: polling is off for that port (`DAP_Vendor5`), no poll has finished since
  boot, the last port switch or polling was turned on, or a host session is open on that
  interface (`DAP_Connect` to `DAP_Disconnect`). Polling off and an open session both keep
  the poll task off the port.
- **Absent**: the last poll got no answer. This doesn't prove nothing is connected. The poll
  task selects only the multidrop parts it knows (the RP2040), so another multidrop part
  reads absent even while a debugger can attach to it.
- **Present**: the DP answered, and the DPIDR field is filled in.

Polls run every 100 ms, so a board that has just been selected takes at least that long to
read present.

## `DAP_Vendor4` (0x84): current reading

The current monitor's latest reading: the current into the target, the bus voltage and the
power, as the probe's INA219, INA226 or INA228 measured them.

| Direction | Bytes |
|-----------|-------|
| Request   | `[0x84]` |
| Response  | See below, 23 bytes |

| Byte  | Field        | Values |
|-------|--------------|--------|
| 0     | Command      | `0x84` |
| 1     | Status       | `0x00` OK, in every build |
| 2     | Monitor      | 0 none: the build has no current monitor. 1 not answering: built in, but its chip hasn't answered yet or has stopped. 2 reading: the fields below hold the latest reading |
| 3–6   | Sample count | `u32`, little-endian. Readings taken since boot; goes up by one with each, and wraps |
| 7–10  | Age          | `u32`, little-endian. Milliseconds since the latest reading was taken, saturating |
| 11–14 | Bus voltage  | IEEE 754 `f32`, little-endian, mV |
| 15–18 | Current      | `f32`, little-endian, mA, positive into the target |
| 19–22 | Power        | `f32`, little-endian, mW |

Unless the monitor is reading, the age and the three values are 0. The sample count keeps its
value (0 in a build with no monitor). A chip that stops answering reads as not answering at
once: the last reading is never reported as current.

The probe reads the chip about every 0.3 s. Two responses with the same sample count are the
same reading, so a host averaging several should count each sample once; the age shows a
monitor that has stopped updating. On an INA228 each reading is the chip's average over its
last ~0.1 s.

The command answers from the stored reading, so it touches neither the SWD wire nor the
monitor's I²C bus. A `multiprobe` build answers it on every interface with the same probe-wide
reading. New fields get appended, so hosts should ignore any bytes they don't know; an
incompatible change takes a new command ID. Firmware from before this command answers
`[0x84, 0xFF]`.

## `DAP_Vendor5` (0x85): polling

Turns the background poll off or on for one port or every port, and reports which ports are
polled.

| Direction | Bytes |
|-----------|-------|
| Request   | `[0x85, port, action]` |
| Response  | `[0x85, 0x00, polled]`, or `[0x85, 0xFF]` when refused |

- `port`: a port number, or `0xFF` for every port.
- `action`: 0 turns polling off, 1 turns it on, 2 changes nothing and only reports.
- `polled`: `u32`, little-endian. Bit *n* is set while port *n* is polled, after the change.
  No bit past the last port is ever set.

A port past the last, or an unknown action, is refused and changes nothing. A report on every
port (`[0x85, 0xFF, 0x02]`) is never refused, so a host that gets `[0x85, 0xFF]` to it has
firmware from before this command.

With polling off for a port, the probe drives that port's wire only for a host's own
commands, `DAP_Vendor3` reports its target as unknown, and its status LED is off except
while a host session is open on it. Once the response is sent, no poll of that port starts.
After polling is turned on, the target reads unknown until the next poll, at most 100 ms
later.

The setting belongs to the port. It outlasts host sessions, USB resets and lines-mode port
switches, and is not saved: every boot, update mode included, starts with every port polled
in a build with `poll` (`DAP_Vendor3` bit 0) and none polled without it.

The port is named in the request rather than taken from the asking interface: lines mode has
one interface for every port, and on a `multiprobe` build a port's own interface may be held
by a debugger. Any interface may switch any port.

## `DAP_Info` strings

Standard `DAP_Info` IDs that carry probe-specific values:

| ID     | Value |
|--------|-------|
| `0x01` | Vendor, `esp32-swd` |
| `0x02` | Product, `ESP32-S3 CMSIS-DAP` |
| `0x03` | Serial: the chip's base MAC as 12 uppercase hex digits, matching the USB descriptor |
| `0x09` | Firmware version, such as `0.3.0` |
