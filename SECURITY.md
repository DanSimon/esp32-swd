# Security

## Supported versions

Only the latest release gets fixes.

## Reporting a vulnerability

Report it privately through GitHub:
[**Report a vulnerability**](https://github.com/DanSimon/esp32-swd/security/advisories/new)
on the repository's Security tab. Please don't open a public issue for it. This is a
hobby project, so there is no promised response time.

## Scope

A debug probe gives whoever can reach its USB port full control of the target, and the
probe can be rebooted into update mode and reflashed from that port too; both are by
design, not vulnerabilities. A memory-safety bug or a lockup in the firmware that USB
requests or a target's SWD answers can trigger is one, and so is such a bug in how
`swdprobe` handles what a device sends it.
