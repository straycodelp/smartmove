#!/bin/sh
# Check a built smv.pyz: its version is pyproject's, and it moves a hardlinked
# pair from a temporary directory to /dev/shm (another filesystem) as one file.
# Usage: scripts/check-pyz.sh PYZ
set -eu
pyz=$1
cd "$(dirname "$0")/.."
version=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml)
test "$(python3 "$pyz" --version)" = "SmartMove $version"
src=$(mktemp -d)
dst=$(mktemp -d /dev/shm/pyz-check.XXXXXX)
trap 'rm -rf "$src" "$dst"' EXIT
mkdir "$src/t"
echo data > "$src/t/a"
ln "$src/t/a" "$src/t/b"
python3 "$pyz" --no-progress "$src/t" "$dst/"
test "$(stat -c %i "$dst/t/a")" = "$(stat -c %i "$dst/t/b")"
test ! -e "$src/t"
echo "smv.pyz $version: ok"
