<!-- Which targets, hosts and debuggers the probe has been run with, and on which firmware
and builds. -->

# Targets and hosts

The host drives everything target-specific, so any Cortex-M part with SWD that the
debugger supports should work. The probe's own chip-specific code is limited to what it
does without a host, such as finding an RP2040 between sessions. What doesn't work is in
[known-issues.md](known-issues.md).

## What's verified

| Target | single-port | `multiport-lines` | `matrix` | `multiprobe` |
|--------|-------------|-------------------|----------|--------------|
| nRF54L15 | earlier | tested | tested | tested |
| nRF52833 | tested | tested | tested | tested |
| nRF52840 | by hand | tested | tested | tested |
| nRF52810, nRF52832 | by hand | | | |
| RP2040 (SWD multidrop) | by hand | earlier | earlier | earlier |
| STM32G030 | earlier | tested | tested | tested |

The multiport columns are the hardware suite's rigs, builds of the `multiport` board with
one interface, two interfaces over four ports, and one interface per port
([multiport.md](multiport.md)).

- **tested:** the [hardware-test suite](../hwtests/README.md) passes on it, on firmware
  0.4.0. That covers attach, DP and memory reads, reset and **flash programming**: each
  run erases every board (the RP2040 only where the image goes), downloads a 4 KiB image
  with verify, and reads it back word for word.
- **earlier:** the suite passed on it on firmware 0.3.0, or for the RP2040 on a build
  between 0.3.0 and 0.4.0, and hasn't run on it since.
- **by hand:** checked manually with probe-rs on an earlier firmware (attach, flash, and for
  the RP2040 multidrop enumeration of both cores); not covered by the suite.
- The current monitor is tested with an INA228 only. nRESET handling is tested on a pad
  with a pull-up, not on a board's reset line. The single-port runs used a port without
  nRESET wired and a build with no nRESET pin, so probe-rs reset the boards over SWD and
  the nRESET tests skipped.

## Hosts

- **Linux:** developed and tested on.
- **macOS:** should work, untested.
- **Windows:** not supported. CMSIS-DAP v2 needs a WinUSB descriptor the firmware doesn't
  have.

## Debuggers

probe-rs is what everything is tested with. OpenOCD and pyOCD speak the same protocol but
are untested.
