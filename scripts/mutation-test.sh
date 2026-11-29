#!/bin/sh
# Mutation testing of the modules listed in [tool.mutmut] only_mutate.
# Arguments are passed to "mutmut run". Results: mutmut results / mutmut show NAME.
set -eu
cd "$(dirname "$0")/.."

# Subprocess-based tests must import the mutated package. mutmut drops sys.path
# entries that resolve to its working directory, so expose it through a symlink.
pypath=$(mktemp -d)
trap 'rm -rf "$pypath"' EXIT
ln -s "$PWD/mutants/smartmove" "$pypath/smartmove"

PYTHONPATH="$pypath" uv run --with mutmut mutmut run "$@"
uv run --with mutmut mutmut results
