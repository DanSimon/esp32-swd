#!/usr/bin/env bash
# Documents the firmware, private items included, in every supported build (board spec
# and features), failing on any rustdoc warning.
#
# Usage: scripts/rustdoc-features.sh
set -euo pipefail

if (($#)); then
    echo "usage: $0" >&2
    exit 2
fi

cd "$(dirname "$0")/.."
# shellcheck source=scripts/feature-combos.sh
. scripts/feature-combos.sh
check_boards_covered

# `swd-probe`'s binary shares the library's crate name, so cargo documents only the
# library; clippy still checks `main.rs` in every build.

# The `cargo doc` package and feature flags for a combination. Only `swd-probe` has
# features, and with several packages selected cargo takes them qualified by package.
doc_args() {
    local -a words features=() packages=(-p swd-probe -p swd-client -p ina2xx-driver)
    local defaults=1 feature i qualified=()
    split_combo "$1"
    words=("${COMBO_FLAGS[@]}")
    for ((i = 0; i < ${#words[@]}; i++)); do
        case ${words[i]} in
            --no-default-features) defaults=0 ;;
            --features) IFS=, read -ra features <<<"${words[++i]}" ;;
        esac
    done
    if ((defaults)); then
        features+=(default)
    fi
    for feature in "${features[@]}"; do
        qualified+=("swd-probe/$feature")
    done
    printf '%s\n' "${packages[@]}" --no-default-features
    if ((${#qualified[@]})); then
        (IFS=,; printf '%s\n' --features "${qualified[*]}")
    fi
}

failed=()
for combo in "${COMBOS[@]}"; do
    name="doc $combo"
    echo "::group::cargo $name"
    mapfile -t args < <(doc_args "$combo")
    split_combo "$combo"
    if ! env "${COMBO_ENV[@]}" RUSTDOCFLAGS="-D warnings" cargo doc --locked --no-deps --document-private-items "${args[@]}"; then
        failed+=("$name")
    fi
    echo "::endgroup::"
done

if ((${#failed[@]})); then
    printf 'failed: %s\n' "${failed[@]}" >&2
    exit 1
fi
echo "all ${#COMBOS[@]} builds document warning-free"
