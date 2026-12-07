# esp32-swd hardware tests

> **This suite erases and reflashes every target board on the probe's ports.** Whatever was
> on them is lost.
>
> It needs [pytest-hwi](https://github.com/DanSimon/embedded-tools/tree/master/pytest-hwi)
> and its [probectl](https://github.com/DanSimon/embedded-tools/tree/master/probectl) bench
> inventory. The rest of the repo builds and tests without them.

A [pytest-hwi](https://github.com/DanSimon/embedded-tools/tree/master/pytest-hwi) suite that
tests the esp32-swd probe firmware, not the boards wired to it, against live probes. It runs
against whatever firmware is on each probe: it doesn't build or flash the probe, so flash
each probe with its build from the tree under test first. This directory is a uv project of
its own (`pyproject.toml` holds the pytest and probectl settings), since only it needs
pytest-hwi and probectl, which come from the
[embedded-tools](https://github.com/DanSimon/embedded-tools) repository, not PyPI.

## Running

```bash
cd hwtests
uv run pytest --hwi-rigs '?'    # list the rigs and the build each probe runs
uv run pytest                   # complete run → .git/pytest-hwi/<commit>.json
uv run hwi publish              # commit statuses hwi, hwi/<rig> on HEAD (informational)
uv run pytest -m reads -k dpidr # narrowed runs work too, but aren't recorded
```

The tests need `probe-rs` on `PATH`, and `espflash` for the `slow` tests.

### Clock sweep

`test_clock_sweep.py` finds how fast the SWD clock can go on each board, and skips unless
the run asks for it. It takes a few minutes per rig, and prints its results rather than
writing them anywhere:

```bash
uv run pytest --clock-sweep -rP              # a complete run, sweep included
uv run pytest --clock-sweep -rP -k clock_sweep  # the sweep alone (not recorded)
```

### Testbins

`test_testbins.py` runs each program in [`testbins/`](../testbins) on its boards and checks
its RTT log, and skips unless the run asks for it. It needs `cargo` and `rustup` (which
installs each program's target on its first build), and adds about 45 s per rig:

```bash
uv run pytest --testbins            # a complete run, testbins included
uv run pytest --testbins -m testbins  # the testbins alone (not recorded)
```

### Probes and rigs

- The hardware comes from the machine's probectl bench inventory
  (`[tool.probectl] project = "esp32-swd"`). The tests only use probes labeled
  `esp32-swd=dut`, and never one marked manual. `probectl probe list` shows the probes,
  their labels and the board on each port; after moving boards, `probectl scan` brings the
  inventory up to date.
- Rigs are probe **builds**: `single-port`, and three shapes of the `multiport` build (see
  [docs/multiport.md](../docs/multiport.md)): `multiport-lines` (one CMSIS-DAP interface),
  `multiprobe` (one interface per port) and `matrix` (several interfaces, more ports). Each
  is one `dut` probe running that build plus every board on its ports. A rig finds its
  probe by asking each `dut` probe on USB for its `DAP_Vendor3` port-mode bits (bit 3 alone
  `multiport-lines`, bit 4 alone `multiprobe`, both `matrix`, neither `single-port`), so
  several `dut` probes, one per build, can be plugged in at once; two on the same build is
  an error.
- A rig only considers probes whose inventory port count fits its build: one port for
  `single-port`, more for the others, so it never leases a probe wired for another build.
  The three `multiport` shapes share one wiring, so one probe serves any of them, by the
  interface count it's built with (`ESP32_SWD_INTERFACES`): 1, the port count, or in
  between.
- A probe someone else holds a lease on isn't asked. If that leaves a rig with no probe
  known to run its build, the rig leases the probes of its port count it couldn't ask and
  picks among them once it holds them. `--hwi-rigs '?'` shows the build each `dut` probe
  runs.
- The session leases the whole probe (every port), so no other suite or `probectl run`
  can use its boards meanwhile, and a run that finds it held stops at once, naming the
  holder (`--hwi-wait` waits instead). `probectl status` shows the leases.
- With no `HWI_RIGS`, the rigs whose build no `dut` probe runs are deselected; a machine
  with no inventory deselects them all.

### Boards

- Every port of the probe needs a board, and the probe's port count in the inventory must
  match the build's. The first test on a rig reads each port's DPIDR and errors, naming
  the port, if a board doesn't answer, reads a DPIDR other than the inventory's (a board
  without one in the inventory is taken as read), or has a device ID other than the
  inventory's (read through probe-rs). An ID a closed debug port hides is checked after the
  erase; one that still can't be read only warns.
- Where a board's main flash starts comes from probe-rs's memory map for its chip
  (`probe-rs chip info`): the first NVM region that holds 4 KiB, which is `0x0` on the
  nRFs and `0x08000000` on the STM32G0. The suite's image goes there and the tests read
  code there, except on a chip that needs a boot block first (`chips.py`): on the RP2040
  the image goes at `0x10000400`, behind a 256-byte stage-2 boot block at `0x10000000`
  that sets up plain 03h-read XIP and jumps to it. A chip probe-rs doesn't know, or whose
  image wouldn't start on a 1 KiB boundary, errors at the rig check.
- `dap.py` selects a multidrop board's DP before anything else: it wakes the bus and tries
  each TARGETSEL in `MULTIDROP_TARGETS` (the RP2040's core 0), and only then a plain
  JTAG-to-SWD switch. After a line reset alone, an RP2040's writes can reach its Rescue DP,
  where a power-up request holds the chip in reset.
- `S_HALT` can follow a halt request by a few DHCSR reads (on the nRF54L15's Cortex-M33,
  for one), so `Dap.halt` polls for it.
- The RAM word the tests overwrite is `0x20000000` on every board (`DEFAULT_RAM` in
  `rigs.py`).

### Polling

- The tests expect every port polled, so a rig turns polling on for every port before its
  first test and again after each one, whatever the build's default.
- It notes which ports were polled before it changed anything, and puts that back when the
  session releases the probe, even after a test rebooted it. A probe gone from USB by then
  keeps what it has, with a warning.

## Known state

`known_state.py`: the first test on a rig then puts every board in the same state,
whatever was left on it: fully erased (the RP2040 only where the image goes, see
`chips.py`), no watchdog running, and the core idling in the
suite's own 4 KiB image at the start of its flash (a vector table, a `b .` loop and a
pattern with a different value in each word, built in Python).

- Each board is erased, left `WATCHDOG_OUTLAST_S` (12 s, one wait for all ports) for a
  leftover watchdog to fire, since one outlives the erase and can close the debug port,
  then erased again, flashed and reset, and checked over raw `dap.py`.
- That costs about 12 s, plus two erases and a download per board, in every session,
  narrowed runs included.
- A watchdog with a period over 12 s isn't waited out; only a reset line or power control
  could stop it.
- It works on ports with or without nRESET wired: probe-rs's erase and reset send neither
  `DAP_ResetTarget` nor `DAP_SWJ_Pins`, so a chip whose debug port a pin reset would close
  (erased UICR) is safe.
- Nothing up to and including the first erase is retried, so a board whose application
  goes silent on SWD after a detach can fail it, and every test on the rig then errors
  (see [docs/known-issues.md](../docs/known-issues.md#targets)). Later tests meet only the
  suite's image, which never sleeps.

## Checks

- `uv run mypy`, from this directory, type-checks the suite. Ruff runs from the repo root,
  with the rest of the Python (see [CONTRIBUTING.md](../CONTRIBUTING.md#checks)).
- pre-commit runs both on each commit that touches `hwtests/`. Its mypy hook syncs this
  project first, fetching pytest-hwi and probectl from GitHub.

## Layout

Tests loop over the probe's ports, and compare probe-rs reads with `dap.py` reads at the
same address. Chip-specific code is limited to what a board needs before it can be tested
at all.

- **Fixtures** (`conftest.py`): `probe` (every build), `selecting_probe` (single-port,
  `multiport-lines`: one interface), `multiport_probe` (every `multiport` shape),
  `switching_probe` (`multiport-lines`, `matrix`: an interface moves between ports),
  `multi_interface_probe` (`multiprobe`, `matrix`), `multiprobe_probe` and `matrix_probe`.
  Each gives a `Bench` (`rigs.py`): the probe's serial, `swdprobe` client, ports, a raw
  `dap(port)` session and `probe_rs(..., port=)`. Those reach a port the same way on every
  build: with one interface they select it, and with several they hold it with `use_port`,
  which takes the interface routed there or moves a free one to it. `Bench.routes()`,
  `routed()` and `reachable(interface)` give the routes, the ports an interface is on, and
  the ports one interface can move to. Every test starts with interface n on port n, as
  the probe boots, and every port polled. `Bench.current(samples=N)` averages
  current-monitor readings.
- **`dap.py`**: a minimal CMSIS-DAP v2 host over pyusb, opened by serial and interface
  (`iface=`). The raw tests use it rather than probe-rs so every
  ACK is counted with no host-side retries hiding it. It sends each request as one bulk
  transfer of its exact length, as probe-rs does, and reads responses one 512-byte packet
  at a time (see [USB framing](../docs/cmsis-dap.md#usb-framing)).
- **`chips.py`**: what a chip needs before the suite can test it: the boot block ahead of
  the image (the RP2040's stage 2, with its CRC), and so where the image starts.
- **`test_protocol.py`**: how the probe answers requests CMSIS-DAP pins down. `DAP_Transfer`
  requests with value match, match mask or timestamp end in a protocol error and never
  reach the target (a value-match read whose match bytes would write RAM if run leaves it
  alone); every command cut one byte short gets its smallest valid answer and the probe
  stays in step; a session's `DAP_SWD_Configure` doesn't outlive it (the poll task keeps
  finding the target); `DAP_SWJ_Pins` doesn't wait on pins it doesn't drive; a block write
  completes before the probe answers, and a faulting AP write (an unprivileged write to
  CPUID) reports FAULT on its own request; a 512-byte response ends without a ZLP.
- **`test_nreset.py`** (marker `nreset`): nRESET is released by `DAP_Disconnect`, a USB
  port reset, `DAP_Connect` and a move to another port and back, held through probe-rs's attach
  commands after `DAP_Connect`, and read back by `DAP_SWJ_Pins`. It needs a port with an
  nRESET pad with a pull-up (the board's or a resistor), and skips ports whose
  `DAP_ResetTarget` answers Execute = 0, as every port of the default multiport table does.
  It replays probe-rs's connect-under-reset commands rather than running probe-rs, which
  waits for the core to halt on a reset vector catch: that needs nRESET wired to the board.
  To run it, give a port with a pull-up on a spare pad `nreset: Some(<pad>)` in a local
  build and run `-m nreset`; the rest of the suite expects Execute = 1 to reset a real
  board.
- **`test_reads.py`**: on each port, DP and memory reads (single and block), request
  lengths across USB packet boundaries, short sessions racing the poll task, and
  `probe-rs read`; plus SET_CONFIGURATION re-sent mid-session. Each counts failures by port
  and kind and fails on any.
- **`test_polling.py`** (marker `polling`): the polling switch, `DAP_Vendor5`. Off and on
  change only their port's bit and the every-port value changes them all; a port past the
  last and an unknown action are refused and change nothing; with several interfaces a
  port is switched through another port's interface while its own is held. With polling
  off a port's target reads unknown at once and stays so (ports on other interfaces still
  read present), and reads present again once it's on. The wire is left alone: a DP locked out
  by a bad-parity request is still silent a second after `DAP_Disconnect` with polling off,
  and answers with it on, the poll task's line reset having reached it (on boards whose DP
  locks out, the nRF54L15s; it skips when none does). The setting outlasts an attach, a
  block read, `DAP_Disconnect`, a USB port reset and a move to another port and back.
- **`test_status.py`**: the serial, firmware version and `DAP_Vendor3` (its build bits
  match the rig, including the per-port LED bit), raw through `dap.py`, and that each board
  is in the known state; with several interfaces, that each interface's session and
  target are its own.
- **`test_ports.py`**: the port commands (on `multiprobe`, that every other port is held by
  its own interface), that each port reaches its own board, and that `probe-rs reset`
  resets each board (seen through an NVIC priority mark, since probe-rs clears
  `S_RESET_ST` itself), even on a port without nRESET. Where an interface moves between
  ports (through interface 0, over the ports the others aren't on): no board it left
  answers alongside the one it's on, a halted board with a RAM marker survives traffic on
  the other ports, and `DAP_ResetTarget` on one port never un-halts another.
- **`test_routes.py`**: `DAP_Vendor1`'s interface count, asking interface and routes,
  through every interface on every build. On `matrix`: `DAP_Vendor2` moves only the asking
  interface; a port another interface is on is refused with `0x01`, and no route changes; a
  move ends the moving interface's session (its clock back to the default, the poll finding
  the new board, its nRESET released) while a halted board on another interface keeps its
  session, halt and RAM marker; a board no interface is on keeps its halt and marker through
  a burst on the others; a moved interface's target reads unknown, then present.
- **`test_concurrency.py`** (`multiprobe`, `matrix`): several ports in use at once, over
  the ports an interface is routed to (on `matrix` the rest sit it out). Interleaved and
  parallel `dap.py` reads, parallel probe-rs runs, a held halted session that outlives
  other ports' traffic and probe-rs attaches, a JTAG-to-SWD sequence split around other
  ports' traffic, which shows no piece was dropped or misrouted (on each board whose DP
  locks out after a bad-parity request, as the nRF54L15's does; it skips when none does),
  a DPIDR request header split the same way and its ACK captured with `DAP_SWD_Sequence`,
  which shows no clock edge leaked onto an off-wire port, `DAP_ResetTarget` and
  `probe-rs reset` staying on their own board, and SET_CONFIGURATION with every interface's
  toggles at mixed parities.
- **`test_clock.py`** (marker `clock`): `DAP_SWJ_Clock`. 0 Hz answers `DAP_ERROR`; the
  clock on the wire is the one asked for, timed through 256-bit `DAP_SWJ_Sequence`s (at
  100 kHz each takes at least its 2.56 ms of wire time, at 4 MHz well under that); DPIDR
  and a RAM word read right at 100 kHz, 1 MHz and 2 MHz on every port; `DAP_Disconnect`
  puts the default clock back; and with several interfaces, a port at 100 kHz stays slow
  through traffic on other interfaces' ports at 4 MHz.
- **`test_clock_sweep.py`** (marker `clock`, only with `--clock-sweep`): on each port, at
  speeds from 100 kHz up to 80 MHz, 1000 DPIDR reads, 1024 random words written to RAM
  and read back, and 64 KiB read from flash, timed; a speed fails at its first error, and
  a board stops going up after two failures in a row. Then
  `probe-rs download` of the suite's image is timed at 1 MHz, 2 MHz and the fastest speed
  passed. It fails only if 2 MHz, the default, fails.
- **`test_current.py`**: `DAP_Vendor4` on every build (no monitor exactly when
  `DAP_Vendor3` bit 1 is clear); on a probe whose monitor is reading (a build with an INA
  chip feature), that readings are fresh and plausible and that port 0's board draws a
  different current halted than running (`C_DEBUGEN` set for both). Its 0.1 mA margin is
  about half the gap on an nRF54L15 board: 2.989 mA running, 2.792 mA halted, each with a
  standard deviation under 0.005 mA over 20 readings.
- **`test_client.py`**: `swdprobe` against the real probe (per-port status and selectors
  with several interfaces, `NotRouted`, `PortHeld` and `use_port` moving an interface on
  `matrix`, the `Status` fields and their deprecated aliases, `polling()` and
  `set_polling()`, `wait_for_target` failing at once on a port with polling off,
  `swdprobe current --json`), including a bootloader round trip (marker `slow`, needs
  `espflash`) after which interface n is on port n again and every port is polled exactly
  when `DAP_Vendor3` bit 0 says the build polls from boot.
- **`test_testbins.py`** (marker `testbins`, only with `--testbins`): each port whose chip a program in
  [`testbins/`](../testbins) targets gets that program, built with `cargo build --release`
  (once a session), downloaded and reset; `probe-rs attach` then has to show its RTT boot
  line and the LED going on and off within 30 s. The boards are put back in the known state
  afterwards, which costs another `WATCHDOG_OUTLAST_S` wait.
- **Markers:** `reads`, `usb`, `ports`, `status`, `polling`, `protocol`, `clock`, `nreset`,
  `client`, `current`, `concurrency`, `probe_rs`, `testbins`, `slow`.

## LED check

The LEDs can't be read over USB, so `led_check.py` walks a probe through them by eye:

```bash
cd hwtests
uv run --no-project --with-editable ../tools --with pyusb python led_check.py [--serial S]
```

- It needs only `dap.py` and `swdprobe`, not pytest-hwi or probectl, so it runs on any
  machine with `uv`. pytest doesn't collect it, and it takes no lease: on a bench machine,
  hold the probe with `probectl run` while it runs.
- It uses one port with a board: the one interface's, on a build with one; else the first
  port an interface is routed to whose target reads present. A port no interface is routed
  to should keep its LED off throughout. The states: polling on everywhere; off on that port; off everywhere
  (left out on a one-port probe); a session open on that port; DPIDR reads running on it;
  the session closed; polling on everywhere again.
- In each state it first checks what the probe reports (the polled ports from
  `DAP_Vendor5`, and the port's target from `DAP_Vendor3`), then prints what each LED
  should show and asks `y/n`. A build without a per-port strip (`DAP_Vendor3` bit 5 clear)
  gets asked about the onboard LED only.
- It prints `PASS` or `FAIL` per state, then `PASS (n/n)` or `FAIL (k of n)`, exits 0 only
  if every state passed, and puts polling back as it found it however it ends.
