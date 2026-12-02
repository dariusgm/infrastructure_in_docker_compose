"""Local manifest of uploaded files: the basis of the incremental backup.

The manifest maps each file (path relative to its source folder) to its size and mtime.
A file is uploaded when it is new or its size or mtime differs from the manifest.

The manifest only records files whose upload succeeded. A missing or stale manifest therefore
causes extra uploads, never skipped files. The manifest is also pushed to Internxt, so after
losing the NAS the backup can be continued from it.
"""
from __future__ import annotations

import fnmatch
import gzip
import json
import os
import re
import stat
from pathlib import Path

FileInfo = tuple[int, int]  # (size in bytes, mtime in nanoseconds)
MANIFEST_VERSION = 1


def _pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """rclone-style glob: '**' matches across '/', '*' and '?' do not."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        c = pattern[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out))


class Excluder:
    """Decides which relative paths are excluded.

    A pattern with '/' is matched against the whole relative path, anchored at the source
    folder. A pattern without '/' is matched against the file name at any depth.
    """

    def __init__(self, patterns: list[str]):
        self._full = [_pattern_to_regex(p) for p in patterns if "/" in p]
        self._names = [p for p in patterns if "/" not in p]

    def matches(self, rel: str) -> bool:
        if any(r.fullmatch(rel) for r in self._full):
            return True
        name = rel.rsplit("/", 1)[-1]
        return any(fnmatch.fnmatchcase(name, p) for p in self._names)


def _raise(exc: OSError) -> None:
    # A folder that cannot be read must stop the run. Skipping it silently would leave its files
    # out of the backup without any error.
    raise exc


def scan(root: Path, excluder: Excluder) -> dict[str, FileInfo]:
    """All regular files below root that are not excluded, with size and mtime."""
    files: dict[str, FileInfo] = {}
    for dirpath, _dirnames, filenames in os.walk(root, onerror=_raise):
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if excluder.matches(rel):
                continue
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                continue  # symlinks and special files are not backed up
            files[rel] = (st.st_size, st.st_mtime_ns)
    return files


def load(path: Path) -> dict[str, FileInfo] | None:
    """The manifest, or None if there is none yet."""
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("version") != MANIFEST_VERSION:
        raise ValueError(f"Unsupported manifest version in {path}: {data.get('version')!r}")
    return {p: (int(v[0]), int(v[1])) for p, v in data["files"].items()}


def save(path: Path, source_name: str, files: dict[str, FileInfo]) -> None:
    """Write the manifest atomically, so an interrupted write leaves the old one intact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": MANIFEST_VERSION,
        "source": source_name,
        "files": {p: [size, mtime] for p, (size, mtime) in sorted(files.items())},
    }
    tmp = path.parent / (path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    os.replace(tmp, path)


def changed(current: dict[str, FileInfo], base: dict[str, FileInfo] | None) -> list[str]:
    """Paths that are new or differ from the manifest, smallest first.

    Smallest first means most files are safe early. The total time is the same either way.
    With no manifest, every file counts.
    """
    if base is None:
        paths = list(current)
    else:
        paths = [p for p, info in current.items() if base.get(p) != info]
    return sorted(paths, key=lambda p: (current[p][0], p))
