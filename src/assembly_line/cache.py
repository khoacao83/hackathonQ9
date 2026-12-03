"""
Small on-disk cache for per-file analysis results (import scans, AST chunks).

Entries are keyed by (relative path, mtime_ns, size), so an edited file is
re-analysed automatically. The cache lives outside the project tree:

  AIC_CACHE_DIR   explicit directory
  XDG_CACHE_HOME  -> $XDG_CACHE_HOME/assembly_line
  default         -> ~/.cache/assembly_line
  AIC_CACHE=0     disables caching entirely

Corrupt or unreadable cache files are ignored; caching is never required for
correctness.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

_VERSION = 1


def cache_enabled() -> bool:
    return os.environ.get("AIC_CACHE", "1").strip().lower() not in {"0", "false", "no", "off"}


def cache_dir() -> Path:
    explicit = os.environ.get("AIC_CACHE_DIR", "").strip()
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "assembly_line"


def file_stamp(path: Path) -> list[int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


class FileCache:
    """
    One JSON file per (namespace, project root, scope).

    `scope` lets a caller invalidate the whole namespace when something outside
    individual files changes (e.g. the set of files, which affects how imports
    resolve).
    """

    def __init__(self, namespace: str, project_root: str | Path, scope: str = "") -> None:
        self.enabled = cache_enabled()
        root = str(Path(project_root).resolve())
        key = hashlib.sha256(f"{root}\0{namespace}".encode()).hexdigest()[:20]
        self.path = cache_dir() / f"{namespace}-{key}.json"
        self.scope = scope
        self._entries: dict[str, dict[str, Any]] = {}
        self._dirty = False
        if self.enabled:
            self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("version") == _VERSION and data.get("scope") == self.scope:
            entries = data.get("entries")
            if isinstance(entries, dict):
                self._entries = entries

    def get(self, rel: str, stamp: list[int] | None) -> Any:
        if not self.enabled or stamp is None:
            return None
        entry = self._entries.get(rel)
        if entry and entry.get("stamp") == stamp:
            return entry.get("value")
        return None

    def put(self, rel: str, stamp: list[int] | None, value: Any) -> None:
        if not self.enabled or stamp is None:
            return
        self._entries[rel] = {"stamp": stamp, "value": value}
        self._dirty = True

    def prune(self, keep: set[str]) -> None:
        stale = [k for k in self._entries if k not in keep]
        for k in stale:
            del self._entries[k]
        self._dirty = self._dirty or bool(stale)

    def save(self) -> None:
        if not self.enabled or not self._dirty:
            return
        payload = json.dumps({"version": _VERSION, "scope": self.scope, "entries": self._entries})
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
            self._dirty = False
        except OSError:
            pass
