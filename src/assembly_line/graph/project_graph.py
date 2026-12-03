"""
Project-wide import graph (forward + reverse edges).

Used for:
  * callers ("who imports me?") so the context shows the code that depends
    on the file being changed,
  * graph-based test selection ("which test files reach this module?"),
  * candidate files for fault localisation and retrieval.
"""
from __future__ import annotations

import hashlib
import os
from collections import deque
from pathlib import Path, PurePosixPath

from assembly_line.cache import FileCache, file_stamp
from assembly_line.graph.import_scanner import _scan_one_file

SKIP_DIRS = {
    ".git", ".venv", "venv", "env", "node_modules", "__pycache__", ".pytest_cache",
    "outputs", ".tmp", "build", "dist", ".mypy_cache", ".tox", ".ruff_cache",
    ".sandbox_workdir", "site-packages",
}


def is_test_file(rel: str) -> bool:
    path = PurePosixPath(rel)
    name = path.name
    if name == "conftest.py":
        return True
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(part in ("tests", "test") for part in path.parts[:-1])


def list_python_files(project_root: str | Path) -> list[str]:
    root = Path(project_root).resolve()
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info"))
        for name in sorted(filenames):
            if name.endswith(".py"):
                files.append((Path(dirpath) / name).relative_to(root).as_posix())
    return files


class ProjectGraph:
    def __init__(self, project_root: str | Path) -> None:
        self.root = Path(project_root).resolve()
        self.files: list[str] = list_python_files(self.root)
        self._fileset = set(self.files)
        self.forward: dict[str, set[str]] = {f: set() for f in self.files}
        self.reverse: dict[str, set[str]] = {f: set() for f in self.files}
        # Import resolution depends on which files exist, so the file list is
        # part of the cache scope; per-file entries are keyed by mtime/size.
        scope = hashlib.sha256("\n".join(self.files).encode()).hexdigest()
        cache = FileCache("imports", self.root, scope=scope)
        for rel in self.files:
            stamp = file_stamp(self.root / rel)
            deps = cache.get(rel, stamp)
            if deps is None:
                deps = sorted({
                    d for d in (self._rel(a) for a in _scan_one_file(self.root / rel, str(self.root)))
                    if d and d in self._fileset and d != rel
                })
                cache.put(rel, stamp, deps)
            for dep in deps:
                if dep in self._fileset and dep != rel:
                    self.forward[rel].add(dep)
                    self.reverse[dep].add(rel)
        cache.save()

    def _rel(self, path: str | Path) -> str | None:
        try:
            return Path(path).resolve().relative_to(self.root).as_posix()
        except (ValueError, OSError):
            return None

    def normalize(self, path: str | Path) -> str | None:
        p = Path(path)
        if p.is_absolute():
            return self._rel(p)
        rel = p.as_posix()
        return rel if rel in self._fileset else None

    @staticmethod
    def _bfs(start: str, edges: dict[str, set[str]], depth: int) -> list[str]:
        seen = {start}
        order: list[str] = []
        queue: deque[tuple[str, int]] = deque([(start, 0)])
        while queue:
            node, d = queue.popleft()
            if d >= depth:
                continue
            for nxt in sorted(edges.get(node, ())):
                if nxt not in seen:
                    seen.add(nxt)
                    order.append(nxt)
                    queue.append((nxt, d + 1))
        return order

    def dependencies(self, rel: str, depth: int = 1) -> list[str]:
        return self._bfs(rel, self.forward, max(1, depth))

    def importers(self, rel: str, depth: int = 1, include_tests: bool = False) -> list[str]:
        found = self._bfs(rel, self.reverse, max(1, depth))
        return found if include_tests else [f for f in found if not is_test_file(f)]

    def tests_for(self, rel: str, depth: int = 4) -> list[str]:
        """Test files that (transitively) import `rel`."""
        return [
            f for f in self._bfs(rel, self.reverse, depth)
            if is_test_file(f) and PurePosixPath(f).name != "conftest.py"
        ]

    def source_files(self) -> list[str]:
        return [f for f in self.files if not is_test_file(f)]
