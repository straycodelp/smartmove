# Contributing to SmartMove

## Setup

```bash
uv sync                      # environment from uv.lock
uv run pre-commit install    # ruff check and ruff format on commit
pipx install -e .            # smv on PATH, using the working tree
```

Linux only. On Windows use WSL 2: `/` (ext4) and `/dev/shm` (tmpfs) are
different filesystems, and as root loop devices are available. Avoid a global
`sync` in WSL; it can hang on snap mounts.

## Commands

```bash
make fix          # format and autofix
make lint         # ruff check, ruff format
make test-quick   # whole suite, unprivileged, stop at the first failure
make test         # whole suite unprivileged, then as root, with coverage
make test-root    # whole suite as root
```

CI runs the lint checks, then the whole suite unprivileged and as root, on
Python 3.10 and 3.14, with btrfs, xfs, vfat, NTFS, mergerfs and NFS installed.

## Rules

- [docs/SPEC.md](docs/SPEC.md) defines the behaviour. A change of behaviour
  changes the rule first, then the tests, then the code.
- Every test names the rules it verifies: `@pytest.mark.spec("RULE-ID")`.
  `tests/test_spec_coverage.py` fails when a test names an unknown rule, when
  the CLI and SPEC.md list different long options, and, in a run of the whole
  suite, when a rule has no test.
- A bug fix starts with a failing test that reproduces it.
- Anything that touches data is tested on real filesystems, not with mocks.
- A source is deleted only after its copy has been checked, committed without
  replacing anything and flushed with `syncfs`.

## Tests

Main files:

| Tests | Cover | Root |
|-------|-------|------|
| `scenarios/` | every option against every destination state, checked by an independent oracle; random trees (Hypothesis, `SMARTMOVE_PROPERTY_EXAMPLES` cases per variant, default 150) against the same oracle | partly: FAT and other filesystems |
| `test_filesystems.py` | the scenarios on btrfs, xfs, vfat, NTFS | yes |
| `test_crash_points.py` | SIGKILL at every call that changes a filesystem, also on btrfs, xfs, mergerfs and NFS | partly |
| `test_fault_points.py` | a failure at every step of a move: nothing lost, nothing left behind | no |
| `test_interruption.py` | SIGINT and SIGTERM during a move | no |
| `test_power_loss.py` | writes dropped (`dm-flakey`) right after a source is deleted, then a remount: nothing lost | yes |
| `test_fuse_durability.py` | FUSE destinations: `fsync` of copies and directories before any source is deleted | no |
| `test_dry_run_fidelity.py` | dry run and real run on identical trees report the same | no |
| `test_data_safety.py`, `test_run_safety.py`, `test_hardening.py` | cross-filesystem moves: entry types, conflicts, rollback, durability, hostile trees | no |
| `test_transfer.py`, `test_transfer_contracts.py`, `test_no_clobber_rename.py` | copy, commit, backup, no-clobber rename, `syncfs` | no |
| `test_conflict_policy.py`, `test_policy_decisions.py` | `-f`, `-b`, `-u`, `-i` | no |
| `test_outside_links.py`, `test_verify.py` | `--outside-links`, `--verify` | no |
| `test_reflink.py` | `--reflink`: clones, fallback, failure; real btrfs and xfs | partly |
| `test_mount_crossing.py`, `test_mount_topology.py` | mount points inside DEST, bind mounts, mergerfs branches | partly |
| `test_operands.py`, `test_lookup_errors.py`, `test_multiple_sources.py` | operands, unreadable paths, several sources | no |
| `test_summary.py`, `test_cli.py` | output, `--json` | no |
| `test_scanner.py`, `test_performance_guards.py` | source scan; no filesystem-wide `find` when not needed | no |
| `test_e2e.py`, `test_e2e_safety.py` | ext4 loop devices: inode collisions, ownership, devices, nested mounts | yes |
| `test_spec_coverage.py`, `test_version.py` | traceability, version metadata | no |

Fixtures:

- `cross_fs`: two filesystems without root (`/dev/shm` and `tmp_path`).
- `loopfs`: ext4, btrfs, xfs, vfat and NTFS on loop devices; needs root.
- `topologies` (`tests/fs_topologies.py`): btrfs and xfs, btrfs subvolumes,
  mergerfs and NFS; needs root, and is skipped when the tools are missing.

Skipped tests are not failures: check the skip count.
`SMARTMOVE_REQUIRE_FILESYSTEMS=1` turns missing filesystem tools into failures.

Large-scale performance tests: `sudo make test-performance`.

## Mutation testing

```bash
scripts/mutation-test.sh
```

Runs [mutmut](https://github.com/boxed/mutmut) on the whole package, except
what `[tool.mutmut]` in `pyproject.toml` excludes: the progress bar and the
wording of debug and informational log messages, which are not part of the
contract with the user. Every other mutant must be killed by the unprivileged
run or by a run as root. A mutant that cannot change behaviour is excluded on
its line with `# pragma: no mutate (reason)`.

## Layout

```text
smartmove/
├── cli.py              # operands, options, summary and --json, exit status
├── core/
│   ├── mover.py        # FileMover: rename (same mount) or copy
│   ├── merge.py        # same-mount moves and merges
│   ├── filesystem.py   # cross-filesystem moves: walk, checks, policy
│   ├── hardlinks.py    # the links of a file and their destinations
│   ├── group_commit.py # one copy per filesystem, its links or clones
│   ├── batches.py      # syncfs, verify, source removal, rollback
│   ├── scanner.py      # source scan, (dev, inode) hardlink index, find
│   ├── transfer.py     # copy, verify, no-clobber commit, backup, syncfs
│   ├── mounts.py       # mount table from /proc/self/mountinfo
│   ├── ledger.py       # what the run created and plans to create
│   ├── policy.py       # ConflictPolicy
│   └── report.py       # MoveReport: counters, skipped, failed, exit status
└── utils/
    ├── paths.py        # lookups that tell "missing" from "cannot look up"
    ├── directory.py    # parent directories for -p
    ├── output.py       # timestamped lines on stdout
    └── progress.py     # progress bar
```

## Commits

[Conventional Commits](https://www.conventionalcommits.org/): `feat:`, `fix:`,
`test:`, `docs:`, `refactor:`, `perf:`, `chore:`, `ci:`.
