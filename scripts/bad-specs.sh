#!/usr/bin/env bash
# Checks that the firmware build refuses each bad board spec in scripts/bad-specs/, with the
# error its `# expect:` line quotes.
#
# Usage: scripts/bad-specs.sh
set -euo pipefail

if (($#)); then
    echo "usage: $0" >&2
    exit 2
fi

cd "$(dirname "$0")/.."
dir=$PWD/scripts/bad-specs

failed=()
count=0
for spec in "$dir"/*.yaml; do
    board=$(basename "$spec" .yaml)
    count=$((count + 1))
    echo "::group::bad spec $board"
    expect=$(sed -n 's/^# expect: //p' "$spec")
    if [[ -z $expect ]]; then
        echo "$spec has no '# expect:' line"
        failed+=("$board")
    elif out=$(BOARDSPEC_BOARD=$board cargo check --locked -p esp32-swd-bin \
        --config "env.BOARDSPEC_DIR.value=\"$dir\"" --config env.BOARDSPEC_DIR.relative=false \
        2>&1); then
        echo "$board built; it should fail with: $expect"
        failed+=("$board")
    elif ! grep -qF -- "$expect" <<<"$out"; then
        printf '%s\n' "$out"
        echo "$board failed, but not with: $expect"
        failed+=("$board")
    else
        echo "refused: $expect"
    fi
    echo "::endgroup::"
done

if ((${#failed[@]})); then
    printf 'failed: %s\n' "${failed[@]}" >&2
    exit 1
fi
echo "all $count bad specs are refused"
