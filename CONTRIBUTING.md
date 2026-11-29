# Contributing to SmartMove

## Development Setup

```bash
# Install uv (if not already installed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Setup environment and install all dev dependencies
uv sync --extra dev

# Install pre-commit hooks (for local git commit validation)
uv run pre-commit install

# Install globally for sudo access
pipx install -e .
sudo ln -sf ~/.local/bin/smv /usr/local/bin/smv
```

The editable install (`-e`) ensures code changes take effect immediately without reinstalling.
Dependencies are locked in `uv.lock` for reproducible installs.

## Development Workflow

```bash
make fix     # Auto-fix formatting and linting issues
make test    # Run all tests with coverage
make lint    # Verify code compliance
```

## Testing

SmartMove deletes the source after copying, so **every behaviour that touches data
is tested on real filesystems**, never only with mocks. A bug fix starts with a test
that reproduces it and fails; the fix makes it pass.

[docs/SPEC.md](docs/SPEC.md) is the specification. Every test names the rules it
verifies with `@pytest.mark.spec("RULE-ID", ...)`. On a full run,
`tests/test_spec_coverage.py` fails if an implemented rule has no test, if a test
names an unknown rule, or if `--help` and the specification disagree on the
options. To change behaviour: change the rule first, then the tests, then the code.
The scenario matrix in `tests/scenarios/` checks every documented option against
every documented destination state with an independent oracle (`oracle.py`).

### Test Types

| File | What it covers | Needs root |
|------|----------------|-----------|
| `test_data_safety.py` | Real cross-filesystem moves (`/dev/shm` → `/tmp`): directories, symlinks, special files, conflicts, failure handling, durability ordering | no |
| `test_conflict_policy.py` | `--backup`, `--update`, `--interactive` on both the copy and the rename paths | no |
| `test_verify.py` | `--verify` read-back and corruption handling | no |
| `test_outside_links.py` | `--outside-links`, removed options | no |
| `test_dry_run_fidelity.py` | dry run vs real run on identical copies (differential) | no |
| `test_run_safety.py` | regressions found by review: run ledger, source re-check, rollback | no |
| `test_spec_coverage.py` | every rule of docs/SPEC.md has a test; options match `--help` | no |
| `scenarios/` | the scenario matrix and its oracle | no |
| `test_interruption.py` | SIGINT/SIGTERM mid-move: no file may be lost | no |
| `test_summary.py`, `test_multiple_sources.py` | CLI output, `--json`, several sources, `-t`/`-T` | no |
| `test_performance_guards.py` | No filesystem-wide `find` when it cannot find anything | no |
| `test_scanner.py`, `test_transfer.py` | Unit tests of the scan and transfer primitives (real files) | no |
| `test_unit.py`, `test_integration.py`, `test_cli.py` | Component and CLI tests | no |
| `test_e2e_safety.py` | ext4 loop devices: inode collisions across filesystems, ownership/setuid, devices, mounts inside the destination | **yes** |
| `test_e2e.py` | ext4 loop devices: scan modes, cross-scope hardlinks | **yes** |

Tests that need a second filesystem use the `cross_fs` fixture (`tests/conftest.py`):
the source lives on `/dev/shm` (or another writable mount on a different device) and
the destination under pytest's `tmp_path`. If no second filesystem is available
those tests are skipped, so check the skip count. Root-only tests use the `loopfs`
fixture and are skipped without root.

### Running Tests

```bash
make test-quick             # Fast run, no coverage
make test-safety            # Real cross-filesystem safety tests
make test                   # Everything with coverage (runs the root suites with sudo)
sudo make test-e2e          # Root-only loop-device suites
sudo make test-performance  # Large-scale performance tests
```

CI runs the whole `tests/` directory unprivileged, then the loop-device suites with
`sudo`.

### Developing on Windows

The code is Linux-only. Use WSL 2 (Ubuntu): in WSL `/` (ext4) and `/dev/shm` (tmpfs)
are different filesystems, so the cross-filesystem tests run without root, and
`sudo` gives loop devices for the E2E suites. Avoid a global `sync` in WSL (it can
hang on snap FUSE mounts); `sync -f MOUNTPOINT` is safe.

### E2E Test Requirements
- Root privileges for loop device creation
- 2GB+ free disk space for filesystem tests
- Modern CPU (may take minutes on limited hardware)

Large-scale performance tests:
```bash
sudo RUN_LARGE_SCALE_TESTS=1 .venv/bin/python3 -m pytest tests/test_e2e.py::TestLargeScalePerformance -v
```

### Mutation Testing

Mutation testing checks that the tests notice when the code changes. It is run by
hand on the modules that decide whether data is replaced or deleted
(`smartmove/core/transfer.py`, `smartmove/core/policy.py`), with
[mutmut](https://github.com/boxed/mutmut) 3, on a copy of the repository, because
mutmut rewrites the files in place:

```toml
# appended to the copy's pyproject.toml
[tool.mutmut]
source_paths = ["smartmove"]
do_not_mutate = ["smartmove/cli.py", "..."]  # every other module
also_copy = ["tests", "docs"]
pytest_add_cli_args_test_selection = ["tests/test_transfer.py", "tests"]
pytest_add_cli_args = ["-p", "no:cacheprovider", "-q", "-x", "--ignore=tests/test_version.py"]
```

Then run `mutmut run` and `mutmut results`. To let subprocess-based tests import
the mutated code, put a directory holding a `smartmove` symlink to
`mutants/smartmove` on `PYTHONPATH`. mutmut drops path entries that resolve to the
working directory, so `PYTHONPATH=mutants` does not work. `tests/test_version.py`
needs the installed package metadata.

Last result (0.4.0): 582 of 623 mutants killed (the first run killed 371 of 631).
Every survivor was checked by hand. Most are equivalent on Linux: for example
`follow_symlinks=None` instead of `False`, `O_DIRECTORY` variants on a path that
is always a directory, or `os.link(..., follow_symlinks=True)`, which CPython
implements with `link(2)`, a call that does not follow symlinks. Known and
accepted:

- the cache drop (`posix_fadvise`) in `disk_digest` cannot be observed by a test;
- the device-node mode before `chmod` is only testable as root, and mutmut runs
  without root;
- the texts of two log messages (`apply_directory_metadata`, `_copy_times`).

A new surviving mutant is a missing test until shown otherwise.

## Code Quality

- **Formatting**: Black + isort
- **Linting**: Ruff + Black compliance checks
- **Coverage**: Minimum 80% line coverage, aiming for 90%+
- **Pre-commit**: Automatic formatting and linting on local commits
- **CI**: Runs ruff, black, isort directly via `uv run` (no pre-commit in CI)

## Architecture

```
smartmove/
├── cli.py              # Operands, options, summary / --json, exit status
├── core/
│   ├── mover.py        # FileMover: picks rename (same fs) or copy (cross fs)
│   ├── merge.py        # Same-filesystem moves and merges (rename only)
│   ├── filesystem.py   # Cross-filesystem engine: walk, hardlink groups, batches
│   ├── scanner.py      # Single source pass, (dev, inode) hardlink index, find
│   ├── transfer.py     # Copy to temp, verify, no-clobber commit, backup, syncfs
│   ├── policy.py       # ConflictPolicy: skip / force / backup / update / ask
│   └── report.py       # MoveReport: counters, skipped/failed, exit status
└── utils/
    ├── progress.py     # Progress reporting with Unicode/ASCII fallback
    └── directory.py    # Parent directory creation for -p
```

### Safety rules (do not relax them)

- A source is deleted only after its destination has been written under a
  temporary name, verified, committed under its final name without replacing
  anything unexpected, and the destination filesystem has been flushed (`syncfs`).
- An existing destination file is replaced only when the `ConflictPolicy` says so;
  a directory is never replaced.
- Hardlink groups move all-or-nothing; hardlinks are identified by
  `(st_dev, st_ino)`, never by inode number alone.
- Anything that cannot be moved stays at the source and is recorded in the report,
  so the exit status is never 0 when something was left behind.

## Commit Guidelines

Follow [Conventional Commits](https://www.conventionalcommits.org/) format:

```
feat: add progress reporting with Unicode/ASCII fallback
fix: resolve hardlink detection race condition  
docs: update installation instructions
test: add coverage for edge cases
refactor: split cross_filesystem into separate modules
```

## Performance Considerations

- **One pass over the source** gives size, entry count and the hardlink groups
  found inside it. The filesystem-wide `find -xdev` only runs when a file's
  `st_nlink` is higher than the links found inside the source.
- **Durability is batched**: one `syncfs` per 1,000 entries or 512 MiB, not an
  `fsync` per file (which was ~100x slower).
- **Measure before optimising**, with a cold cache and the median of several runs:
  single warm runs on WSL vary by more than the effect being measured.

## Debugging

Enable debug logging:
```bash
sudo smv source dest --verbose --debug
```

Common debug scenarios:
- Hardlink detection failures
- Permission errors during atomic operations  
- Cross-filesystem mount point detection
- Unicode terminal detection issues