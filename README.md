# SmartMove [![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=smartmove) [![Coverage](https://sonarcloud.io/api/project_badges/measure?project=smartmove&metric=coverage)](https://sonarcloud.io/summary/new_code?id=smartmove)

Cross-filesystem file mover with hardlink preservation. Moves files and directories between different filesystems while maintaining hardlink relationships that would otherwise be broken by standard tools.

## Features

- **Dual hardlink preservation** - solves cross-scope and cross-filesystem hardlink breakage
- **Progress reporting** with Unicode/ASCII fallback, rate display, and ETA
- **Automatic detection** of same vs cross-filesystem moves
- **Single-pass scanning**: a filesystem-wide `find -xdev` runs only when some hardlink lives outside the moved directory
- **Dry-run mode** for safe preview of operations
- **Unix-style interface** similar to `mv` command
- **Proper ownership** and permission preservation
- **Empty directory cleanup** after successful moves
- **Never overwrites** existing destination files unless `--force` is given
- **Symlinks, empty directories and FIFOs** are recreated as-is

## Installation

```bash
pipx install git+https://github.com/straycodelp/smartmove.git
sudo ln -sf ~/.local/bin/smv /usr/local/bin/smv
```

The symlink ensures `sudo` can access the command while keeping the package isolated.

## Usage

```bash
# Basic syntax (like mv)
sudo smv SOURCE DEST [options]
sudo smv SOURCE... DIRECTORY [options]
sudo smv -t DIRECTORY SOURCE... [options]

# Examples
sudo smv "/mnt/ssd/movie" "/mnt/hdd/movie" --dry-run
sudo smv "/mnt/ssd/documents" "/mnt/hdd/backup/" -p
sudo smv /mnt/ssd/movies/*.mkv /mnt/hdd/movies/
sudo smv "/mnt/fast/media" "/mnt/slow/archive" --verbose
sudo smv "/mnt/mergefs/dataset" "/mnt/archive" --comprehensive --verbose
```

With several sources the destination must be an existing directory (or is created
with `-p`). Every source is moved even if another one fails; the exit status is the
worst one. All operands are checked before anything moves: a missing target, a
source given twice, a directory moved into itself or a source and destination that
are the same file are refused up front.

**Options:**
- `-t, --target-directory DIRECTORY` - Move all sources into DIRECTORY
- `-T, --no-target-directory` - Treat DEST literally: `smv -T src/photos dst/photos` merges into `dst/photos` instead of creating `dst/photos/photos`
- `-p, --parents` - Create parent directories (or the target directory) as needed
- `--dry-run` - Preview actions only
- `--comprehensive` - Scan all mounted filesystems for hardlinks (slower)
- `-v, --verbose` - Show detailed progress messages
- `--debug` - Enable debug logging (requires --verbose)
- `-q, --quiet` - Suppress output except errors
- `--no-progress` - Disable progress display
- `--source-scope` - Only consider hardlinks inside the source directory (never scans the filesystem)
- `--no-hardlink-scan` - Never scan the filesystem for hardlinks outside the source (use on slow/incompatible filesystems like NTFS); links inside the source are still preserved
- `-f, --force` - Overwrite existing destination files (directories are never replaced)
- `-i, --interactive` - Ask before overwriting; no answer means no (not with `-f`)
- `-b, --backup` - Rename an existing destination file to `NAME~` before overwriting it
- `-S, --suffix SUFFIX` - Backup suffix (default `~`)
- `-u, --update` - Overwrite only if the source is newer; otherwise leave it in place
- `--verify` - Re-read each copied file from disk and compare its hash with the source before deleting the source (slower)
- `--json` - Print only a JSON report on stdout (warnings and errors still go to stderr)
- `--version` - Show version information

## Progress Display

SmartMove shows progress for directory operations:

```bash
# Default: Progress bar with Unicode support
[████████████░░░░░░░░] 60% 1,200/2,000 1.2k/s ETA 0:45

# ASCII fallback for basic terminals
[============>       ] 60% 1,200/2,000 1.2k/s ETA 0:45
```

Progress respects verbosity settings:
- Default: Progress bar only
- `--verbose`: Progress bar + detailed logs  
- `--verbose --no-progress`: Detailed logs only
- `--quiet`: Silent operation

## Safety Guarantees

SmartMove deletes the source only when it is sure the destination is complete:

1. Each file is copied under a temporary name and ownership and permissions are
   applied (owner first, so setuid/setgid bits survive).
2. The copy is verified: its size must match, and the source must not have changed
   while it was being copied.
3. The file gets its final name, without ever replacing an existing file.
4. Every 1,000 entries (or 512 MiB), the destination filesystem is flushed to disk
   with `syncfs`. Only after a successful flush are the sources of that batch removed.

If any step fails, the source is left untouched and no partial file remains at the
destination. Hardlink groups are all-or-nothing: either every link is recreated or
none is. If the move is interrupted (Ctrl+C, `kill`), every file still exists intact
at the source, at the destination, or at both; re-running reports the duplicates as
conflicts instead of overwriting them.

Writeback errors are reported by `syncfs` on Linux 5.8 and later; on older kernels a
disk error during the flush may go unnoticed.

With `--verify`, the source is hashed (BLAKE2b) while it is copied; after the flush
each destination is dropped from the page cache and **re-read from disk**, and its
hash must match before the source is deleted. On a mismatch the source is kept, the
bad copy is removed and a `--backup` is put back. This reads every file one more
time, so it is slower; it has no effect on same-filesystem moves, which copy nothing.
Dropping the cache is advisory: on tmpfs, NFS, FUSE or ZFS the read-back may still be
served from a cache, so treat `--verify` as best effort there.

Just before a source is deleted it is checked again (same inode, size, modification
and change time). If anything wrote to it, or replaced it, after it was copied, the
source is kept and the copy is rolled back. Within one run SmartMove never
overwrites, or uses as a backup name, anything that same run has just created (like
`mv`), so two sources with the same name cannot destroy each other.

Symlinks, FIFOs and (as root) character and block devices are recreated as-is.
Sockets are reported and left in place. When hardlinks would land on different
filesystems at the destination (e.g. a mount point inside the destination tree), one
copy is made per filesystem and links are kept within each, with a warning.

### Existing destinations

Existing files at the destination are **never overwritten by default**. SmartMove
logs a warning, leaves the source in place and continues with everything else:

```
WARNING - Destination exists, skipped: /mnt/hdd/movie/file.mkv (use --force to overwrite)
```

To replace existing files, like `mv`:

| Option | Behaviour on an existing destination file |
|--------|-------------------------------------------|
| *(none)* | skipped with a warning, source left in place (exit status 2) |
| `-f` | replaced |
| `-b` | renamed to `NAME~` (or `-S` suffix), then replaced; if the replacement fails the backup is put back |
| `-u` | replaced only if the source is newer; otherwise the source stays where it is and the entry is reported as *up to date* (not a conflict, exit status 0) |
| `-i` | asks on the terminal; "no" or no answer skips it (one question per hardlink group) |

`-b` and `-u` can be combined with each other and with `-f` or `-i`. A hardlink group
is all-or-nothing: if any of its destinations is skipped, none is replaced. A
directory is never replaced by a file (or vice versa), whatever the options.

Moving into an existing directory merges the two trees.
On the same filesystem the merge uses `rename` only: subdirectories missing at the
destination are moved in one step, existing ones are merged entry by entry, and no
data is ever copied.

### Summary and JSON report

Every run ends with a one-line summary (omitted with `--quiet`):

```
Moved 4500 entries, 13.7 MiB copied, 500 hardlink groups; 0 skipped, 0 failed
```

With `--json`, stdout contains only a JSON document, for scripts and monitoring:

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
  "skipped": [{"path": "/mnt/hdd/movie/a.mkv", "reason": "Destination exists"}],
  "failed": [],
  "error": null
}
```

`status` is `ok`, `partial` (only skipped conflicts), `failed` or `error` (the move
could not start). With several sources the document has the same keys with totals,
`source` is `null`, and `moves` holds one such report per source. `method` is `rename` for same-filesystem moves, where
`entries_moved` counts rename operations (a whole directory renamed at once counts
as one).

### Exit status

| Code | Meaning |
|------|---------|
| `0` | Everything was moved |
| `1` | Errors occurred; the affected items were left at the source |
| `2` | Some items were skipped because of destination conflicts; nothing failed |

## Why SmartMove?

SmartMove solves **two critical hardlink problems** that standard tools can't handle:

### Problem 1: Cross-Scope Hardlinks
```bash
# Setup on the SSD: hardlinks span directories (e.g. downloads + media library)
mkdir -p /mnt/ssd/data/{downloads,media}
echo "content" > /mnt/ssd/data/downloads/file.txt
ln /mnt/ssd/data/downloads/file.txt /mnt/ssd/data/media/hardlink.txt
stat -c "Links: %h" /mnt/ssd/data/downloads/file.txt  # Shows: Links: 2

# rsync only transfers the given directory, so the relationship is lost
rsync -aH /mnt/ssd/data/media/ /mnt/hdd/data/media/
stat -c "Links: %h" /mnt/hdd/data/media/hardlink.txt   # Shows: Links: 1 (broken!)

# SmartMove also finds the link outside the moved directory
sudo smv /mnt/ssd/data/media /mnt/hdd/data/media -p
stat -c "Links: %h" /mnt/hdd/data/downloads/file.txt   # Shows: Links: 2 (preserved!)
```

Note that the link outside the moved directory (`downloads/file.txt`) is moved too:
it is recreated at the same path relative to the destination filesystem and removed
from the source. Use `--source-scope` if you only want links inside the moved
directory to be considered.

### Problem 2: Cross-Filesystem Hardlinks
```bash
# mv breaks hardlinks when crossing filesystem boundaries
mv /mnt/ssd/files /mnt/hdd/files  # Hardlinks become separate copies

# SmartMove preserves hardlinks across filesystem boundaries
sudo smv /mnt/ssd/files /mnt/hdd/files  # Hardlinks maintained
```

**Root cause:** Standard tools either ignore hardlinks outside the moved directory or break them when crossing filesystems. Even `rsync -H` only preserves hardlinks within the transferred file set, missing cross-scope hardlinks.

### Filesystem Auto-Detection

SmartMove automatically detects the source filesystem type before scanning:

- **vfat / fat32 / exfat** — no hardlink support by spec → scan skipped automatically
- **ntfs** — hardlinks possible but rare; full-mount scan is slow on ntfs-3g → warning shown with suggestions
- **ext4 / btrfs / xfs / zfs** — full hardlink support → normal scan

### Scanning Modes

SmartMove first walks the source once. A file's link count (`st_nlink`) is the exact
number of its hardlinks on that filesystem, so when every link of a file is found
inside the source, no filesystem-wide scan is needed. A scan only runs when some
hardlinked file also has links **outside** the moved directory.

**Default:** when needed, scans the source filesystem with `find -xdev`
- Optimal for typical single-drive to single-drive moves

**Comprehensive (`--comprehensive`):** when needed, scans from the source mount
point across nested mounts
- For complex storage setups (e.g., MergerFS pools)

**`--source-scope` / `--no-hardlink-scan`:** never scan the filesystem
- Links inside the moved directory are still preserved
- Links outside it stay where they are (the data stays there too)

### MergerFS Compatibility
SmartMove operates on underlying filesystems. File timestamps may change which version MergerFS displays, but hardlink preservation remains intact. Use `--comprehensive` for complex storage pools or multi-drive setups.

## Requirements

- Python 3.10+, Unix/Linux system
- Root privileges (for ownership preservation)
- No external dependencies

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing, and contribution guidelines.

## License

MIT License - see LICENSE file for details.