# SmartMove

[![PyPI](https://img.shields.io/pypi/v/smartmove)](https://pypi.org/project/smartmove/)
[![Python](https://img.shields.io/pypi/pyversions/smartmove)](https://pypi.org/project/smartmove/)
[![CI](https://github.com/straycodelp/smartmove/actions/workflows/ci.yml/badge.svg)](https://github.com/straycodelp/smartmove/actions/workflows/ci.yml)
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=alert_status)](https://sonarcloud.io/summary/overall?id=smartmove)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=coverage)](https://sonarcloud.io/summary/overall?id=smartmove)

`smv` moves files and directories like `mv`, also between filesystems, and
keeps hardlinks: files linked to each other at the source are still linked at
the destination. A source is deleted only after its copy is complete, checked
and flushed to disk. Nothing is overwritten unless you ask.

> **Beta:** no known bug loses data, and the [tests](#testing) look for one
> on real filesystems, with interruptions at every step. It has seen little
> real-world use so far: keep a copy of data you cannot afford to lose.

## Why not mv, rsync or cp -al

- `mv` across filesystems overwrites by default, deletes the source without
  flushing the copy to disk, and refuses to merge into an existing non-empty
  directory.
- `rsync -aH --remove-source-files` does not flush before deleting by default,
  leaves the source directories behind, and links only files within one
  transfer.
- `cp -al` makes links, not copies: it cannot cross filesystems.

`smv` copies, checks and flushes before deleting; merges directories; keeps
links within the moved tree and, on request, links that lie outside it (for
example a media library and its downloads folder); and reports in plain text
or JSON. A dry run shows what a real run would do, barring I/O errors and
the cases listed in the specification.

## Installation

```bash
pipx install smartmove
sudo pipx install --global smartmove     # for sudo smv (pipx 1.5 or later)
```

Or, without a second installation: `sudo "$(command -v smv)" SOURCE DEST`.

Without pipx, download `smv.pyz`, the whole program in one file (Python 3.10
or later):

```bash
curl -LO https://github.com/straycodelp/smartmove/releases/latest/download/smv.pyz
python3 smv.pyz --help
sudo install -m 755 smv.pyz /usr/local/bin/smv    # optional: smv for every user, sudo included
```

Linux, Python 3.10 or later, no Python dependencies. With
`--outside-links=move` only: GNU `find`, and `findmnt` and `blkid` from
util-linux. Without root, owners of other users' files are not preserved
(with a warning).

## Usage

```bash
smv SOURCE DEST
smv SOURCE... DIRECTORY
smv -t DIRECTORY SOURCE...

smv /mnt/ssd/movie /mnt/hdd/                 # -> /mnt/hdd/movie
smv /mnt/ssd/movie /mnt/hdd/ --dry-run       # what would happen
smv -p /mnt/ssd/docs /mnt/hdd/new/place/     # create missing parents
smv -T src/photos dst/photos                 # merge into dst/photos
```

Invalid operands are refused before anything moves (exit status 1). With
several sources, one failing does not stop the others.

| Option | Meaning |
|--------|---------|
| `-t`, `--target-directory DIRECTORY` | move all sources into DIRECTORY |
| `-T`, `--no-target-directory` | take DEST literally |
| `-p`, `--parents` | create missing parent directories (or the target directory) |
| `-f`, `--force` | replace existing destination files |
| `-i`, `--interactive` | ask before replacing; no answer means no |
| `-b`, `--backup` | keep replaced files as `NAME~`, or the first free `NAME.~N~` |
| `-S`, `--suffix SUFFIX` | backup suffix (default `~`) |
| `-u`, `--update` | replace only with a newer source |
| `--outside-links {leave,move}` | hardlinks outside the sources (default `leave`) |
| `--reflink[=always\|auto]` | hardlink groups become reflinked copies ([below](#hardlinks)) |
| `--verify` | re-read every copy from disk before deleting its source |
| `--dry-run` | report what a real run would do, change nothing |
| `-v`, `--verbose`; `--debug` | more messages (`--debug` needs `-v`) |
| `-q`, `--quiet` | errors only, no summary |
| `--no-progress` | no progress bar |
| `--json` | JSON report on stdout |
| `--version`, `-h`, `--help` | version, options |

An existing destination file is skipped with a warning unless `-f`, `-b`, `-u`
or `-i` says otherwise; these combine as in `mv`, except `-f` with `-i`. A
directory is never replaced by a file or the other way round, and nothing
created earlier in the same run is replaced.

## How a move works

On one mount: `rename` only. Nothing is copied; an existing destination
directory is merged entry by entry.

Across filesystems, for each entry:

1. copy under a temporary name readable only by the owner, then apply owner,
   permissions (setuid/setgid included), times and extended attributes;
2. check the copy: same size, source unchanged while copying;
3. give it its final name, never replacing an entry that appeared meanwhile;
4. after 1000 entries (a hardlink group counts once) or 512 MiB, flush the
   destination filesystem (`syncfs`; on FUSE also `fsync` each copy, its
   directory, and the directories holding new ones up to an existing one),
   check that each source is still the file that was copied, then delete
   the sources.

`--verify` also hashes each source while copying and re-reads the copy after
the flush; on a mismatch the source is kept. On tmpfs, NFS, FUSE and ZFS the
re-read may come from memory rather than from disk.

On a failure the source stays and the copy is removed; a file replaced with
`-b` is put back. Symlinks are moved as symlinks. Empty directories and FIFOs
are recreated, devices too as root. Across filesystems, sockets stay at the
source and sparse files are written out in full.

## If a move is interrupted

- **Ctrl+C, `kill`, a closed terminal:** copies not yet flushed are removed,
  the summary is printed and the exit status is 130, 143 or 129. Every file is
  at the source or at the destination, and no temporary file is left. Run the
  same command again to move the rest.
- **SIGKILL, a crash, a power loss:** nothing is deleted at the source before
  its copy is flushed (on FUSE, see [Known limits](#known-limits)), so every
  file is at the source, the destination or both. Files named `.smartmove-*.tmp` may remain at the destination; delete
  them. Running the same command again skips the files present at both
  places and lists them: compare them before deleting either.

## Hardlinks

Links of one file inside the moved sources stay links of one file. Across
filesystems a hardlinked file moves with all its inside links or not at all.

A media library whose `downloads/` and `media/` share files: move their common
parent, so that every link is inside the source and no option is needed.

```bash
smv /mnt/ssd/data /mnt/hdd/   # -> /mnt/hdd/data/downloads and /mnt/hdd/data/media
```

Links outside the sources, e.g. `downloads/x` while moving `media/` with
`media/x` linked to it:

- `--outside-links=leave` (default): they stay where they are. Across
  filesystems the moved copy no longer shares data with them; these files are
  listed in the report. No filesystem scan.
- `--outside-links=move`: they are found by scanning the source filesystem and
  moved too, keeping their path relative to the mount point. They may land
  outside DEST:

```bash
# /mnt/ssd is one filesystem, /mnt/hdd another;
# /mnt/ssd/data/downloads/file.txt and /mnt/ssd/data/media/file.txt are one file
smv --outside-links=move /mnt/ssd/data/media /mnt/hdd/data/media
# -> /mnt/hdd/data/media/file.txt and /mnt/hdd/data/downloads/file.txt, still linked
```

Links that cannot all land on one destination filesystem (a mount point inside
DEST, two branches of a mergerfs pool) get one copy per filesystem, with a
warning.

`--reflink`: on a destination that supports reflinks (btrfs, xfs), the names
of a group become separate files that share their data until one of them is
changed, instead of hardlinks. Where the destination cannot clone, the group
stays at the source (`--reflink`, or `--reflink=always`) or is hardlinked
(`--reflink=auto`).

## Output

Messages go to stderr; actions, the progress bar and the summary to stdout:

```text
Moved 4500 entries, 13.7 MiB copied, 500 hardlink groups; 0 skipped, 0 failed
```

`--json` prints a single document on stdout instead:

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
  "reflinked_files": 0,
  "verified_files": 0,
  "up_to_date": [],
  "outside_links": [],
  "skipped": [{"path": "/mnt/hdd/movie/a.mkv", "reason": "Destination exists"}],
  "failed": [],
  "error": null
}
```

Exit status: 0 everything moved; 2 some entries skipped; 1 something failed
(failed entries stay at the source); 130, 143, 129 interrupted by SIGINT,
SIGTERM, SIGHUP. Every key, value and case:
[docs/SPEC.md](https://github.com/straycodelp/smartmove/blob/main/docs/SPEC.md).

## Testing

Above all, the tests check that no file is lost, that a dry run reports what
the real run does, that hardlinks stay linked and that no temporary file is
left behind.

- **Specification.** Each rule of
  [docs/SPEC.md](https://github.com/straycodelp/smartmove/blob/main/docs/SPEC.md)
  is verified by the tests that name it; the suite fails if a rule has none.
- **Real filesystems, no mocks.** In CI, on Python 3.10 and 3.14: ext4 and
  tmpfs as a user; as root, also btrfs, xfs, FAT and NTFS on loop devices,
  btrfs subvolumes, mergerfs pools, NFS, bind mounts and nested mounts.
- **Generated cases.** [Hypothesis](https://hypothesis.works) builds random
  trees (hardlinks inside and outside the sources, symlinks, FIFOs,
  conflicting destinations) and moves them with every conflict option and
  several sources: 150 cases per variant in every run, and 1000 or more per
  variant before a release, on every filesystem above except NTFS.
- **Interruptions.** `smv` is killed with SIGKILL at each call that changes a
  filesystem, one after the other; SIGINT, SIGTERM and I/O errors are injected
  at chosen steps. After each, every file is at the source, the destination
  or both.
- **Power loss.** As root, on ext4 through `dm-flakey`: the destination
  stops writing right after a source is deleted, the run is killed and the
  disk remounted; every deleted source must be on the destination.
- **Mutation testing.** [mutmut](https://github.com/boxed/mutmut) changes the
  code one operator at a time; every change must make a test fail, or be
  explained.

Not yet covered: power loss on other filesystems, ZFS, SMB, millions of
files. See the
[roadmap](https://github.com/straycodelp/smartmove/blob/main/docs/ROADMAP.md).

## Known limits

- Not preserved: change time, birth time, `chattr` flags, extended attributes
  of directories (ACLs included), sparseness.
- Across filesystems the destination needs free space for the data plus 10%
  (hardlinked data counted once), or the run stops before it starts: 20 TB
  need about 22 TB free.
- Before Linux 5.8, `syncfs` does not report write-back errors, nor errors of
  the filesystem's journal before 5.17.
- On FUSE, a copy is on disk only if the server passes `fsync` on: mergerfs
  and sshfs do for files, not for directories.
- A file created at the destination at the very instant it is claimed can be
  replaced on filesystems without hardlinks (FAT) or without `renameat2`.

All limits:
[docs/SPEC.md, section 13](https://github.com/straycodelp/smartmove/blob/main/docs/SPEC.md#13-known-limits).

## Development

See [CONTRIBUTING.md](https://github.com/straycodelp/smartmove/blob/main/CONTRIBUTING.md)
and the
[changelog](https://github.com/straycodelp/smartmove/blob/main/CHANGELOG.md).

## License

MIT, see [LICENSE](https://github.com/straycodelp/smartmove/blob/main/LICENSE).
