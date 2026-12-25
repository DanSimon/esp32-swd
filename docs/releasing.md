<!-- What a version number promises, and the steps from the version bump to a tagged,
source-only release. -->

# Releasing

What a version number promises, and the steps for making a release. Releases are tagged
source only: there are no prebuilt firmware images, and nothing is published to crates.io
or PyPI. Users build from the tag as [docs/building.md](building.md) describes.

## Versions

The repository has one version, shared by the three firmware crates (`[workspace.package]`
in `Cargo.toml`) and `swdprobe` (`tools/pyproject.toml`), and one tag per release,
`vX.Y.Z`. The firmware reports it in `DAP_Info` and `swdprobe info` shows it.

While the version is `0.x`:

- A **minor** bump (`0.3.0` → `0.4.0`) may break any of: the vendor-command wire format
  ([vendor-commands.md](vendor-commands.md)), the `swdprobe` library API and CLI, the
  feature names, or the board specs in `boards/` and the facts they're read by
  (`swd-probe/board.schema.yaml`).
- A **patch** bump (`0.3.0` → `0.3.1`) breaks none of them.

The version only moves in a release, so a build from `master` between releases reports
the last release's version.

`CHANGELOG.md` collects the changes a user would notice under `## [Unreleased]` as they
land; a release renames that section.

## Making a release

The steps run from a clean checkout of `master`, with the toolchain from
[building.md](building.md), [uv](https://github.com/astral-sh/uv) and an authenticated
[`gh`](https://cli.github.com). Set the new version first; the commands below use it:

```bash
V=0.4.0
git switch master && git pull --ff-only
git switch -c "release-$V"
```

### 1. Bump the version

Set `version` to the new version in `[workspace.package]` in `Cargo.toml` and in
`[project]` in `tools/pyproject.toml`, then refresh the four lock files, which record it:

```bash
. ~/export-esp.sh
cargo update -w
uv lock && (cd tools && uv lock) && (cd hwtests && uv lock)
```

### 2. Changelog

In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` (the new version
and today's date), and put a new, empty `## [Unreleased]` above it. At the bottom, point
the `[Unreleased]` link at the new tag and add one for the release:

```markdown
[Unreleased]: https://github.com/DanSimon/esp32-swd/compare/vX.Y.Z...HEAD
[X.Y.Z]: https://github.com/DanSimon/esp32-swd/releases/tag/vX.Y.Z
```

### 3. Checks

`scripts/check-version.sh` fails unless the two version files and the newest release in
the changelog agree, and prints the version:

```bash
test "$(scripts/check-version.sh)" = "$V"
```

Then run the checks in [CONTRIBUTING.md](../CONTRIBUTING.md#checks).

### 4. Hardware run

The [hardware-test suite](../hwtests/README.md) runs against whatever each probe is
flashed with, so build each rig's firmware from the release tree, flash its probe and run
the suite once every probe is on its build. The rigs are `single-port` and three
builds of one multiport board told apart by their interface count. Build each from the
board spec in `boards/` that matches its probe's wiring, as below:

| Rig | Build |
|-----|-------|
| `single-port` | `BOARDSPEC_BOARD=example-board` |
| `multiport-lines` | `BOARDSPEC_BOARD=multiport`, `ESP32_SWD_INTERFACES=1` |
| `matrix` | `BOARDSPEC_BOARD=multiport`, `ESP32_SWD_INTERFACES=2` |
| `multiprobe` | `BOARDSPEC_BOARD=multiport` (one interface per port) |

The spec must match the probe's wiring: a port with `nreset` whose nRESET pad isn't wired
to a pull-up fails the nRESET tests.

```bash
BOARDSPEC_BOARD=<spec> [ESP32_SWD_INTERFACES=<n>] cargo build --release
uv run swdprobe --serial <probe> bootloader      # prints the port
espflash flash --chip esp32s3 --port <port> target/xtensa-esp32s3-none-elf/release/swd-probe
uv run swdprobe list                             # every probe's MODE is `probe`
(cd hwtests && uv run pytest)
```

A probe left in update mode (`espflash reset --chip esp32s3 --port <port>` brings it back)
drops its rig from the run and fails the bootloader test on the others. A probe that
serves the multiport rigs runs them one after the other, reflashed in between, and ends
on the `multiprobe` build: with fewer interfaces than ports, a tool that takes port *n* to
be interface *n* reaches the wrong board (see [multiport.md](multiport.md#selectors)).
Every rig must pass. Then set the firmware version in
[targets.md](targets.md#whats-verified) to the new one, along with any change in what each
rig covers.

### 5. Pull request

The pull request's description says what ran on hardware, per rig: the build and the
pass, fail and skip counts. Write it to a file first, then:

```bash
git commit -am "Release $V"
git push -u origin "release-$V"
gh pr create --title "Release $V" --body-file <hardware results>
gh pr checks --watch
gh pr merge --squash --delete-branch
```

Merge only with CI green.

### 6. Tag

Tag the merge commit, from an up-to-date `master`:

```bash
git switch master && git pull --ff-only
test "$(scripts/check-version.sh)" = "$V"
git tag -a "v$V" -m "esp32-swd $V"
git push origin "v$V"
```

Push the tag by name, never with `--tags`.

### 7. GitHub release

The release notes are the version's changelog section, up to the next heading or the link
definitions at the end:

```bash
awk -v h="## [$V]" 'index($0, h) == 1 { p = 1; next } /^## |^\[[^]]*\]: / { p = 0 } p' CHANGELOG.md > notes.md
gh release create "v$V" --verify-tag --title "esp32-swd $V" --notes-file notes.md
rm notes.md
```

Attach no files: GitHub adds the source archives itself.
