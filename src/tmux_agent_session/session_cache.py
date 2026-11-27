"""Best-effort metadata cache; never stores live process state or conversations."""
from __future__ import annotations

import json
import os
import sqlite3
from contextvars import ContextVar
from pathlib import Path

from .models import SessionRecord

CACHE_ENABLED: ContextVar[bool] = ContextVar("session_cache_enabled", default=True)
PARSER_VERSION = 1


def fingerprint(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def _stamp_key(stamp: tuple[int, int, int, int]) -> str:
    return f"[{stamp[0]}, {stamp[1]}, {stamp[2]}, {stamp[3]}]"


def resolve_cached_path(path: Path, dir_cache: dict[str, str]) -> str:
    """Resolve ``path`` like ``Path.resolve()`` while caching parent realpaths."""
    raw = str(path)
    parent, name = os.path.split(raw)
    resolved_parent = dir_cache.get(parent)
    if resolved_parent is None:
        resolved_parent = os.path.realpath(parent) if parent else os.getcwd()
        dir_cache[parent] = resolved_parent
    if not name:
        return resolved_parent
    candidate = os.path.join(resolved_parent, name)
    return os.path.realpath(candidate) if os.path.islink(candidate) else candidate


class SessionCache:
    def __init__(self, tool: str = "codex") -> None:
        self.tool = tool
        self.conn = None
        # Writes are flushed in one short transaction on close so parallel
        # loaders never hold the write lock for a whole scan.
        self.pending: list[tuple] = []
        self._rows: dict[str, tuple[str, str]] | None = None
        self._resolved: dict[Path, str] = {}
        self._dir_cache: dict[str, str] = {}
        if not CACHE_ENABLED.get():
            return
        base = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser()
        try:
            directory = base / "tmux-agent-session"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.conn = sqlite3.connect(directory / "metadata.sqlite3", timeout=0.05)
            self.conn.execute("CREATE TABLE IF NOT EXISTS metadata (tool TEXT, path TEXT, version INTEGER, fingerprint TEXT, payload TEXT, PRIMARY KEY(tool, path))")
        except (OSError, sqlite3.Error):
            self.close()

    def _resolve_key(self, path: Path) -> str:
        key = self._resolved.get(path)
        if key is None:
            key = resolve_cached_path(path, self._dir_cache)
            self._resolved[path] = key
        return key

    def _ensure_loaded(self) -> dict[str, tuple[str, str]] | None:
        if self._rows is not None:
            return self._rows
        if self.conn is None:
            return None
        try:
            self._rows = {
                path: (fp, payload)
                for path, fp, payload in self.conn.execute(
                    "SELECT path, fingerprint, payload FROM metadata WHERE tool=? AND version=?",
                    (self.tool, PARSER_VERSION),
                )
            }
            return self._rows
        except sqlite3.Error:
            self.close()
            return None

    def read(self, path: Path, stamp: tuple | None) -> tuple[bool, SessionRecord | None]:
        if self.conn is None or stamp is None:
            return False, None
        rows = self._ensure_loaded()
        if rows is None:
            return False, None
        try:
            cached = rows.get(self._resolve_key(path))
            if cached is None or cached[0] != _stamp_key(stamp):
                return False, None
            data = json.loads(cached[1])
            if data is None:
                return True, None
            if not isinstance(data, dict) or not isinstance(data.get("session_id"), str) or not isinstance(data.get("metadata"), dict):
                return False, None
            return True, SessionRecord(tool=self.tool, path=path, **data)
        except (OSError, ValueError, TypeError):
            return False, None

    def write(self, path: Path, stamp: tuple | None, rec: SessionRecord | None) -> None:
        if self.conn is None or stamp is None or fingerprint(path) != stamp:
            return
        data = None if rec is None else {"session_id": rec.session_id, "cwd": rec.cwd, "last_write": rec.last_write, "metadata": rec.metadata}
        try:
            self.pending.append((self.tool, self._resolve_key(path), PARSER_VERSION, _stamp_key(stamp), json.dumps(data)))
        except OSError:
            pass

    def close(self) -> None:
        if self.conn is not None:
            if self.pending:
                try:
                    with self.conn:
                        self.conn.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?, ?, ?, ?)", self.pending)
                except sqlite3.Error:
                    pass
                self.pending.clear()
            self.conn.close()
            self.conn = None
        self._rows = None
