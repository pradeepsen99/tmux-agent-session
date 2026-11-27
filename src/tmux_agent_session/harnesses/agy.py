from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..models import BLANK_SESSION_TITLE, SessionCandidates, SessionRecord
from ..session_cache import SessionCache, fingerprint
from ..session_files import (
    normalize_cwd,
    safe_mtime,
    session_matches_candidates,
)


DEFAULT_AGY_DIR = Path("~/.gemini/antigravity-cli").expanduser()
DB_CANDIDATE_ROWS_PER_CWD = 3
AGY_TAIL_BLOCK_BYTES = 64 * 1024
AGY_TAIL_MAX_BYTES = 1024 * 1024


@lru_cache(maxsize=4096)
def _normalize_cwd_cached(value: str) -> str | None:
    return normalize_cwd(value)


def parse_workspace_cwd(raw: Any) -> str | None:
    """Extract the first normalized workspace path from ``workspace_uris`` JSON."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        uris = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(uris, list):
        return None

    for uri in uris:
        if not isinstance(uri, str) or not uri.strip():
            continue
        text = uri.strip()
        if text.startswith("file://"):
            parsed = urlparse(text)
            path = unquote(parsed.path)
            if path:
                return _normalize_cwd_cached(path)
        else:
            return _normalize_cwd_cached(text)
    return None


def parse_iso_timestamp(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        return raw / 1000 if raw > 10_000_000_000 else float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _model_from_line(line: bytes) -> str | None:
    if b'"model"' not in line:
        return None
    try:
        item = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(item, dict) or item.get("type") != "PLANNER_RESPONSE":
        return None
    model = item.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def _latest_transcript_model(path: Path) -> str | None:
    """Return the most recent ``model`` from ``PLANNER_RESPONSE`` entries."""
    try:
        with path.open("rb") as f:
            pos = f.seek(0, os.SEEK_END)
            limit = max(0, pos - AGY_TAIL_MAX_BYTES)
            carry = b""
            while pos > limit:
                start = max(limit, pos - AGY_TAIL_BLOCK_BYTES)
                f.seek(start)
                lines = (f.read(pos - start) + carry).split(b"\n")
                pos = start
                carry = lines.pop(0) if pos > 0 else b""
                for line in reversed(lines):
                    model = _model_from_line(line)
                    if model is not None:
                        return model
    except OSError:
        return None
    return None


def _cached_transcript_model(
    cache: SessionCache,
    session_id: str,
    transcript_path: Path,
    stamp: tuple[int, int, int, int] | None = None,
) -> str | None:
    if stamp is None:
        stamp = fingerprint(transcript_path)
    if stamp is None:
        return None
    hit, cached = cache.read(transcript_path, stamp)
    if hit:
        model = cached.metadata.get("model") if cached is not None else None
        return model if isinstance(model, str) and model.strip() else None

    model = _latest_transcript_model(transcript_path)
    cache_rec = (
        SessionRecord(
            tool="agy",
            session_id=session_id,
            path=transcript_path,
            last_write=None,
            metadata={"model": model},
        )
        if model
        else None
    )
    cache.write(transcript_path, stamp, cache_rec)
    return model


def _row_session_id(row: sqlite3.Row) -> str | None:
    if "conversation_id" not in row.keys():
        return None
    value = row["conversation_id"]
    return value.strip() if isinstance(value, str) and value.strip() else None


def _row_cwd(row: sqlite3.Row) -> str | None:
    if "workspace_uris" not in row.keys():
        return None
    return parse_workspace_cwd(row["workspace_uris"])


def _row_updated_ts(row: sqlite3.Row) -> float:
    if "last_modified_time" not in row.keys():
        return 0.0
    return parse_iso_timestamp(row["last_modified_time"]) or 0.0


def _row_is_subagent(row: sqlite3.Row) -> bool:
    if "parent_conversation_id" not in row.keys():
        return False
    parent = row["parent_conversation_id"]
    return isinstance(parent, str) and bool(parent.strip())


def _row_matches_candidates(
    row: sqlite3.Row, candidates: SessionCandidates | None
) -> bool:
    if candidates is None:
        return True
    if candidates.is_empty:
        return False

    session_id = _row_session_id(row)
    if session_id is not None and session_id in candidates.session_ids:
        return True

    cwd = _row_cwd(row)
    return cwd is not None and cwd in candidates.cwds


def _limit_candidate_rows(
    rows: list[sqlite3.Row], candidates: SessionCandidates | None
) -> list[sqlite3.Row]:
    if candidates is None or candidates.is_empty:
        return rows

    selected: list[sqlite3.Row] = []
    selected_ids: set[int] = set()

    def append_once(row: sqlite3.Row) -> None:
        marker = id(row)
        if marker in selected_ids:
            return
        selected_ids.add(marker)
        selected.append(row)

    for row in rows:
        session_id = _row_session_id(row)
        if session_id is not None and session_id in candidates.session_ids:
            append_once(row)

    for cwd in candidates.cwds:
        matches = [row for row in rows if _row_cwd(row) == cwd]
        matches.sort(key=_row_updated_ts, reverse=True)
        for row in matches[:DB_CANDIDATE_ROWS_PER_CWD]:
            append_once(row)

    return selected


def _transcript_path(root: Path, conversation_id: str) -> Path:
    return root / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def _row_is_running(row: sqlite3.Row) -> bool:
    row_keys = set(row.keys())
    if "status" in row_keys:
        status = row["status"]
        if isinstance(status, str) and status.strip() == "CASCADE_RUN_STATUS_RUNNING":
            return True
    if "not_fully_idle" in row_keys:
        value = row["not_fully_idle"]
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true"}
    return False


def extract_agy_db_sessions(
    base: Path,
    candidates: SessionCandidates | None = None,
    cache: SessionCache | None = None,
) -> list[SessionRecord]:
    db_path = base if base.is_file() else base / "conversation_summaries.db"
    root = base.parent if base.is_file() else base
    if not db_path.is_file():
        return []

    try:
        conn = sqlite3.connect(
            db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5
        )
        conn.row_factory = sqlite3.Row
    except (OSError, sqlite3.Error):
        return []

    try:
        tables = {
            row["name"]
            for row in conn.execute("PRAGMA table_list")
            if row["type"] == "table"
        }
        if "conversation_summaries" not in tables:
            return []

        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(conversation_summaries)")
        }
        selected = [
            column
            for column in (
                "conversation_id",
                "title",
                "last_modified_time",
                "workspace_uris",
                "status",
                "source",
                "project_id",
                "agent_name",
                "parent_conversation_id",
                "not_fully_idle",
                "killed",
            )
            if column in columns
        ]
        if "conversation_id" not in selected:
            return []

        where_clauses: list[str] = []
        params: list[str] = []
        if "parent_conversation_id" in selected:
            where_clauses.append(
                "(parent_conversation_id IS NULL OR TRIM(parent_conversation_id) = '')"
            )
        if (
            candidates is not None
            and candidates.session_ids
            and not candidates.cwds
        ):
            placeholders = ", ".join("?" for _ in candidates.session_ids)
            where_clauses.append(f"conversation_id IN ({placeholders})")
            params.extend(candidates.session_ids)

        where = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        order = " ORDER BY last_modified_time DESC" if "last_modified_time" in selected else ""
        rows = conn.execute(
            f"SELECT {', '.join(selected)} FROM conversation_summaries{where}{order}",
            params,
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    rows = [
        row
        for row in rows
        if not _row_is_subagent(row) and _row_matches_candidates(row, candidates)
    ]
    rows = _limit_candidate_rows(rows, candidates)

    selected_set = set(selected)
    owned_cache = cache is None
    active_cache = cache or SessionCache("agy")
    records: list[SessionRecord] = []
    try:
        for row in rows:
            session_id = _row_session_id(row)
            if session_id is None:
                continue

            transcript = _transcript_path(root, session_id)
            transcript_stamp = fingerprint(transcript)
            record_path = transcript if transcript_stamp is not None else db_path
            cwd = _row_cwd(row)
            last_write = (
                parse_iso_timestamp(row["last_modified_time"])
                if "last_modified_time" in selected_set
                else None
            )
            if last_write is None:
                last_write = (
                    transcript_stamp[3] / 1e9
                    if transcript_stamp is not None
                    else safe_mtime(record_path)
                )

            metadata: dict[str, Any] = {}
            title = row["title"] if "title" in selected_set else None
            if isinstance(title, str) and title.strip():
                metadata["title"] = title.strip()
            else:
                metadata["title"] = BLANK_SESSION_TITLE

            model = (
                _cached_transcript_model(active_cache, session_id, transcript, transcript_stamp)
                if transcript_stamp is not None
                else None
            )
            if model:
                metadata["model"] = model

            if _row_is_running(row):
                metadata["run_state"] = "running"
                metadata["status"] = "running"
            else:
                metadata["run_state"] = "idle"
                metadata["status"] = "idle"

            agent_name = row["agent_name"] if "agent_name" in selected_set else None
            if isinstance(agent_name, str) and agent_name.strip():
                metadata["agent"] = agent_name.strip()

            source = row["source"] if "source" in selected_set else None
            if isinstance(source, str) and source.strip():
                metadata["source"] = source.strip()

            rec = SessionRecord(
                tool="agy",
                session_id=session_id,
                path=record_path,
                last_write=last_write,
                cwd=cwd,
                metadata=metadata,
            )
            if session_matches_candidates(rec, candidates):
                records.append(rec)
    finally:
        if owned_cache:
            active_cache.close()

    return records


def load_sessions(
    base_paths: list[Path], candidates: SessionCandidates | None = None
) -> list[SessionRecord]:
    if candidates is not None and candidates.is_empty:
        return []

    records: list[SessionRecord] = []
    seen: set[tuple[str, str]] = set()

    cache = SessionCache("agy")
    try:
        for base in base_paths:
            if not base.exists():
                continue
            for rec in extract_agy_db_sessions(base, candidates, cache=cache):
                key = (rec.tool, rec.session_id)
                if key in seen:
                    continue
                seen.add(key)
                records.append(rec)
    finally:
        cache.close()
    return records
