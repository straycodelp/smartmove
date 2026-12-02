# Roadmap

Known limits, open decisions and ideas not yet scheduled. None of the known
limits loses data.

## Known limits

- `-i` asks twice for the same file when the mount table cannot be read and
  `rename` fails with EXDEV (no `/proc`: chroots, minimal containers).
- An interruption inside the backup step can leave an extra `NAME~` holding
  the old destination file.
- Empty directories can remain at the source after a skipped hardlink group.
- A closed stdout (`smv ... | head`) ends the run with exit status 120.
- A signal during startup ends the run without a JSON report.
- A dry run does not foresee a hardlink group split by EXDEV (mergerfs
  branches); it could read the branch of each directory from mergerfs's
  `user.mergerfs.basepath` attribute.
- On FAT, the backup rename has a short window that has not been ruled out.
- One run of `test_crash_points` under mutmut lost the destination's older
  files and was never reproduced; the test now prints `smv`'s stderr.

## Open decisions

- **Hardlink groups split across mounts (LINK-07).** Today: one copy per
  filesystem and a warning. Alternative: refuse such a group by default and
  split it only with an option (e.g. `--split-links`).
- **Python 3.10.** Supported for Ubuntu 22.04; reconsider after April 2027.

## Features

- **Reflinks** ([#1](https://github.com/straycodelp/smartmove/issues/1)): on
  btrfs or xfs, make the links of a group reflinked copies instead of
  hardlinks, as an option.
- **Resume**: rerunning an interrupted move continues it.
- **Packaging**: PyPI, then AUR or Debian.
- **Guide**: moving a media library whose downloads and library share
  hardlinks.

## Testing

- Power loss: replay every intermediate disk state with `dm-log-writes`.
- Nightly CI: long Hypothesis runs and full mutation testing.
- Differential tests against GNU `mv`: exit codes, conflicts, options.
- Hypothesis properties on ZFS, NTFS, exFAT and SMB; casefolded directories.
- mergerfs and NFS topologies in CI (today run by hand, as root).
- Scale: millions of files and hundreds of thousands of links (memory, time).
- Static analysis: mypy and CodeQL.
