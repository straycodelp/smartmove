"""
Abstract file trees.

A tree maps a relative path ("a/b.txt") to a node. Files that share a ``group``
label are hardlinks of one inode. ``build`` materialises a tree on a real
filesystem; ``snapshot`` reads a real directory back into comparable tuples, and
``expected_snapshot`` turns an abstract tree into the same tuples, so the oracle's
prediction and the real outcome can be compared entry by entry.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

NS = 10**9
T_OLD = 1_000_000_000 * NS  # 2001
T_NEW = 1_500_000_000 * NS  # 2017
T_NEWER = 1_700_000_000 * NS  # 2023


@dataclass(frozen=True)
class File:
    content: str
    mode: int = 0o644
    mtime: int = T_NEW
    group: Optional[str] = None  # same label => hardlinks of one inode


@dataclass(frozen=True)
class Dir:
    mode: int = 0o755
    mtime: Optional[int] = T_NEW  # None in an expectation: "don't care"


@dataclass(frozen=True)
class Symlink:
    target: str
    mtime: int = T_NEW


@dataclass(frozen=True)
class Fifo:
    mode: int = 0o640
    mtime: int = T_NEW


Node = Union[File, Dir, Symlink, Fifo]
Tree = dict  # str -> Node


def parent(path: str) -> str:
    return path.rpartition("/")[0]


def children(tree: Tree, directory: str) -> list:
    return sorted(p for p in tree if parent(p) == directory and p != directory)


def subtree(tree: Tree, directory: str) -> list:
    return sorted(p for p in tree if p == directory or p.startswith(directory + "/"))


def ancestors(path: str) -> list:
    """'a/b/c' -> ['a', 'a/b'] (outermost first)"""
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


# ---------------------------------------------------------------------------
# Building real trees
# ---------------------------------------------------------------------------


def build(root: Path, tree: Tree) -> None:
    root.mkdir(parents=True, exist_ok=True)
    paths = sorted(tree, key=lambda p: (p.count("/"), p))
    first_of_group = {}
    for rel in paths:
        node, path = tree[rel], root / rel
        if isinstance(node, Dir):
            path.mkdir()
        elif isinstance(node, File):
            if node.group in first_of_group:
                os.link(first_of_group[node.group], path)
            else:
                path.write_text(node.content)
                if node.group is not None:
                    first_of_group[node.group] = path
        elif isinstance(node, Symlink):
            os.symlink(node.target, path)
        elif isinstance(node, Fifo):
            os.mkfifo(path)
    # Metadata last, deepest first, so that creating children does not undo it
    for rel in sorted(tree, key=lambda p: -p.count("/")):
        node, path = tree[rel], root / rel
        if isinstance(node, Symlink):
            os.utime(path, ns=(node.mtime, node.mtime), follow_symlinks=False)
            continue
        os.chmod(path, node.mode)
        if node.mtime is not None:
            os.utime(path, ns=(node.mtime, node.mtime))


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


def snapshot(root: Path) -> dict:
    """Read a real directory: relative path -> comparable tuple"""
    entries, inodes = {}, {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            st = os.lstat(path)
            entries[rel] = (path, st)
            if stat.S_ISREG(st.st_mode):
                inodes.setdefault((st.st_dev, st.st_ino), []).append(rel)
    result = {}
    for rel, (path, st) in entries.items():
        mode, mtime = stat.S_IMODE(st.st_mode), st.st_mtime_ns
        if stat.S_ISDIR(st.st_mode):
            result[rel] = ("dir", mode, mtime)
        elif stat.S_ISLNK(st.st_mode):
            result[rel] = ("symlink", os.readlink(path), mtime)
        elif stat.S_ISFIFO(st.st_mode):
            result[rel] = ("fifo", mode, mtime)
        elif stat.S_ISREG(st.st_mode):
            group = inodes[(st.st_dev, st.st_ino)]
            links = tuple(sorted(group)) if len(group) > 1 else ()
            content = path.read_text()
            result[rel] = ("file", content, mode, mtime, links, st.st_nlink)
        else:
            result[rel] = ("other", stat.S_IFMT(st.st_mode))
    return result


def expected_snapshot(tree: Tree, other: Tree, shared_inodes: bool) -> dict:
    """Same tuples for an abstract tree. With shared_inodes (same filesystem),
    group labels also count links living in the other tree."""

    def label(rel, node):
        return node.group if node.group is not None else f"solo:{id(node)}:{rel}"

    labels = {rel: label(rel, n) for rel, n in tree.items() if isinstance(n, File)}
    # Only grouped files can share an inode with the other tree
    other_labels = [
        n.group
        for n in other.values()
        if isinstance(n, File) and n.group is not None and shared_inodes
    ]
    result = {}
    for rel, node in tree.items():
        if isinstance(node, Dir):
            result[rel] = ("dir", node.mode, node.mtime)
        elif isinstance(node, Symlink):
            result[rel] = ("symlink", node.target, node.mtime)
        elif isinstance(node, Fifo):
            result[rel] = ("fifo", node.mode, node.mtime)
        else:
            mine = labels[rel]
            group = sorted(r for r, lab in labels.items() if lab == mine)
            links = tuple(group) if len(group) > 1 else ()
            nlink = len(group) + other_labels.count(mine)
            result[rel] = ("file", node.content, node.mode, node.mtime, links, nlink)
    return result


def differences(expected: dict, actual: dict) -> list:
    """Human-readable differences; None fields in expected are wildcards"""
    problems = []
    for rel in sorted(set(expected) | set(actual)):
        if rel not in actual:
            problems.append(f"missing   {rel!r}: expected {expected[rel]}")
        elif rel not in expected:
            problems.append(f"unexpected {rel!r}: {actual[rel]}")
        else:
            exp, act = expected[rel], actual[rel]
            if len(exp) != len(act) or any(
                e is not None and e != a for e, a in zip(exp, act)
            ):
                problems.append(f"differs   {rel!r}: expected {exp}, got {act}")
    return problems
