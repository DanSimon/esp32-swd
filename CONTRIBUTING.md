<!-- How to contribute to esp32-swd: setup, the checks CI runs, what a change updates, the
     code conventions, hardware, and the commit, pull request and license rules. -->

# Contributing

Issues and pull requests are welcome: bug reports, fixes and support for more targets
alike. To report a security issue, don't open an issue: see [SECURITY.md](SECURITY.md).

## Setup

You need:

- The esp Rust toolchain that `rust-toolchain.toml` pins, installed with `espup` (about
  1.7 GB): [docs/building.md](docs/building.md#toolchain) has the commands. Each shell
  that builds the firmware first runs `. ~/export-esp.sh`.
- [uv](https://docs.astral.sh/uv/), for the Python tooling (`swdprobe`, ruff, mypy,
  pre-commit), run from the repo root. Running `swdprobe` also needs
  [libusb](https://libusb.info/); the checks below don't.

Then:

```bash
git clone https://github.com/DanSimon/esp32-swd
cd esp32-swd
. ~/export-esp.sh
cargo build --release
```

[docs/architecture.md](docs/architecture.md) is the map of the code. Read
[docs/swd-driver.md](docs/swd-driver.md) before changing the SWD driver: its burst lengths
are measured, not derived, and look wrong if you only read the code.

## Checks

Install the pre-commit hooks once per clone:

```bash
uv run pre-commit install
```

Each commit then runs the fast checks: `cargo fmt`, and ruff, ruff format and mypy on the
Python.

CI runs these on every pull request; run them before you open one:

```bash
. ~/export-esp.sh
cargo fmt --all --check
scripts/clippy-features.sh
scripts/bad-specs.sh
scripts/rustdoc-features.sh
cargo rustc --release --locked -p swd-probe --bin swd-probe -- -D warnings -D linker-messages
cargo deny --locked check
scripts/check-version.sh
uv run --locked ruff check
uv run --locked ruff format --check tools/swdprobe tools/tests hwtests
uv run --locked mypy
(cd hwtests && uv run --locked mypy)
(cd tools && uv run --locked --python 3.12 pytest)
(cd tools && uv run --locked --python 3.14 pytest)
cargo +esp-1.88.0.0 build --release --locked -p swd-probe
```

Two of them need more than the setup:

- `cargo deny` is installed with `cargo install --locked cargo-deny@^0.22`, the version CI
  uses.
- The last line is the build on the minimum supported toolchain, the oldest esp release
  matching `rust-version` in `Cargo.toml`. Install it alongside the pinned one, with its
  own export file so `~/export-esp.sh` keeps pointing at the pinned release:

  ```bash
  espup install --targets esp32s3 --toolchain-version 1.88.0.0 --name esp-1.88.0.0 \
      --export-file ~/export-esp-1.88.sh
  ```

uv downloads Python 3.12 itself. [docs/building.md](docs/building.md#checks-and-ci) says
what each check covers.

## What a change updates

- A change a user would notice adds a line under `## [Unreleased]` in
  [CHANGELOG.md](CHANGELOG.md).
- The `docs/` page the change affects, in the same pull request. The README is a summary
  and a quickstart; detail goes in `docs/`, one page per subject.
- A new feature adds its row to `scripts/feature-combos.sh` and to the feature table in
  [docs/building.md](docs/building.md#feature-flags). A new board spec in `boards/` adds
  its row to `scripts/feature-combos.sh` and to the table in
  [boards/README.md](boards/README.md); a new fact goes in `swd-probe/board.schema.yaml` and
  that README's fact table.

## Conventions

- Every board spec builds warning-free with every feature. There are no blanket
  `#![allow(dead_code)]` attributes, so an unused item is a real signal.
- Chip-specific code is fine where a target needs it, kept to the smallest piece that does
  the job: a TARGETSEL the poll tries, a boot block the hardware tests write. The CMSIS-DAP
  command handlers stay one implementation for every target.

### Comments

Comments say what the code guarantees and why, to a reader who has only the code.

- Each source file opens with a one- or two-sentence summary (`//!` in Rust). Each public
  item's doc comment gives its contract, what it returns, guarantees or raises.
- Explain a mechanism once, at the code that has the constraint or in `docs/`, and point
  to it from everywhere else.
- State the constraint, not how the code got there: no debugging stories, rejected
  alternatives or words like "currently" and "the bug"; those go in the commit message.

## Hardware

The unit tests and CI check the builds, the lints and `swdprobe` on the host, not the
probe on a board. The hardware tests in [hwtests/](hwtests/README.md) run the probe
against live target boards; they don't run in CI, they erase every target board they run
on, and their README says what they need.

A pull request that changes the probe's behavior on hardware says what it ran on: the
probe build, the targets, and what was done with them (probe-rs attach, flash, the vendor
commands). Otherwise it says it is untested on hardware.

## Commits and pull requests

Commit messages and pull requests describe the change in the project's own terms. Don't
reference private trackers or documents. Keep each pull request to one change, with a
message that says what it does and why.

## License

Licensed under either of [Apache License, Version 2.0](LICENSE-APACHE) or
[MIT license](LICENSE-MIT) at your option.

Unless you explicitly state otherwise, any contribution intentionally submitted for
inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed
as above, without any additional terms or conditions.
