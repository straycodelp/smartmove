#!/bin/sh
# Build smv.pyz, a single-file zipapp, from a wheel: python3 smv.pyz ...
# Usage: scripts/build-pyz.sh WHEEL OUTPUT
# The wheel's .dist-info goes in too, so --version reads the package metadata.
set -eu
wheel=$1
out=$2
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
python3 -m zipfile -e "$wheel" "$stage"
python3 -m zipapp "$stage" -o "$out" -p "/usr/bin/env python3" -m "smartmove.cli:main" -c
