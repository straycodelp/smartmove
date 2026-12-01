#!/bin/sh
# Mutation testing, configured in [tool.mutmut] (pyproject.toml).
# Arguments are passed to "mutmut run". Results: mutmut results / mutmut show NAME.
set -eu
cd "$(dirname "$0")/.."

# Subprocess-based tests must import the mutated package. mutmut drops sys.path
# entries that resolve to its working directory, so expose it through a symlink.
# --no-build: dependencies come from wheels only; no sdist setup script runs.
pypath=$(mktemp -d)
trap 'rm -rf "$pypath"' EXIT
ln -s "$PWD/mutants/smartmove" "$pypath/smartmove"

PYTHONPATH="$pypath" uv run --no-build --extra dev --with mutmut mutmut run "$@"
uv run --no-build --extra dev --with mutmut mutmut results
