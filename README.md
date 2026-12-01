# SmartMove [![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=smartmove) [![Coverage](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=coverage)](https://sonarcloud.io/summary/new_code?id=smartmove)

`smv` moves files and directories like `mv`, also between filesystems, and keeps
hardlinks intact. A source is deleted only after its copy is complete, verified
and on disk. Nothing is overwritten unless you ask.

Full behaviour: [docs/SPEC.md](docs/SPEC.md).

## Installation

```bash
pipx install git+https://github.com/straycodelp/smartmove.git
sudo ln -sf ~/.local/bin/smv /usr/local/bin/smv   # for sudo smv
```

Linux, Python 3.10+, no Python dependencies. Uses `findmnt` and `blkid`, and `find`
with `--outside-links=move`. Without root, owners of other users' files are not
preserved (with a warning).

> **Known issue:** on destinations that ignore letter case (FAT, exFAT, SMB
> shares, ext4 with casefold), `-f`, `-u` and `-i` can overwrite a file moved
> earlier in the same run when two source names differ only in case. Do not use
> them there until this is fixed.

## Usage

```bash
smv SOURCE DEST
smv SOURCE... DIRECTORY
smv -t DIRECTORY SOURCE...

smv /mnt/ssd/movie /mnt/hdd/                 # -> /mnt/hdd/movie
smv /mnt/ssd/movie /mnt/hdd/movie --dry-run
smv -p /mnt/ssd/docs /mnt/hdd/new/place/     # create missing parents
smv -T src/photos dst/photos                 # merge into dst/photos
```

Invalid operands are refused before anything moves (exit status 1): empty or
missing operands, a source given twice or inside another source, a directory moved
into itself, source and destination being the same file, a missing target
directory. With several sources, one failing does not stop the others.

| Option | Meaning |
|--------|---------|
| `-t DIR`, `--target-directory DIR` | move all sources into DIR |
| `-T`, `--no-target-directory` | take DEST literally |
| `-p`, `--parents` | create missing parent directories (or the target directory) |
| `-f`, `--force` | replace existing destination files |
| `-i`, `--interactive` | ask before replacing; no answer means no |
| `-b`, `--backup` | keep replaced files as `NAME~`, or the first free `NAME.~N~` |
| `-S SUFFIX`, `--suffix SUFFIX` | backup suffix (default `~`) |
| `-u`, `--update` | replace only with a newer source |
| `--outside-links leave\|move` | hardlinks outside the sources (default `leave`) |
| `--verify` | re-read every copy from disk before deleting its source |
| `--dry-run` | report what a real run would do, change nothing |
| `-v`, `--verbose`; `--debug` | more messages (`--debug` needs `-v`) |
| `-q`, `--quiet` | errors only, no summary |
| `--no-progress` | no progress bar |
| `--json` | JSON report on stdout |

## How a move works

Same filesystem: `rename` only. Nothing is copied; an existing destination
directory is merged entry by entry.

Across filesystems, for each entry:

1. copy under a temporary name readable only by the owner, then apply owner,
   permissions (setuid/setgid included), times and extended attributes;
2. check the copy: same size, source unchanged while copying;
3. give it its final name, never replacing an entry that appeared meanwhile;
4. every 1,000 entries or 512 MiB, flush the destination filesystem (`syncfs`),
   check each source once more, then delete the sources.

On a failure the source stays and the copy is rolled back, backup included. On
Ctrl+C or `kill`, every file exists at the source, the destination or both, no
temporary file is left, and the summary is printed (exit status 130 or 143).

Symlinks are moved as symlinks. Empty directories and FIFOs are recreated, devices
too as root. Sockets stay at the source. Sparse files are written out in full.

`--verify` hashes each source while copying and re-reads the copy from disk after
the flush; on a mismatch the source is kept. On tmpfs, NFS, FUSE and ZFS the page
cache may not be bypassed.

## Existing destinations

| Option | An existing destination file is |
|--------|---------------------------------|
| none | skipped with a warning (exit status 2) |
| `-f` | replaced |
| `-b` | moved to `NAME~` (or the first free `NAME.~N~`), then replaced |
| `-u` | replaced only if the source is newer, otherwise left and reported as up to date |
| `-i` | replaced only on `y` (one question per hardlink group) |

`-b` and `-u` combine with each other and with `-f` or `-i`. A directory is never
replaced by a file or the other way round, and nothing created earlier in the same
run is replaced.

## Hardlinks

Links of one file inside the moved sources stay links of one file. Across
filesystems a hardlinked file moves with all its inside links or not at all.

Links outside the sources, e.g. `downloads/x` while moving `media/` with
`media/x` linked to it:

- `--outside-links=leave` (default): they stay where they are. Across filesystems
  the moved copy no longer shares data with them; these files are listed in the
  report. No filesystem scan.
- `--outside-links=move`: they are found by scanning the source filesystem and
  moved to the same path relative to the destination filesystem root, possibly
  outside DEST:

```bash
# /mnt/ssd/data/downloads/file.txt and /mnt/ssd/data/media/file.txt are one file
smv --outside-links=move /mnt/ssd/data/media /mnt/hdd/data/media
# -> /mnt/hdd/data/media/file.txt and /mnt/hdd/data/downloads/file.txt, still linked
```

A link inside another source of the same command moves with that source. Links
that would land on different destination filesystems get one copy per filesystem.

## Output

Messages go to stderr; actions, the progress bar and the summary to stdout:

```
Moved 4500 entries, 13.7 MiB copied, 500 hardlink groups; 0 skipped, 0 failed
```

`--json` prints only this document on stdout. With several sources: totals,
`"source": null`, and one document per source under `moves`.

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

`status`: `ok`, `partial`, `failed`, `error` (could not start), `interrupted`.
`method`: `copy`, `rename`, `mixed`.

## Exit status

| Code | Meaning |
|------|---------|
| 0 | everything moved (up-to-date entries included) |
| 1 | something failed, or invalid command; failed entries stayed at the source |
| 2 | some entries skipped, nothing failed |
| 130, 143 | interrupted by SIGINT, SIGTERM |

## Known limits

- Not preserved: change time, birth time, `chattr` flags, extended attributes of
  directories, sparseness.
- Before Linux 5.8, `syncfs` does not report write-back errors.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE).
