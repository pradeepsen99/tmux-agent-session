from __future__ import annotations

from pathlib import Path

from ..models import SessionCandidates, SessionRecord


def load_sessions(
    tool: str,
    base_paths: list[Path],
    candidates: SessionCandidates | None = None,
) -> list[SessionRecord]:
    if tool == "codex":
        from . import codex

        return codex.load_sessions(base_paths, candidates)
    if tool == "opencode":
        from . import opencode

        return opencode.load_sessions(base_paths, candidates)
    if tool == "cursor-agent":
        from . import cursor

        return cursor.load_sessions(base_paths, candidates)
    if tool == "claude":
        from . import claude

        return claude.load_sessions(base_paths, candidates)
    if tool == "agy":
        from . import agy

        return agy.load_sessions(base_paths, candidates)
    raise ValueError(f"unsupported tool: {tool}")
