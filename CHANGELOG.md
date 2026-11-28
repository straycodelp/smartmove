# Changelog

All notable changes to SmartMove are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/) (while below 1.0, minor versions may
change behaviour).

## [0.4.0] - Unreleased

This release fixes several cases where SmartMove could **lose or corrupt data**.
Upgrading is strongly recommended. Read *Behaviour changes* first: some defaults
are now safer and scripts that relied on the old ones need a flag.

The behaviour is now specified rule by rule in [docs/SPEC.md](docs/SPEC.md), and
every rule is verified by tests on real filesystems.

### Behaviour changes (read before upgrading)

- **Hardlinks outside the moved sources are no longer moved by default.**
  `--outside-links=leave` (new default) leaves them in place, needs no
  filesystem-wide scan, and lists the affected files in the report. The old
  behaviour, which moved them under the destination filesystem's root (outside
  DEST), is `--outside-links=move`.
- **`--comprehensive`, `--source-scope` and `--no-hardlink-scan` were removed**;
  using them is an error that says what to use instead.
- **Existing destination files are no longer overwritten by default.** They are
  skipped with a warning and left at the source. Use `-f/--force` to overwrite,
  or the new `-b`, `-u`, `-i` options. A directory is never replaced by a file
  (or vice versa).
- **Exit status 2** means "completed, but some items were skipped because of
  conflicts". Status 1 still means errors; 0 means everything was moved.
  Previously failures could exit with 0.
- **Warnings are shown by default** (they were hidden unless `-v` was given).
  `-q` still shows errors only.
- **Every run prints a one-line summary** at the end (not with `-q`).
- **Moving into an existing directory on the same filesystem merges** the two
  trees. Previously the source was nested inside (`dest/photos/photos`).
- **Interrupted runs** (SIGINT, SIGTERM) exit with 130 / 143 and print the
  summary (JSON status `interrupted`); no further source is started.
- **Usage errors exit with 1** (argparse used 2, which now means "skipped").
- **`--dry-run` reports exactly what the real run would do**, including
  conflicts between several sources, backups and counters.
- Moving a directory into itself, or a file onto another link of the same
  file, is refused before anything is touched. So are a source given twice and
  a source that lies inside another source of the same call.
- The automatic retry after a permission error (wait 0.1 s, try again) was
  removed.

### Fixed — data loss and silent incompleteness

- `--comprehensive` (and a filesystem mounted inside the source) could treat
  unrelated files on another filesystem with the same inode number as
  hardlinks, **overwriting and deleting them**. Hardlinks are now identified by
  device *and* inode, and every candidate is re-checked before use.
- **Empty directories were deleted** instead of moved.
- **Symlinks were followed** and copied as regular files; broken symlinks and
  symlinks to directories were left behind. They are now moved as symlinks.
  FIFOs and (as root) character/block devices are recreated; sockets are
  reported and left in place.
- Errors during a directory move were logged but **the command exited with 0**.
- Unreadable subdirectories were **silently skipped**; they are now reported.
- With `--no-hardlink-scan`, one link of a hardlinked file **stayed behind**
  while the move reported success.
- A source was deleted **without waiting for the copy to reach the disk**, and an
  interrupted copy could leave a partial file under the final name.
- **setuid/setgid bits were lost** (ownership was applied after permissions).
- Directories got the invoking user's owner and default permissions instead of
  the source directory's owner, mode and modification time.
- File names containing newlines or non-UTF-8 bytes broke hardlink detection.
- A source modified (appended to, or replaced by an editor's atomic save)
  after it had been copied but before it was deleted **lost the new data**.
  Sources are now re-checked right before deletion.
- New in this release, fixed before it shipped: with `--backup`, a file named
  like a backup (`x~`) moved earlier in the same run could be overwritten by
  the backup of `x`; several sources with the same name could overwrite each
  other with `-f`/`-u`/`-b`. Nothing created by the current run is ever
  overwritten or used as a backup name.
- Temporary copies were briefly readable by other users (umask permissions);
  they are now created `0600`.
- Behind a same-device bind mount a hardlink was found under two paths and
  moved twice; directory entries are now de-duplicated. Hardlink candidates
  must also agree on size, modification time and mode (filesystems with
  non-unique inode numbers).
- With several sources, a hardlink living inside another source was moved to
  a path under the destination filesystem root instead of that source's
  destination.
- An empty path operand (e.g. `-t ''`) was treated as `/`.

### Added

- `--outside-links {leave,move}` (see Behaviour changes).

- `-b/--backup` with `-S/--suffix` (default `~`): keep the replaced file; the
  backup is put back if the replacement fails. Unlike `mv`, a backup never
  destroys anything: if `NAME~` is already taken, the first free `NAME.~N~`
  is used.
- `-u/--update`: replace only if the source is newer; otherwise leave it in
  place (reported as *up to date*, not as a conflict).
- `-i/--interactive`: ask before overwriting (no answer means no).
- `--verify`: hash the source while copying and re-read every copy from disk
  after it has been flushed, before deleting the source.
- `--json`: machine-readable report on stdout.
- Several sources (`smv A B C DIR/`), `-t/--target-directory` and
  `-T/--no-target-directory`, like `mv`.

### Changed

- Every copy is written under a temporary name, verified (size, source not
  modified meanwhile) and only then given its final name, without ever
  replacing a file that appeared in the meantime.
- Sources are deleted in batches after one `syncfs` of the destination
  filesystem (every 1,000 entries or 512 MiB). An interruption can leave
  duplicates, never missing data.
- Hardlinks that land on different filesystems at the destination get one copy
  per filesystem, with links kept within each.

### Performance

- The source is walked once. The filesystem-wide `find` scan, which can take
  minutes on large disks, now only runs when a hardlinked file also has links
  outside the moved directory. Cold-cache benchmark (3,000 files and 500
  hardlink groups, on a filesystem holding 200,000 other files): 3.3 s → 2.1 s.
  Moves without hardlinks are slightly slower than in 0.3.0 because SmartMove
  now waits until the data is on disk before deleting the source.
- The space check no longer counts hardlinked data once per link.

## Earlier versions

See the [GitHub releases](https://github.com/straycodelp/smartmove/releases)
for 0.3.0 and before.

[0.4.0]: https://github.com/straycodelp/smartmove/compare/v0.3.0...HEAD
