# SmartMove behaviour specification

This document defines what `smv` does. Every rule has an identifier; the tests
that verify a rule are marked `@pytest.mark.spec("RULE-ID")`, and
`tests/test_spec_coverage.py` fails when a rule has no test or when `--help`
and this document disagree on the options.

Rules are written in the present tense: "is moved" means "must be moved";
"never" means "under no option".

## 0. Terms

- **Source**: a path given as SOURCE. **Destination**: where a source ends up.
- **Entry**: anything in a directory: regular file, directory, symlink, FIFO,
  character or block device, socket.
- **Hardlink group**: all directory entries of one regular file (one inode).
  An **inside link** lies within a source tree; an **outside link** does not.
- **Run**: one invocation of `smv`, possibly with several sources.
- **Conflict**: a destination path that is already taken.
- **Skipped**: left at the source because of a conflict or a "no" answer.
  **Failed**: left at the source because of an error. **Up to date**: left at
  the source on purpose by `-u`.

## 1. Operands (OPER)

- **OPER-01** `smv SOURCE DEST`: if DEST is an existing directory (a symlink to
  a directory counts), or ends with `/`, the source moves to `DEST/NAME`
  (NAME = last component of SOURCE); otherwise it moves to `DEST`.
- **OPER-02** `smv SOURCE... DIRECTORY` (two or more sources) and
  `smv -t DIRECTORY SOURCE...`: every source moves to `DIRECTORY/NAME`.
- **OPER-03** `-T`: DEST is always taken literally, even if it is an existing
  directory (so a directory source is merged into DEST itself). `-T` with more
  than one source, or together with `-t`, is a usage error.
- **OPER-04** `-p`: missing parent directories of the destination (with several
  sources or `-t`: the target directory itself) are created, owned by the
  invoking user (`SUDO_UID`/`SUDO_GID` under sudo). Without `-p` a missing
  parent or target directory is an error.
- **OPER-05** A source that is a symlink is moved as a symlink; it is never
  followed. A symlink inside a source tree is never followed either.
- **OPER-06** Before anything is touched, the run is refused (exit 1, nothing
  changed) when:
  a) an operand is empty;
  b) a source does not exist or cannot be looked up (with several sources: only that source fails,
     the others are moved; see EXIT-03);
  c) a source is given twice, or lies inside another source of the run;
  d) a directory would move into itself or into one of its subdirectories,
     also through a mount inside it that shows the destination;
  e) source and destination are the same file (same inode);
  f) with several sources or `-t`, the target is missing (without `-p`), cannot
     be looked up, or is not a directory;
  g) the last component of a source is `.` or `..`, or the source is `/`.

  d) and e) are checked for every source before the first one moves. `..` in an
  operand is applied after the symlinks before it, as the kernel does.
- **OPER-07** Several sources are processed in the order given. A failure or
  conflict in one source does not stop the others.

## 1b. Options

Every option the command accepts, with the rules that define it.

| Option | Meaning | Rules |
|--------|---------|-------|
| `-t`, `--target-directory DIRECTORY` | move all sources into DIRECTORY | OPER-02 |
| `-T`, `--no-target-directory` | take DEST literally | OPER-03 |
| `-p`, `--parents` | create missing parent or target directories | OPER-04 |
| `-f`, `--force` | replace existing destination files | CONFL-04 |
| `-i`, `--interactive` | ask before replacing | CONFL-07, DRY-03 |
| `-b`, `--backup` | keep replaced files as backups | CONFL-05 |
| `-S`, `--suffix SUFFIX` | backup suffix (default `~`) | CONFL-05 |
| `-u`, `--update` | replace only with a newer source | CONFL-06 |
| `--outside-links {leave,move}` | what to do with outside links (default `leave`) | LINK-04, LINK-05 |
| `--verify` | re-read copies from disk before deleting sources | VERIFY-01, VERIFY-02 |
| `--dry-run` | show what would be done, change nothing | DRY-01, DRY-02, DRY-03 |
| `-v`, `--verbose` | informational messages, one line per action | OUT-02 |
| `--debug` | debug messages (with `-v`) | OUT-02 |
| `-q`, `--quiet` | errors only, no summary | OUT-02 |
| `--no-progress` | no progress bar | OUT-02 |
| `--json` | a JSON report on stdout | OUT-04 |
| `--version` | print the version | OUT-05 |
| `-h`, `--help` | print the options | OUT-05 |

## 2. Move strategy (METHOD)

- **METHOD-01** Source and destination on the same mount: the move is done
  with `rename` only; no data is copied and inodes are unchanged.
- **METHOD-02** Different filesystems: entries are copied, verified, made
  durable and only then deleted at the source (section 7).
- **METHOD-03** Two mounts of one filesystem (e.g. bind mounts) count as
  different filesystems: `rename` cannot cross them. In a same-mount merge, an
  entry whose destination lies on another mount (a mount point inside DEST) is
  moved by METHOD-02. Its links outside that entry are outside links (LINK-04),
  also with `--outside-links=move`.

## 3. Entry types (ENTRY)

- **ENTRY-01** Regular files, directories (including empty ones) and symlinks
  (including broken ones and symlinks to directories) are moved.
- **ENTRY-02** FIFOs are recreated. Character and block devices are recreated
  when running as root; without root they fail and stay at the source.
- **ENTRY-03** Sockets are renamed on the same filesystem; across filesystems
  they fail and stay at the source (a socket cannot be copied).
- **ENTRY-04** A directory that cannot be read, or lies deeper than the
  system path limit (PATH_MAX), fails and its content stays at the source; the
  rest of the tree is moved.
- **ENTRY-05** Emptied source directories are removed, deepest first. A source
  directory that still holds skipped, up-to-date or failed entries stays.
- **ENTRY-06** Names are arbitrary bytes: spaces, tabs, newlines and non-UTF-8
  bytes are handled like any other name.
- **ENTRY-07** What the destination filesystem cannot hold fails with the
  reason and stays at the source (for example symlinks, FIFOs, devices and
  hardlink groups on FAT); everything else, regular files in particular, is
  moved. A name is always claimed without replacing anything (SAFE-01), also
  on filesystems without hardlinks.

## 4. Metadata (META)

- **META-01** Regular files keep content, permission bits (including
  setuid/setgid/sticky), owner and group (as root), modification and access
  time, and extended attributes where the destination supports them.
- **META-02** Directories created by the move keep the source directory's
  permission bits, owner and group (as root) and modification time, also when
  the move is interrupted. A destination directory that already existed keeps
  its own metadata.
- **META-03** Symlinks keep their target, owner and group (as root) and
  modification time. FIFOs and devices keep permission bits, owner, group,
  times and (devices) major/minor numbers.
- **META-04** Without root, owner and group cannot be preserved for entries
  owned by someone else: a warning is shown and the move goes on. Where they
  are not preserved, setuid and setgid are dropped from files.
- **META-05** Not preserved: change time (ctime), birth time, file flags
  (`chattr`), extended attributes of directories and sparseness (sparse files
  are written out in full).
- **META-06** On the same filesystem (METHOD-01) all metadata is preserved,
  because the entries themselves are renamed.

## 5. Hardlinks (LINK)

- **LINK-01** Two entries are links of one file only if they have the same
  device and inode number **and** the same size, modification time and mode.
  The same entry seen through two paths (e.g. a bind mount) counts once.
- **LINK-02** Across filesystems, inside links of one group are recreated as
  links of one new file, all or nothing: if any of them cannot be placed, none
  of the group's entries is moved. Two links that would get the same name, or
  one that would lie inside another, are such cases.
- **LINK-03** On the same filesystem every link is renamed on its own and stays
  a link of the same file wherever it ends up (nothing is copied, so the link
  cannot break).
- **LINK-04** Outside links, default `--outside-links=leave`: they are not touched and keep the original data
  (their existence is known from `st_nlink`, without any scan).
  Across filesystems the moved inside links then belong to a new file, so the
  link between them and the outside links is broken: each such group is listed
  in `outside_links` of the report (the source path of one of its moved
  links), one summary warning suggests `--outside-links=move`, and the exit
  status is unchanged. On the same filesystem nothing is reported, because
  renamed links stay links (LINK-03). No filesystem-wide scan is ever needed
  in this mode.
- **LINK-05** `--outside-links=move`: outside links on
  the source filesystem are found with a filesystem-wide scan and moved too, to
  the same path relative to the root of the destination filesystem (they may
  therefore end up outside DEST). The scan only runs when a file has more links
  (`st_nlink`) than were found inside the sources. Directories the scan cannot
  read are skipped with one warning; links in them are not found and stay in
  place, as in LINK-04. Entries that vanish during the scan are skipped with
  one warning. Any other scan failure stops the move before anything is
  touched.
- **LINK-06** An outside link that lies inside another source of the same run
  is moved to that source's destination, and that source is then reported as
  already moved.
- **LINK-07** If the links of a group would land on different destination
  filesystems (a mount point inside the destination), one copy is made per
  filesystem, links are kept within each, and a warning is shown. Two mounts
  of one filesystem count as two: a link cannot join them (METHOD-03). A link
  the destination refuses as cross-device (EXDEV, e.g. between the branches of
  a mergerfs pool) gets its own copy too, with a warning.

## 6. Conflicts (CONFL)

- **CONFL-01** A directory is never replaced by a non-directory, nor a
  non-directory by a directory, whatever the options: that entry (with its
  subtree) is skipped. The same applies when a parent of the destination
  path is not a directory; below DEST a symlink is not one, even to a
  directory, and is never followed. The same holds below the destination of
  another source (LINK-06) and, for outside links (LINK-05), below the root of
  the destination filesystem.
- **CONFL-02** Moving a directory onto an existing directory merges them: each
  entry is handled by the rules of this section, in name order within each
  directory.
- **CONFL-03** An existing destination file (any non-directory) is, by
  default, skipped with a warning that suggests `--force`.
- **CONFL-04** `-f`: it is replaced.
- **CONFL-05** `-b`: it is first renamed to `NAME~` (`-S SUFFIX` changes the
  suffix); if that name is taken by anything, the first free `NAME.~N~`
  (N = 1, 2, ...) is used, so a backup never destroys anything. The name
  is claimed atomically, so a name appearing meanwhile is never overwritten.
  If the replacement or a later step of
  the same group fails, the backup is put back. A backup name longer than the
  destination filesystem allows is a conflict.
- **CONFL-06** `-u`: it is replaced only if the source's modification time is
  later; otherwise the source stays where it is and is reported as up to date
  (not a conflict).
- **CONFL-07** `-i`: the user is asked on stderr and answers on stdin; only
  `y` or `yes` replaces; any other answer or no answer skips. A hardlink group
  is asked once. `-f` and `-i` together are a usage error.
- **CONFL-08** `-b` combines with `-f`, `-u` and `-i`; `-u` combines with `-f`
  and `-i`. Order of evaluation: `-u` first (up to date: no question), then
  `-i`, then replacement (with backup if `-b`).
- **CONFL-09** An entry created by the same run (moved there, or a backup) is
  never replaced and never used as a backup name, whatever the options: such a
  conflict is skipped. This holds under any of its names: where the
  destination ignores letter case, `Photo` and `photo` are one entry. The
  warning says to rename one and move it again.
- **CONFL-10** Source and destination that are the same file (another link of
  the same inode) are a conflict, never a replacement.
- **CONFL-11** A destination file that is a mount point (e.g. a bind-mounted
  file) cannot be replaced, whatever the options: it is skipped.

## 7. Safety and durability (SAFE)

- **SAFE-01** A copy is first written under a temporary name in the
  destination directory, readable by its owner only, then given the source
  permissions and its final name. The final name never replaces an entry that
  appeared in the meantime.
- **SAFE-02** A copy is checked before it is committed: its size must match
  and the source must not have changed while it was copied.
- **SAFE-03** Sources are deleted in batches (at most 1000 entries or 512 MiB):
  first the destination filesystem is flushed (`syncfs`); only if the flush
  succeeds are the batch's sources deleted. A failed write is reported by the
  flush also when another process has already been told about it. On FUSE
  filesystems (e.g. ntfs-3g) with Linux before 5.17 the flush does not reach the
  filesystem process: the data is only handed over to it.
- **SAFE-04** Right before deletion every source is checked again (inode, size,
  modification and change time). If it changed since it was copied, it is kept
  and its copy is rolled back.
- **SAFE-05** When anything fails after a copy was committed, the copy is
  removed and a backup is put back; if that is impossible the report says so.
  The same holds for copies not yet flushed when a run stops early (an error, a
  signal, a broken output). An interruption waits until this is done. A
  source that cannot be removed counts as such a failure, unless another link
  of its group was already removed: then the copy is that link's data and stays.
  A source known in advance not to be removable (no write permission on its
  directory, a sticky directory, a mount point) fails before it is copied.
- **SAFE-06** Nothing is ever lost: after any run, interrupted or not, every
  source entry exists intact at the source, at the destination, or at both. The
  only data removed on purpose is a destination file replaced by `-f`, `-u` or
  a "yes" to `-i` without `-b`.
- **SAFE-07** No temporary file is left behind, also after an interruption
  (EXIT-04). After SIGKILL or a power loss, files named `.smartmove-*.tmp` and
  created directories with mode 0700 may remain; SAFE-06 still holds.
- **SAFE-08** Nothing outside the sources, DEST and (only with
  `--outside-links=move`) the destination paths of outside links is created,
  changed or removed.
- **SAFE-09** Before starting, the free space of the destination filesystem must
  exceed the data to copy (hardlinked data counted once) by 10%; otherwise the
  run stops before touching anything. Not applied to same-filesystem moves.

## 8. Verification (VERIFY)

- **VERIFY-01** `--verify`: the source is hashed while it is copied; after the
  flush each copy is dropped from the page cache, re-read and its hash must
  match before the source is deleted. On a mismatch SAFE-05 applies.
- **VERIFY-02** `--verify` has no effect on same-filesystem moves. Re-reading
  from disk is best effort on filesystems that ignore cache dropping (tmpfs,
  NFS, FUSE, ZFS).

## 9. Dry run (DRY)

- **DRY-01** `--dry-run` changes nothing on any filesystem.
- **DRY-02** It reports exactly what a real run with the same options would
  do, assuming no I/O error occurs: same conflicts, same counters (including
  backups and outside links) and the same exit status, also with several
  sources that interact (same names, merged directories, shared hardlinks).
  Known limit: on a destination that ignores letter case or cannot hold an
  entry (ENTRY-07), the dry run may report as moved what the real run skips or
  fails. Paths longer than PATH_MAX fail in both. A group split by EXDEV
  (LINK-07) is not foreseen: the counters match, the warning is only in the
  real run.
- **DRY-03** With `-i` the questions are shown, not asked, and assumed answered
  "yes".

## 10. Output (OUT)

- **OUT-01** Actions, the progress bar and the summary go to stdout; warnings
  and errors go to stderr.
- **OUT-02** Default: warnings and errors, the progress bar (directories across
  filesystems only), the summary line; a dry run first prints
  `DRY RUN - Previewing actions only`. `-v` adds informational messages and
  replaces the progress bar with one line per action; `--debug` (only with
  `-v`) adds debug messages. `-q` shows errors only and no summary.
  `--no-progress` hides the progress bar. `-i` and `--json` also hide it.
- **OUT-03** The summary line reads `Moved N entries, X copied, G hardlink
  groups; S skipped, F failed`, followed by `, U already up to date` and
  `, B backed up` when not zero (`Would move` in a dry run). X is in B, KiB,
  MiB, GiB or TiB, with one decimal above B; a same-filesystem move reads
  `renamed in place` instead of `X copied`.
- **OUT-04** `--json` prints exactly one JSON document on stdout and nothing
  else there, also when the run cannot start or is interrupted. Keys: `status`
  (`ok`, `partial`, `failed`, `error`, `interrupted`), `exit_code`, `source`, `destination`,
  `dry_run`, `method` (`copy`, `rename`, `mixed`), `entries_moved`,
  `bytes_copied`, `hardlink_groups`, `directories_created`,
  `backups_created`, `verified_files`, `up_to_date`, `outside_links`,
  `skipped` and `failed` (lists of
  `{"path", "reason"}`), `error`. With several sources the totals use the same
  keys, `source` is `null`, and `moves` lists one document per source.
- **OUT-05** `--version` prints `SmartMove X.Y.Z`; `--help` documents every
  option of this specification.

## 11. Exit status (EXIT)

- **EXIT-01** 0: everything was moved (up-to-date entries do not count as
  problems).
- **EXIT-02** 2: some entries were skipped, nothing failed.
- **EXIT-03** 1: something failed, the run could not start, or a usage or
  operand error (OPER-06) occurred. With several sources the worst status wins
  (1 over 2 over 0).
- **EXIT-04** Interrupted by SIGINT, SIGTERM or SIGHUP (unless SIGHUP is
  ignored, as under `nohup`): SAFE-06 and SAFE-07 hold, no further source is
  started, the summary (or the JSON document, status `interrupted`) is printed
  for what was done, and the exit status is 130 for SIGINT, 143 for SIGTERM,
  129 for SIGHUP.

## 12. Environment (ENV)

- **ENV-01** Linux only (uses `syncfs`, `renameat2`, `findmnt`). On any
  other system a move is refused before anything is touched (exit 1);
  `--help` and `--version` still work. Python 3.10 or later. Root is optional
  (META-04, ENTRY-02).
- **ENV-02** External commands: `findmnt` and `blkid` (filesystem detection,
  used to skip the scan on filesystems without hardlinks and to warn on slow
  ones); `find` only for `--outside-links=move`.

## 13. Known limits

- Real power loss or kernel crashes cannot be reproduced; they are simulated by
  stopping the run at every step of section 7.
- Concurrent writers are only detected at the checks of SAFE-02 and SAFE-04.
- `syncfs` reports write-back errors from Linux 5.8; on older kernels a disk
  error during the flush may go unnoticed.
- NFS, ZFS and other filesystems not available in the test environment.
- Without `renameat2(RENAME_NOREPLACE)` (Linux before 3.15, or a filesystem
  that rejects the flag) a directory is renamed after an existence check: an
  empty directory created at that same instant can be replaced. Files are
  still claimed atomically, through `link(2)`.
