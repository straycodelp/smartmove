# SmartMove [![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=smartmove) [![Coverage](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=coverage)](https://sonarcloud.io/summary/new_code?id=smartmove)

`smv` moves files and directories like `mv`, including between filesystems, and
keeps hardlinks intact where `mv` and `rsync` break them. It deletes a source only
after its copy is complete, verified and on disk, and it never overwrites anything
unless you ask.

The exact behaviour, rule by rule, is in **[docs/SPEC.md](docs/SPEC.md)**; this
README explains it with examples. Where they differ, the specification wins.

## Installation

```bash
pipx install git+https://github.com/straycodelp/smartmove.git
sudo ln -sf ~/.local/bin/smv /usr/local/bin/smv   # so that `sudo smv` works
```

Linux only, Python 3.10 or later, no Python dependencies. Root is optional: without
it, owners of files that belong to other users cannot be preserved (a warning says
so). `findmnt` and `blkid` are used to detect filesystems; `find` only with
`--outside-links=move`.

## Usage

```bash
smv SOURCE DEST              # like mv
smv SOURCE... DIRECTORY      # several sources into a directory
smv -t DIRECTORY SOURCE...

smv /mnt/ssd/movie /mnt/hdd/                 # -> /mnt/hdd/movie
smv /mnt/ssd/movie /mnt/hdd/movie --dry-run  # show what would happen
smv -p /mnt/ssd/docs /mnt/hdd/new/place/     # create missing parents
smv /mnt/ssd/movies/*.mkv /mnt/hdd/movies/
smv -T src/photos dst/photos                 # merge into dst/photos itself
```

All operands are checked before anything moves: an empty or missing operand, a
source given twice or inside another source, a directory moved into itself, a
source and destination that are the same file, or a missing target directory are
refused up front (exit status 1). With several sources each one is moved even if
another fails.

### Options

| Option | Meaning |
|--------|---------|
| `-t DIR`, `--target-directory DIR` | move all sources into DIR |
| `-T`, `--no-target-directory` | take DEST literally (merge into it) |
| `-p`, `--parents` | create missing parent directories (or the target directory) |
| `-f`, `--force` | replace existing destination files |
| `-i`, `--interactive` | ask before replacing (no answer means no) |
| `-b`, `--backup` | keep replaced files as `NAME~`, or the first free `NAME.~N~` |
| `-S SUFFIX`, `--suffix SUFFIX` | backup suffix (default `~`) |
| `-u`, `--update` | replace only with a newer source |
| `--outside-links leave\|move` | hardlinks outside the sources (default `leave`, see below) |
| `--verify` | re-read every copy from disk before deleting its source |
| `--dry-run` | show what a real run would do, change nothing |
| `-v`, `--verbose` / `--debug` | more messages (`--debug` needs `-v`) |
| `-q`, `--quiet` | errors only, no summary |
| `--no-progress` | no progress bar |
| `--json` | print only a JSON report on stdout |

`--comprehensive`, `--source-scope` and `--no-hardlink-scan` were removed in 0.4.0;
using them is an error that says what to use instead.

## How a move works

On the **same filesystem** everything is a `rename`: nothing is copied, inodes and
hardlinks stay as they are. If the destination directory exists the two trees are
merged entry by entry.

Across **filesystems**, for every entry:

1. it is copied under a temporary name, readable only by its owner, then given the
   source's owner, permissions (setuid/setgid included), times and extended
   attributes;
2. the copy is checked: same size, and the source did not change while copying;
3. it gets its final name, never replacing something that appeared meanwhile;
4. every 1,000 entries or 512 MiB the destination filesystem is flushed with
   `syncfs`; only then are those sources deleted, after checking once more that
   each one is still the file that was copied.

If anything fails, the source stays and the copy is rolled back (a backup is put
back). Interrupted with Ctrl+C or `kill`, every file still exists intact at the
source, the destination or both, no temporary file is left, and the summary is
printed (exit status 130 or 143).

Symlinks are moved as symlinks (never followed), empty directories and FIFOs are
recreated, devices too when running as root. Sockets cannot be copied across
filesystems and stay where they are. Sparse files are written out in full.

`--verify` additionally hashes each source while copying and re-reads the copy
from disk after the flush; on a mismatch the source is kept. On tmpfs, NFS, FUSE
and ZFS the cache may not be bypassed, so there it is best effort.

## Existing destinations

| Option | An existing destination file is... |
|--------|------------------------------------|
| *(none)* | skipped with a warning suggesting `--force` (exit status 2) |
| `-f` | replaced |
| `-b` | moved to `NAME~` (or the first free `NAME.~N~`), then replaced |
| `-u` | replaced only if the source is newer; otherwise left alone and reported as *up to date* (not a conflict) |
| `-i` | replaced only if you answer `y` (one question per hardlink group) |

`-b` and `-u` combine with each other and with `-f` or `-i`. Whatever the options,
a directory is never replaced by a file or vice versa, and nothing created earlier
in the same run is ever replaced, so two sources with the same name cannot
overwrite each other.

## Hardlinks

Links of one file that are **inside** the moved sources stay links of one file at
the destination. Across filesystems this is all or nothing for each file.

Links **outside** the sources (for example `downloads/x` while moving `media/`,
where `media/x` is a hardlink of it):

- `--outside-links=leave` (default): they stay where they are, with their data. No
  filesystem-wide scan is needed. Across filesystems the moved copy then no
  longer shares data with them: such files are listed in the report and a warning
  suggests the other mode. On the same filesystem nothing changes, the link stays.
- `--outside-links=move`: they are found with a scan of the source filesystem and
  moved too, to the same path relative to the destination filesystem's root, so
  they may end up outside DEST:

```bash
# /mnt/ssd/data/downloads/file.txt and /mnt/ssd/data/media/file.txt are one file
smv --outside-links=move /mnt/ssd/data/media /mnt/hdd/data/media
# -> /mnt/hdd/data/media/file.txt and /mnt/hdd/data/downloads/file.txt, still linked
```

A link that lies inside another source of the same command always goes with that
source. If links would land on different filesystems at the destination, one copy
is made per filesystem, with a warning.

## Output

Messages go to stderr; actions, the progress bar and a final summary to stdout:

```
Moved 4500 entries, 13.7 MiB copied, 500 hardlink groups; 0 skipped, 0 failed
```

With `--json`, stdout holds only this document (with several sources: totals, plus
one document per source under `moves`, and `"source": null`):

```json
{
  "status": "partial",
  "exit_code": 2,
  "source": "/mnt/ssd/movie",
  "destination": "/mnt/hdd/movie",
  "dry_run": false,
  "method": "copy",
  "entries_moved": 41,
  "bytes_copied": 7340032,
  "hardlink_groups": 3,
  "directories_created": 5,
  "backups_created": 0,
  "verified_files": 0,
  "up_to_date": [],
  "outside_links": [],
  "skipped": [{"path": "/mnt/hdd/movie/a.mkv", "reason": "Destination exists"}],
  "failed": [],
  "error": null
}
```

`status` is `ok`, `partial` (some entries skipped), `failed`, `error` (could not
start) or `interrupted`; `method` is `copy`, `rename` or `mixed`.

## Exit status

| Code | Meaning |
|------|---------|
| 0 | everything was moved (up-to-date entries are not a problem) |
| 1 | something failed, or an invalid command; affected entries stayed at the source |
| 2 | some entries were skipped (conflicts or "no" answers), nothing failed |
| 130 / 143 | interrupted by SIGINT / SIGTERM; nothing was lost |

## Known limits

- A real power loss cannot be tested; it is simulated by stopping at every step.
- On kernels older than 5.8 `syncfs` does not report write-back errors.
- Change time, birth time, `chattr` flags, extended attributes of directories and
  sparseness are not preserved.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md): every rule of the specification is
verified by tests on real filesystems, and the build fails if one is not.

## License

MIT License - see LICENSE file for details.
