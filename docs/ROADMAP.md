# Roadmap

Open decisions and work not yet scheduled. Known limits are listed in
[SPEC.md, section 13](SPEC.md#13-known-limits).

## Open decisions

- **Hardlink groups split across mounts (LINK-07).** Current behaviour: one
  copy per filesystem and a warning. Alternative: refuse such a group by
  default and split it only with an option (e.g. `--split-links`).
- **Python 3.10.** Supported for Ubuntu 22.04; reconsider after April 2027.

## Features

- **Reflinks** ([#1](https://github.com/straycodelp/smartmove/issues/1)): on
  btrfs or xfs, make the links of a group reflinked copies instead of
  hardlinks, as an option.
- **Resume**: rerunning an interrupted move continues it.
- **Dry run on mergerfs**: foresee a hardlink group split by EXDEV by reading
  the branch of each directory from the `user.mergerfs.basepath` attribute.
- **Packaging**: AUR, Debian.
- **Guide**: moving a media library whose downloads and library share
  hardlinks.

## Testing

- Power loss: replay every intermediate disk state with `dm-log-writes`.
- Nightly CI: long Hypothesis runs and full mutation testing.
- mergerfs and NFS topologies in CI (run by hand, as root).
- Differential tests against GNU `mv`: exit codes, conflicts, options.
- Hypothesis properties on ZFS, NTFS, exFAT and SMB; casefolded directories.
- Scale: millions of files and hundreds of thousands of links (memory, time).
- Static analysis: mypy and CodeQL.
