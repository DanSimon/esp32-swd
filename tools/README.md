# swdprobe

Host-side Python library and CLI for managing [esp32-swd](https://github.com/DanSimon/esp32-swd/blob/master/README.md) probes from scripts and
tests: find them, read their status and current monitor, switch target ports and background
polling, and reboot them into update mode.

It never touches the target. Debugging and flashing stay with probe-rs, and `swdprobe` gets the
probe ready and out of the way. Each call claims one of the probe's USB interfaces and releases it,
so probe-rs can run straight after.

## Setup

Runs on Linux, which it is tested on, and should run on macOS, which is untested. Windows isn't
supported (neither is the probe there). Requires Python 3.12 or later and
[libusb](https://libusb.info/). Inside this repo, run it with
[uv](https://github.com/astral-sh/uv), which uses the repo's Python 3.14 and downloads it if
needed:

```bash
uv run swdprobe list
```

From another project, depend on it through git:

```toml
[tool.uv.sources]
swdprobe = { git = "https://github.com/DanSimon/esp32-swd.git", subdirectory = "tools" }
```

On Linux, install the udev rule so you can open the probe without root:

```bash
sudo cp tools/70-esp32-swd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

It grants access to users in the `plugdev` group and to whoever is logged in at the machine.
Replug the probe afterwards. A missing rule shows up as a `ProbeAccessDenied` error.

The probe uses `1209:0001`, pid.codes' shared test PID: it is for private testing only and
is not unique, so the rule also matches any other test device using it, and `swdprobe` tells
probes apart by their manufacturer string. It must not be used on a device that is given
away or sold.

## Library

Flash the board on port 2:

```python
import os
import subprocess

from swdprobe import find_probe

probe = find_probe()  # the only probe, or find_probe(serial=...) / $SWDPROBE_SERIAL

with probe.use_port(2) as selector:  # port 2 is ready, and kept for the block
    subprocess.run(
        ["probe-rs", "download", "--chip", chip, elf],
        env=os.environ | {"PROBE_RS_PROBE": selector},
        check=True,
    )
```

`PROBE_RS_PROBE` does the same as passing `--probe` to every probe-rs call. The same code works
on every build: `use_port` routes a CMSIS-DAP interface to the port, keeps it there for the
block and yields that interface's selector. With a single interface it selects the port; with
several it takes the interface already on the port, or moves a free one there. A selector names
an interface, not a board, so use it only inside the block (see
[docs/multiport.md](https://github.com/DanSimon/esp32-swd/blob/master/docs/multiport.md#selectors)).

```python
list_probes()                # probes in CMSIS-DAP mode, even with a debugger attached
list_update_devices()        # USB-Serial-JTAG devices, which may not be probes
find_probe(serial=None)      # raises ProbeNotFound or AmbiguousProbe

probe.serial                 # "F412FAE043A8"
probe.usb_path               # "6-2.1"
probe.interfaces             # CMSIS-DAP interfaces, each routed to one port
probe.multi_interface        # True with more than one
probe.selector               # "1209:0001:F412FAE043A8", for probe-rs (interface 0's with several)
probe.interface_selector(1)  # "1209:0001-1:F412FAE043A8" with several, else probe.selector
probe.port_selector(2)       # the selector of the interface on port 2 now; NotRouted if none is

probe.status(port=None)      # firmware version, features, ports, routes, the target on a port
probe.ports()                # PortInfo(count, selected, interfaces, interface, routes)
probe.routes()               # (0, 3): interface 0 on port 0, interface 1 on port 3
probe.select_port(2, interface=0)  # PortHeld if another interface is on port 2
probe.use_port(2, timeout=60)  # context manager, yields the selector for port 2
probe.wait_for_target(port=None)  # waits for a board to answer, returns its DPIDR
probe.polling()              # [True, False, ...]: whether each port is polled
probe.set_polling(False, port=None)  # one port, or every port; returns polling() after
probe.enter_bootloader()     # returns an UpdateDevice, with the tty for espflash
probe.current()              # the current monitor's latest CurrentReading
probe.sample_current(samples=20, interval=0.0, timeout=3.0)  # CurrentStats over 20 readings
```

`status` and `wait_for_target` take the port to ask about, and ask through the interface on
it; a port no interface is on raises `NotRouted` (a kind of `InvalidPort`), since nothing knows
its target. `status()` asks any free interface, and `wait_for_target()` means interface 0's
port.

`select_port(port, interface=0)` moves an interface, ending its debug session; the port it
already has changes nothing. It raises `PortHeld`, naming the interface on the port
(`holder`), when another one is, and `NoPortSwitching` on a probe with one interface per port,
where nothing moves and each port's selector is fixed.

`Status.target` is `PRESENT`, `ABSENT` or `UNKNOWN`, as described under
[`DAP_Vendor3`](https://github.com/DanSimon/esp32-swd/blob/master/docs/vendor-commands.md#dap_vendor3-0x83-probe-status). `ABSENT` doesn't prove
nothing is connected: the probe sees only the multidrop targets it knows (the RP2040) on its
own, so skip `wait_for_target` for others.

### Polling

Between host sessions the probe polls each port for a target every 100 ms: that is what
`Status.target` and the status LED report. `set_polling(False, port)` turns it off for one port,
or for every port with `port=None`; the probe then leaves that port's wire alone, its target reads
`UNKNOWN`, and its LED is off except during a host session. `Status.polling` says whether the
port asked about is polled, and `Status.poll` whether the build polls from boot. The setting isn't
saved: every boot starts from the build's default. `wait_for_target` raises `TargetNotFound` at
once on a port with polling off.

Both calls go through any free interface and take no lock, so they work while a debugger holds a
port. `set_polling` raises `InvalidPort` past the last port. On firmware from before the command
they raise `FirmwareTooOld`, and `status` takes polling to be on exactly when the build has `poll`.

The build bits say which kind of probe it is: `Status.port_switching` means it has more ports
than interfaces, so an interface can move, and `Status.multi_interface` that it has more than
one interface; with neither, it has one port. `Status.interfaces` and `Status.routes` give the
interface count and each interface's port. `Status.multiport_lines` and `Status.multiprobe`,
and `Probe.multiprobe`, are deprecated aliases of `port_switching` and `multi_interface`, kept
for one release. `Status.port_leds` means it has a status LED per port.

Every error derives from `SwdProbeError`.

### Current monitor

A probe built with a current monitor (`Status.current_monitor`) reads the current into the
target, the bus voltage and the power about every 0.3 s, and reports the latest reading over
[`DAP_Vendor4`](https://github.com/DanSimon/esp32-swd/blob/master/docs/vendor-commands.md#dap_vendor4-0x84-current-reading).

`current()` returns one `CurrentReading`: its `monitor` (`MonitorState.OK`, `ABSENT` when the
monitor's chip isn't answering, `NONE` when the build has no monitor), the probe's `sample`
count, its `age_ms`, and `current_ma`, `bus_voltage_mv` and `power_mw`, which are None unless the
monitor is `OK`. It never raises for a missing monitor.

`sample_current(samples, interval, timeout)` is for comparisons: it takes `samples` distinct
readings (a `sample` count it hasn't seen yet), each at least `interval` seconds after the one
before, and returns a `CurrentStats` with the readings, the time they took and a `Summary` (mean,
min, max, sample standard deviation) of each quantity. It raises `NoCurrentMonitor` when there is
no reading, at the start or partway through (`built_in` tells the two cases apart), and
`ProbeTimeout` when the probe takes no new reading within `timeout` seconds. The first reading may
be up to 0.3 s old, so wait that long after changing what the target does.

Both claim the interface only for each read. On a single-interface probe they can't read while a
debugger holds it (`ProbeBusy`): halt or detach, release the interface, then read. A probe with
several interfaces answers on any free one, with the same probe-wide reading.

### Sharing a probe

Where an interface can move, a second process could move it between your select and your
`probe-rs` call, and you'd flash the wrong board. To prevent that, the library keeps advisory
locks in `$XDG_RUNTIME_DIR/swdprobe/`: one per probe on a single-interface probe; with several
interfaces, one per interface and one per port:

- `use_port` holds the probe's lock for its block, or with several interfaces the port's lock
  and the lock of the interface on it, so other ports and interfaces stay free. Moving an
  interface also takes, for the move, the lock of the port it leaves, so a holder of that port
  keeps its board. It waits up to `timeout` seconds, and raises `PortInUse` if the port, or
  every interface that could reach it, stays taken
- `select_port` takes the same locks briefly, and `enter_bootloader` takes every lock, since
  the reboot ends every session; both raise `PortInUse` if a lock is held
- `status`, `ports`, `routes`, `polling`, `set_polling`, `wait_for_target`, `current`,
  `sample_current` and `list_probes` don't need one

The locks are taken without blocking and retried, so no order of taking them can deadlock. They
only protect callers that use them. A bare `probe-rs` run or a press of the port button still
gets through. A call that needs a USB interface while something else holds it, such as a running
probe-rs, raises `ProbeBusy`; with several interfaces that's only when it needs a particular
port's interface, or every interface is held.

## CLI

```bash
swdprobe list [--json]      # both modes, with each probe's interface count
swdprobe info [--json]      # firmware, features, ports, routes, polling, targets
swdprobe poll [on|off] [--port N] [--json]  # which ports are polled; switch every port, or one
swdprobe select PORT [--interface N]  # moves interface N (0) there, dropping its debug session
swdprobe current [--samples N] [--interval S] [--json]  # current monitor, averaged over N
swdprobe bootloader         # prints the serial port to pass to espflash
```

With several probes plugged in, pick one with `swdprobe --serial F412FAE043A8 ...` or
`$SWDPROBE_SERIAL`. Failures exit non-zero with a one-line message.

```console
$ swdprobe info
serial    F412FAE043A8
firmware  0.3.0
features  poll, neopixel, current-monitor
ports     3 (port 2 selected)
polling   on
target    present, DPIDR 0x2BA01477
probe-rs  1209:0001:F412FAE043A8
```

A probe with several interfaces lists the routes, then each interface's selector, port and
target instead, or `in use` while another client such as probe-rs holds that interface. Its JSON
has a `ports` list, one entry per interface (`interface`, `port`, `selector`, `in_use`, `target`,
`dpidr`), in place of the top-level `selected_port`, `target` and `dpidr`. Both have `interfaces`,
`routes`, and a `polling` list, one entry per port.

```console
$ swdprobe info
serial       F412FAE043A8
firmware     0.3.0
features     poll, port-switching, multi-interface, neopixel, port-leds
ports        4
interfaces   2 (0 → port 0, 1 → port 3)
polling      on for ports 0, 1, 2, off for port 3
interface 0  1209:0001-0:F412FAE043A8  port 0: present, DPIDR 0x2BA01477
interface 1  1209:0001-1:F412FAE043A8  port 3: unknown (polling off)
```

The `features` line names the `DAP_Vendor3` bits: `port-switching` with more ports than
interfaces, `multi-interface` with more than one interface.

`poll` prints one line per port, such as `port 3  off`, or with `--json` a list of booleans. With
`on` or `off` it switches every port, or the one `--port` names, and prints the result:

```bash
swdprobe poll off --port 3  # leave port 3's board alone between sessions
swdprobe poll on            # poll every port again
```

`current` prints the mean current first, with its spread when it averages several readings:

```console
$ swdprobe current --samples 20
current      2.9893 mA  (min 2.9828, max 2.9953, sd 0.0030)
bus voltage  3313.5 mV
power        9.904 mW
samples      20 over 6.6 s
```

Its `--json` has the same shape for any N: `monitor` (`"ok"`), `samples`, `duration_s`, a
`{mean, min, max, stddev}` object for each of `current_ma`, `bus_voltage_mv` and `power_mw`, and
the `readings` (`sample`, `age_ms` and the three values). A probe with no reading prints one line
on stderr and exits with status 1; with `--json`, stdout also gets `{"monitor": "none"}` (no
monitor in the build) or `{"monitor": "absent"}` (its chip isn't answering).

Update a probe's firmware without touching the board:

```bash
swdprobe bootloader
espflash flash --chip esp32s3 --port /dev/ttyACM0 target/xtensa-esp32s3-none-elf/release/esp32-swd-bin
```

`espflash reset --chip esp32s3 --port /dev/ttyACM0` returns to CMSIS-DAP mode without flashing.

## Development

```bash
cd tools
uv run pytest
```

The unit tests need no hardware. Tests against a real probe are in [`hwtests/`](https://github.com/DanSimon/esp32-swd/blob/master/hwtests/README.md).
