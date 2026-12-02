# The firmware's supported feature combinations, sourced by clippy-features.sh and
# rustdoc-features.sh; it runs nothing itself.
# shellcheck shell=bash

# The feature combinations that must build warning-free, one per line, as `cargo` flags
# for the `bin` crate. The ones that refuse to build on purpose (two INA chips, both
# multiport modes, the default port table with an INA chip) are left out.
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
    "--features multiport-lines"
    "--no-default-features --features multiport-lines"
    "--no-default-features --features neopixel,multiport-lines"
    "--features multiprobe"
    "--no-default-features --features multiprobe"
    "--no-default-features --features poll,multiprobe"
    "--features test-pins"
    "--features test-swd,ina228"
)
