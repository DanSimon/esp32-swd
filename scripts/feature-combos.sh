# The firmware's supported builds, sourced by clippy-features.sh and rustdoc-features.sh;
# it runs nothing itself.
# shellcheck shell=bash

# The builds that must be warning-free, one per line: a board spec from boards/
# (`BOARDSPEC_BOARD=`) and other `NAME=value` build environment variables, then `cargo`
# flags for the `swd-probe` crate. Every board in boards/ has at least one
# (`check_boards_covered`).
# shellcheck disable=SC2034 # used by the scripts that source this file
COMBOS=(
    "BOARDSPEC_BOARD=generic"
    "BOARDSPEC_BOARD=generic --no-default-features"
    "BOARDSPEC_BOARD=generic-bare"
    "BOARDSPEC_BOARD=generic-bare --no-default-features"
    "BOARDSPEC_BOARD=example-board"
    "BOARDSPEC_BOARD=example-board --no-default-features"
    "BOARDSPEC_BOARD=example-board-ina219"
    "BOARDSPEC_BOARD=example-board-ina226"
    "BOARDSPEC_BOARD=multiport"
    "BOARDSPEC_BOARD=multiport --no-default-features"
    "BOARDSPEC_BOARD=multiport-bare"
    "BOARDSPEC_BOARD=multiport-bare --no-default-features"
    "BOARDSPEC_BOARD=multiport ESP32_SWD_INTERFACES=1"
    "BOARDSPEC_BOARD=multiport ESP32_SWD_INTERFACES=1 --no-default-features"
    "BOARDSPEC_BOARD=multiport-bare ESP32_SWD_INTERFACES=1"
    "BOARDSPEC_BOARD=multiport ESP32_SWD_INTERFACES=2"
    "BOARDSPEC_BOARD=multiport-bare ESP32_SWD_INTERFACES=2 --no-default-features"
    "BOARDSPEC_BOARD=generic --features test-pins"
    "BOARDSPEC_BOARD=example-board --features test-swd"
)

# Splits combination $1 into COMBO_ENV (its leading `NAME=value` words) and COMBO_FLAGS
# (the cargo flags after them).
split_combo() {
    local -a words
    # shellcheck disable=SC2206 # each combo is a list of words
    words=($1)
    COMBO_ENV=()
    while ((${#words[@]})) && [[ ${words[0]} == *=* ]]; do
        COMBO_ENV+=("${words[0]}")
        words=("${words[@]:1}")
    done
    COMBO_FLAGS=("${words[@]}")
}

# Fails, naming them, if a board in boards/ (a top-level spec) has no build in COMBOS.
# Run from the repo root.
check_boards_covered() {
    local spec board missing=()
    for spec in boards/*.yaml; do
        board=$(basename "$spec" .yaml)
        if ! printf '%s\n' "${COMBOS[@]}" | grep -q -- "BOARDSPEC_BOARD=$board\( \|$\)"; then
            missing+=("$board")
        fi
    done
    if ((${#missing[@]})); then
        printf 'board with no build in scripts/feature-combos.sh: %s\n' "${missing[@]}" >&2
        return 1
    fi
}
