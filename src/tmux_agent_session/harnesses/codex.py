from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from ..session_cache import SessionCache, fingerprint
from ..models import SessionCandidates, SessionRecord
from ..session_files import (
    normalize_cwd,
    safe_mtime,
    session_matches_candidates,
)


DEFAULT_CODEX_DIR = Path("~/.codex/sessions").expanduser()
CODEX_HEAD_SCAN_LINES = 64
CODEX_TAIL_SCAN_BYTES = 128 * 1024


def _jsonl_dict_from_line(raw_line: str) -> dict[str, Any] | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        item = json.loads(line)
    except json.JSONDecodeError:
        return None
    return item if isinstance(item, dict) else None


def _iter_jsonl_head(
    path: Path, max_lines: int = CODEX_HEAD_SCAN_LINES
) -> Iterable[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as f:
            for index, raw_line in enumerate(f):
                if index >= max_lines:
                    break
                item = _jsonl_dict_from_line(raw_line)
                if item is not None:
                    yield item
    except (OSError, UnicodeDecodeError):
        return


def _iter_jsonl_tail(
    path: Path, max_bytes: int = CODEX_TAIL_SCAN_BYTES
) -> Iterable[dict[str, Any]]:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return

    if start > 0:
        first_newline = data.find(b"\n")
        if first_newline == -1:
            return
        data = data[first_newline + 1 :]

    text = data.decode("utf-8", errors="ignore")
    for raw_line in text.splitlines():
        item = _jsonl_dict_from_line(raw_line)
        if item is not None:
            yield item


def _jsonl_dict_from_bytes(raw_line: bytes) -> dict[str, Any] | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        item = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return item if isinstance(item, dict) else None


def _extract_codex_payloads_fallback(
    path: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    session_meta: dict[str, Any] | None = None
    latest_turn_context: dict[str, Any] | None = None

    try:
        with path.open("rb") as f:
            for index, raw_line in enumerate(f):
                if index >= CODEX_HEAD_SCAN_LINES:
                    break
                want_meta = session_meta is None and b'"session_meta"' in raw_line
                want_ctx = b'"turn_context"' in raw_line
                if not want_meta and not want_ctx:
                    continue
                entry = _jsonl_dict_from_bytes(raw_line)
                if entry is None:
                    continue
                entry_type = entry.get("type")
                payload = entry.get("payload")
                if not isinstance(payload, dict):
                    continue
                if entry_type == "session_meta" and session_meta is None:
                    session_meta = payload
                elif entry_type == "turn_context":
                    latest_turn_context = payload

            size = f.seek(0, os.SEEK_END)
            start = max(0, size - CODEX_TAIL_SCAN_BYTES)
            f.seek(start)
            data = f.read()
    except OSError:
        return session_meta, latest_turn_context

    if start > 0:
        first_newline = data.find(b"\n")
        if first_newline == -1:
            return session_meta, latest_turn_context
        data = data[first_newline + 1 :]

    lines = data.splitlines()
    if session_meta is None:
        for raw_line in lines:
            if b'"session_meta"' not in raw_line:
                continue
            entry = _jsonl_dict_from_bytes(raw_line)
            if (
                entry is not None
                and entry.get("type") == "session_meta"
                and isinstance(entry.get("payload"), dict)
            ):
                session_meta = entry["payload"]
                break

    for raw_line in reversed(lines):
        if b'"turn_context"' not in raw_line:
            continue
        entry = _jsonl_dict_from_bytes(raw_line)
        if (
            entry is not None
            and entry.get("type") == "turn_context"
            and isinstance(entry.get("payload"), dict)
        ):
            latest_turn_context = entry["payload"]
            break

    return session_meta, latest_turn_context


def _extract_codex_payloads(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    session_meta = None
    latest_context = None
    try:
        with path.open("rb") as f:
            first_line = f.readline()
            if b'"session_meta"' in first_line:
                entry = _jsonl_dict_from_bytes(first_line)
                if (
                    entry is not None
                    and entry.get("type") == "session_meta"
                    and isinstance(entry.get("payload"), dict)
                ):
                    session_meta = entry["payload"]
            if session_meta is not None:
                size = f.seek(0, os.SEEK_END)
                start = max(0, size - CODEX_TAIL_SCAN_BYTES)
                f.seek(start)
                data = f.read()
                if start > 0:
                    first_newline = data.find(b"\n")
                    data = b"" if first_newline == -1 else data[first_newline + 1 :]
                for raw_line in reversed(data.splitlines()):
                    if b'"turn_context"' not in raw_line:
                        continue
                    entry = _jsonl_dict_from_bytes(raw_line)
                    if (
                        entry is not None
                        and entry.get("type") == "turn_context"
                        and isinstance(entry.get("payload"), dict)
                    ):
                        latest_context = entry["payload"]
                        break
                if latest_context is not None:
                    return session_meta, latest_context
    except OSError:
        return None, None
    return _extract_codex_payloads_fallback(path)


def _find_codex_session_files_with_stamps(
    base: Path,
) -> list[tuple[Path, tuple[int, int, int, int]]]:
    try:
        st = base.stat()
    except OSError:
        return []
    if base.is_file():
        if base.suffix != ".jsonl":
            return []
        return [(base, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))]

    found: list[tuple[float, Path, tuple[int, int, int, int]]] = []
    stack = [str(base)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=True):
                            est = entry.stat()
                            found.append(
                                (
                                    est.st_mtime,
                                    Path(entry.path),
                                    (est.st_dev, est.st_ino, est.st_size, est.st_mtime_ns),
                                )
                            )
                    except OSError:
                        continue
        except OSError:
            continue

    found.sort(key=lambda item: item[0], reverse=True)
    return [(path, stamp) for _, path, stamp in found]


def find_codex_session_files(base: Path) -> list[Path]:
    return [path for path, _ in _find_codex_session_files_with_stamps(base)]


_DEFAULT_FIND_CODEX_SESSION_FILES = find_codex_session_files


def _records_satisfy_candidates(
    records: list[SessionRecord], candidates: SessionCandidates | None
) -> bool:
    if candidates is None or candidates.is_empty:
        return False

    session_ids = {rec.session_id for rec in records if rec.session_id}
    cwds = {rec.cwd for rec in records if rec.cwd is not None}
    return candidates.session_ids.issubset(session_ids) and candidates.cwds.issubset(cwds)


def extract_codex_session(
    path: Path, candidates: SessionCandidates | None = None
) -> SessionRecord | None:
    session_meta, latest_turn_context = _extract_codex_payloads(path)

    if session_meta is None and latest_turn_context is None:
        return None

    session_id = None
    id_candidates = [
        (session_meta or {}).get("id"),
        (latest_turn_context or {}).get("session_id"),
        path.stem.removeprefix("rollout-"),
        path.stem,
    ]
    for candidate in id_candidates:
        if isinstance(candidate, str) and candidate.strip():
            session_id = candidate.strip()
            break

    cwd = None
    for candidate in (
        (latest_turn_context or {}).get("cwd"),
        (session_meta or {}).get("cwd"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            cwd = candidate.strip()
            break

    metadata: dict[str, Any] = {}
    if session_meta:
        for key in (
            "timestamp",
            "originator",
            "cli_version",
            "source",
            "model_provider",
        ):
            if key in session_meta:
                metadata[key] = session_meta[key]
    if latest_turn_context:
        for key in ("model", "approval_policy", "personality", "summary"):
            if key in latest_turn_context:
                metadata[key] = latest_turn_context[key]

    rec = SessionRecord(
        tool="codex",
        session_id=session_id or path.stem,
        path=path,
        last_write=safe_mtime(path),
        cwd=normalize_cwd(cwd),
        metadata=metadata,
    )
    return rec if session_matches_candidates(rec, candidates) else None


def load_sessions(
    base_paths: list[Path], candidates: SessionCandidates | None = None
) -> list[SessionRecord]:
    if candidates is not None and candidates.is_empty:
        return []

    records: list[SessionRecord] = []
    seen: set[tuple[str, str]] = set()

    cache = SessionCache()
    use_stamps = find_codex_session_files is _DEFAULT_FIND_CODEX_SESSION_FILES
    try:
        for base in base_paths:
            if use_stamps:
                entries = _find_codex_session_files_with_stamps(base)
            else:
                entries = [(path, fingerprint(path)) for path in find_codex_session_files(base)]
            for path, stamp in entries:
                hit, rec = cache.read(path, stamp)
                if not hit:
                    rec = extract_codex_session(path)
                    cache.write(path, stamp, rec)
                if rec is not None and not session_matches_candidates(rec, candidates):
                    rec = None
                if rec is None:
                    continue
                key = (rec.tool, rec.session_id)
                if key in seen:
                    continue
                seen.add(key)
                records.append(rec)
                if _records_satisfy_candidates(records, candidates):
                    break
            if _records_satisfy_candidates(records, candidates):
                break
    finally:
        cache.close()
    return records
