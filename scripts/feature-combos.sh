# The firmware's supported feature combinations, sourced by clippy-features.sh and
# rustdoc-features.sh; it runs nothing itself.
# shellcheck shell=bash

# The feature combinations that must build warning-free, one per line, as `cargo` flags
# for the `bin` crate, optionally after `NAME=value` build environment variables. The
# ones that refuse to build on purpose (two INA chips, the default port table with an INA
# chip) are left out.
# shellcheck disable=SC2034 # used by the scripts that source this file
COMBOS=(
    ""
    "--no-default-features"
    "--no-default-features --features neopixel"
    "--no-default-features --features poll"
    "--features ina219"
    "--features ina226"
    "--features ina228"
    "--no-default-features --features ina228"
    "--features multiport"
    "--no-default-features --features multiport"
    "--no-default-features --features poll,multiport"
    "ESP32_SWD_INTERFACES=1 --features multiport"
    "ESP32_SWD_INTERFACES=1 --no-default-features --features multiport"
    "ESP32_SWD_INTERFACES=1 --no-default-features --features neopixel,multiport"
    "ESP32_SWD_INTERFACES=2 --features multiport"
    "ESP32_SWD_INTERFACES=2 --no-default-features --features multiport"
    "--features test-pins"
    "--features test-swd,ina228"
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
