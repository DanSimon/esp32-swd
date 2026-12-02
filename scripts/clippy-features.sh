#!/usr/bin/env bash
# Runs clippy (which runs `cargo check` too) on the firmware in every supported feature
# combination, failing on any warning.
#
# Usage: scripts/clippy-features.sh
set -euo pipefail

if (($#)); then
    echo "usage: $0" >&2
    exit 2
fi

cd "$(dirname "$0")/.."
# shellcheck source=scripts/feature-combos.sh
. scripts/feature-combos.sh

failed=()
for combo in "${COMBOS[@]}"; do
    name="clippy ${combo:-(default features)}"
    echo "::group::cargo $name"
    # shellcheck disable=SC2086 # each combo is a list of flags
    if ! cargo clippy --locked -p esp32-swd-bin $combo -- -D warnings; then
        failed+=("$name")
    fi
    echo "::endgroup::"
done

if ((${#failed[@]})); then
    printf 'failed: %s\n' "${failed[@]}" >&2
    exit 1
fi
echo "all ${#COMBOS[@]} feature combinations are clippy-clean"
