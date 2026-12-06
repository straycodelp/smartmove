# Changelog

Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions: [Semantic Versioning](https://semver.org/); before 1.0 a minor version
may change behaviour.

## [Unreleased]

## [0.5.3] - 2026-12-06

### Fixed

- On a FUSE destination (mergerfs, sshfs, rclone...), sources could be
  deleted while their copies were still only in memory: `syncfs` does not ask
  most FUSE servers to write anything out. Each copy, and each new directory
  on its path, is now `fsync`ed first.
- A signal right after a destination directory was created could leave it
  with mode 0700.

## [0.5.2] - 2026-12-06

### Fixed

- A signal during the last cleanup of a cross-filesystem move no longer leaves
  created directories with mode 0700 or temporary files behind.

## [0.5.1] - 2026-12-04

### Added

- `smv.pyz` with each GitHub release: the whole program in one file, run
  with `python3 smv.pyz`.

### Changed

- Fewer system calls per moved entry: seven fewer `lstat` for a small file.

### Fixed

- `--help` and `--version` work on systems other than Linux, as documented.
- Checking the operands takes linear time in the number of sources.

## [0.5.0] - 2026-12-04

### Added

- `--reflink[=always|auto]`: the names of a hardlink group become reflinked
  copies at the destination
  ([#1](https://github.com/straycodelp/smartmove/issues/1)).

### Changed

- Taking back a copy removes only the entry the run created, and only while
  the backup it replaced still exists; anything else is left in place.

## [0.4.0] - 2026-12-03

### Added

- `-f`, `-b`/`-S`, `-u`, `-i`: conflict handling, as in `mv`.
- Several sources, `-t`, `-T`.
- `--outside-links {leave,move}`.
- `--verify`: re-read copies from disk before deleting the sources.
- `--json` report and an end-of-run summary.
- Hardlinks that cannot all be linked at the destination (several mounts,
  branches of a mergerfs pool) get one copy per filesystem, with a warning.
- Specification of the behaviour: [docs/SPEC.md](docs/SPEC.md).

### Changed

- Existing destination files are skipped unless `-f`, `-b`, `-u` or `-i` is given.
- Hardlinks outside the sources stay in place unless `--outside-links=move`.
- Same filesystem: moving onto an existing directory merges the two.
- Exit status: 2 when entries were skipped; 1 for usage errors; 130, 143 and
  129 when interrupted by SIGINT, SIGTERM and SIGHUP.
- Warnings are shown without `-v`.
- One line per action only with `-v`; without it, a dry run says so in its first
  line.
- Sources are deleted only after the destination filesystem has been flushed
  (`syncfs`, every 1000 entries or 512 MiB).
- The filesystem-wide `find` runs only with `--outside-links=move`, and only when
  a hardlinked file has links outside the sources.

### Removed

- `--comprehensive`, `--source-scope`, `--no-hardlink-scan`.

### Fixed

- Files on another filesystem with the same inode number were treated as
  hardlinks and overwritten.
- Empty directories were deleted instead of moved.
- Symlinks were followed and copied as files; broken symlinks were left behind.
- Failures exited with status 0.
- Unreadable subdirectories were skipped silently.
- A source was deleted before its copy was on disk; an interrupted copy could
  leave a partial file under the final name.
- A source changed after being copied was deleted with the new data.
- setuid and setgid bits were lost.
- Directories lost owner, permissions and modification time.
- Names with newlines or non-UTF-8 bytes broke hardlink detection.
- Hardlinked data was counted once per link in the free-space check.
- The hardlink scan failed on any unreadable directory of the filesystem, or on
  a file deleted while it ran.
- A source or destination that could not be looked up (no search permission)
  was reported as missing.
- A destination file that is a mount point failed to be replaced while a dry
  run reported it as replaced.
- Under sudo, `-p` gave only the deepest created directory to the invoking
  user; its new parents stayed owned by root. Without sudo, created directories
  lost the group of a setgid parent.
- Files could be written through symlinks in the destination tree, possibly
  outside DEST.
- `.` or `..` as a source moved its content into DEST itself or above it.
- Without root, a setuid file of another user became setuid to whoever moved it.
- A source holding a mount of the destination was copied into itself without end.

## [0.3.0] - 2026-06-07

### Added

- `--source-scope`: scan for hardlinks only inside the source.
- `--no-hardlink-scan`: no hardlink detection.
- Filesystem detection before the scan: skipped on FAT and exFAT, a
  warning on NTFS; `fuseblk` mounts resolved with `blkid`.

### Changed

- Root is no longer required.
- Dependencies locked in `uv.lock`.

## [0.2.0] - 2025-09-21

### Added

- Progress bar with rate and ETA, Unicode or ASCII.
- `--no-progress`, `-v`, `--version`.

### Changed

- Python package with `core` and `utils` modules; imports changed.
- `-v` disables the progress bar.

[Unreleased]: https://github.com/straycodelp/smartmove/compare/v0.5.3...HEAD
[0.5.3]: https://github.com/straycodelp/smartmove/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/straycodelp/smartmove/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/straycodelp/smartmove/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/straycodelp/smartmove/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/straycodelp/smartmove/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/straycodelp/smartmove/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/straycodelp/smartmove/releases/tag/v0.2.0
