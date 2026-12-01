"""
Oracle: the documented behaviour of `smv SOURCE DEST_DIR` as an executable model.

Written from README/CHANGELOG, independently of the implementation (it shares no
code with smartmove). Given the trees before the run it predicts the trees
after it, the exit status and the report counters.

Documented rules encoded here:
- a directory is moved by recreating it (cross-filesystem: same mode and mtime)
  or, on the same filesystem, by renaming it in one step when missing at the
  destination; an existing destination directory is merged
- a directory is never replaced by a non-directory or vice versa (conflict,
  even with --force)
- an existing destination file: skipped by default; -f replaces; -b renames
  it to NAME~ first; -u replaces only if the source is newer (otherwise "up to
  date", not a conflict); -i asks (no answer means no; a dry run assumes yes)
- -b never destroys anything: if NAME~ is taken (by any entry, by something
  created earlier in the run, or by a link of the group being moved) the backup
  goes to the first free NAME.~N~
- an existing destination created earlier in the same run is a conflict
- cross-filesystem hardlink groups move all-or-nothing; on the same filesystem
  every link is renamed on its own (the inode, hence the link, is preserved)
- emptied source directories are removed; a dry run changes nothing
- exit status: 2 if anything was skipped, else 0
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

from .model import Dir, File, ancestors, children, subtree


@dataclass(frozen=True)
class Options:
    force: bool = False
    backup: bool = False
    suffix: str = "~"
    update: bool = False
    interactive: Optional[str] = None  # "y", "n" or "" (no answer)
    dry_run: bool = False
    verify: bool = False

    @property
    def argv(self) -> list:
        args = []
        if self.force:
            args.append("-f")
        if self.backup:
            args += ["-b", "-S", self.suffix] if self.suffix != "~" else ["-b"]
        if self.update:
            args.append("-u")
        if self.interactive is not None:
            args.append("-i")
        if self.dry_run:
            args.append("--dry-run")
        if self.verify:
            args.append("--verify")
        return args

    @property
    def stdin(self) -> str:
        return (self.interactive + "\n") * 50 if self.interactive else ""

    @property
    def label(self) -> str:
        parts = [a.lstrip("-") for a in self.argv if a != "-S"]
        if self.interactive is not None:
            parts.append(f"answer={self.interactive or 'EOF'}")
        return "+".join(parts) or "default"


@dataclass
class Outcome:
    src: dict
    dst: dict
    exit_code: int
    entries_moved: int
    skipped: int
    up_to_date: int
    backups: int
    hardlink_groups: int
    outside_links: int = 0


class Oracle:
    def __init__(
        self,
        src: dict,
        dst: dict,
        source: str,
        opts: Options,
        same_fs: bool,
        target: str | None = None,
    ):
        self.src0, self.dst0 = dict(src), dict(dst)
        self.S, self.D = dict(src), dict(dst)
        self.source, self.opts, self.same_fs = source, opts, same_fs
        self.target = target or source  # where the source ends up, in dst
        self.outside_links = 0
        self.created = set()  # destination paths created by this run
        self.handled = set()  # source paths already decided (hardlink groups)
        self.entries_moved = self.skipped = self.up_to_date = 0
        self.backups = self.hardlink_groups = 0

    # -- public ---------------------------------------------------------------

    def run(self) -> Outcome:
        if isinstance(self.S[self.source], Dir):
            self._directory(self.source)
        else:
            self._entry(self.source)
        exit_code = 2 if self.skipped else 0
        if self.opts.dry_run:
            # DRY-02: nothing changes, but every counter matches the real run
            return Outcome(
                self.src0,
                self.dst0,
                exit_code,
                self.entries_moved,
                self.skipped,
                self.up_to_date,
                self.backups,
                self.hardlink_groups,
                self.outside_links,
            )
        return Outcome(
            self.S,
            self.D,
            exit_code,
            self.entries_moved,
            self.skipped,
            self.up_to_date,
            self.backups,
            self.hardlink_groups,
            self.outside_links,
        )

    # -- helpers ---------------------------------------------------------------

    def _d(self, path: str) -> str:
        """Destination of a source path"""
        return self.target + path[len(self.source) :]

    def _inside(self, path: str) -> bool:
        return path == self.source or path.startswith(self.source + "/")

    def _created(self, path: str) -> bool:
        return path in self.created or any(a in self.created for a in ancestors(path))

    def _source_dir_changed(self, sdir: str) -> None:
        if any(p.startswith(sdir + "/") for p in self.S):
            self.S[sdir] = replace(self.S[sdir], mtime=None)
        else:
            del self.S[sdir]

    # -- directories -----------------------------------------------------------

    def _directory(self, sdir: str) -> None:
        ddir = self._d(sdir)
        dnode = self.D.get(ddir)
        if dnode is not None and not isinstance(dnode, Dir):
            self.skipped += 1  # never replace a non-directory with a directory
            return
        if dnode is None and self.same_fs:
            for path in subtree(self.S, sdir):  # one rename, inodes unchanged
                self.D[self._d(path)] = self.S.pop(path)
            self.created.add(ddir)
            self.entries_moved += 1
            return
        if dnode is None:
            self.D[ddir] = Dir(self.S[sdir].mode, self.S[sdir].mtime)
            self.created.add(ddir)
        elif ddir in self.dst0:
            self.D[ddir] = replace(dnode, mtime=None)  # merged: content changes
        for child in children(self.S, sdir):
            if child not in self.S:
                continue  # moved earlier as a member of a hardlink group
            if isinstance(self.S[child], Dir):
                self._directory(child)
            else:
                self._entry(child)
        self._source_dir_changed(sdir)

    # -- files, symlinks, fifos -------------------------------------------------

    def _members(self, path: str) -> list:
        node = self.S[path]
        if self.same_fs or not isinstance(node, File) or node.group is None:
            return [path]
        return sorted(
            p
            for p, n in self.S.items()
            if isinstance(n, File) and n.group == node.group and self._inside(p)
        )

    def _entry(self, path: str) -> None:
        if path in self.handled:
            return  # decided together with its hardlink group
        members = self._members(path)
        self.handled.update(members)
        conflicts, existing = 0, []
        dests = [self._d(m) for m in members]
        for dest in dests:
            if any(
                a in self.D and not isinstance(self.D[a], Dir) for a in ancestors(dest)
            ):
                conflicts += 1
                continue
            dnode = self.D.get(dest)
            if dnode is None:
                continue
            if isinstance(dnode, Dir) or self._created(dest):
                conflicts += 1
                continue
            existing.append(dest)
        if conflicts:
            self.skipped += conflicts
            return
        if existing and not self._may_replace(self.S[path], existing):
            return
        for dest in existing:
            if self.opts.backup:
                backup = self._backup_name(dest, dests)
                self.D[backup] = self.D[dest]
                self.created.add(backup)
                self.backups += 1
        node = self.S[path]
        if not self.same_fs and isinstance(node, File) and node.group:
            links = sum(
                isinstance(n, File) and n.group == node.group
                for n in self.src0.values()
            )
            self.outside_links += links > len(members)  # LINK-04, copies only
        for member, dest in zip(members, dests):
            self._ensure_parents(member)
            node = self.S.pop(member)
            if not self.same_fs and isinstance(node, File) and node.group:
                node = replace(node, group="copy:" + node.group)  # a new inode
            self.D[dest] = node
            self.created.add(dest)
        self.entries_moved += len(members)
        if not self.same_fs and len(members) > 1:
            self.hardlink_groups += 1

    def _backup_name(self, dest: str, group: list) -> str:
        """NAME<suffix>, or the first free NAME.~N~: a backup destroys nothing,
        and never takes a name its own hardlink group is about to use"""
        candidates = [dest + self.opts.suffix] + [
            f"{dest}.~{n}~" for n in range(1, 100)
        ]
        for candidate in candidates:
            if (
                candidate not in self.D
                and not self._created(candidate)
                and candidate not in group
            ):
                return candidate
        raise AssertionError("no free backup name in the scenario")

    def _may_replace(self, node, existing) -> bool:
        if self.opts.update and any(self.D[d].mtime >= node.mtime for d in existing):
            self.up_to_date += len(existing)
            return False
        if self.opts.interactive is not None:
            answer = "y" if self.opts.dry_run else self.opts.interactive
            if answer != "y":
                self.skipped += len(existing)
                return False
            return True
        if self.opts.force or self.opts.backup or self.opts.update:
            return True
        self.skipped += len(existing)
        return False

    def _ensure_parents(self, member: str) -> None:
        """A link whose directory is not walked yet gets it created early,
        with the source directory's metadata"""
        for directory in ancestors(member):
            if not self._inside(directory) or self._d(directory) in self.D:
                continue
            self.D[self._d(directory)] = Dir(
                self.S[directory].mode, self.S[directory].mtime
            )
            self.created.add(self._d(directory))
