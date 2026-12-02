#!/usr/bin/env bash
# Checks that the firmware's workspace version, swdprobe's version and the newest release in
# CHANGELOG.md agree, and prints that version; CI runs this, and the release procedure uses
# its output for the tag. Before the first release the changelog has none, and the two
# manifests carry the version that release will have.
set -euo pipefail

cd "$(dirname "$0")/.."

# Prints the `version = "..."` value under TOML section $2 of file $1 (top-level keys only).
toml_version() {
    awk -v section="[$2]" '
        /^\[/ { in_section = ($0 == section) }
        in_section && /^version[[:space:]]*=/ {
            sub(/^version[[:space:]]*=[[:space:]]*"/, "")
            sub(/".*/, "")
            print
            exit
        }
    ' "$1"
}

firmware=$(toml_version Cargo.toml workspace.package)
swdprobe=$(toml_version tools/pyproject.toml project)
# The first `## [X.Y.Z]` heading; `## [Unreleased]` doesn't start with a digit.
changelog=$(sed -n 's/^## \[\([0-9][^]]*\)\].*/\1/p' CHANGELOG.md | head -n 1)

if [[ -z "$firmware" || "$firmware" != "$swdprobe" || ( -n "$changelog" && "$firmware" != "$changelog" ) ]]; then
    echo "version mismatch:" >&2
    echo "  Cargo.toml [workspace.package]  ${firmware:-(none)}" >&2
    echo "  tools/pyproject.toml [project]  ${swdprobe:-(none)}" >&2
    echo "  CHANGELOG.md newest release     ${changelog:-(none yet)}" >&2
    exit 1
fi
echo "$firmware"
