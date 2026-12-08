#!/usr/bin/env bash
# Documents the firmware, private items included, in every supported feature combination,
# failing on any rustdoc warning.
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

# The `cargo doc` package and feature flags for a combination. Cargo applies feature flags
# to every selected package, so naming `esp32-swd` or `current-monitor` alongside the bin
# would also turn on their own defaults (for `current-monitor`, an INA chip that clashes
# with the one the combination picks). Instead, every feature is named through the bin,
# so each crate is documented with exactly the features the bin builds it with.
doc_args() {
    local -a words features=() packages=(-p esp32-swd-bin -p esp32-swd)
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
        qualified+=("esp32-swd-bin/$feature")
        # The bin only pulls the current monitor in with an INA chip.
        if [[ $feature == ina* ]]; then
            packages+=(-p current-monitor)
        fi
    done
    printf '%s\n' "${packages[@]}" --no-default-features
    if ((${#qualified[@]})); then
        (IFS=,; printf '%s\n' --features "${qualified[*]}")
    fi
}

failed=()
for combo in "${COMBOS[@]}"; do
    name="doc ${combo:-(default features)}"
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
echo "all ${#COMBOS[@]} feature combinations document warning-free"
