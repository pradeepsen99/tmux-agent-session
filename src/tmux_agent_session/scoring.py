from __future__ import annotations

import datetime as dt
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from .models import BLANK_SESSION_TITLE, ProcessInfo, SessionRecord
from .session_files import normalize_cwd
from .tmux import capture_tmux_pane_preview, capture_tmux_pane_previews


ANSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# "Needs you" means the agent is presenting a selection prompt (a question
# with choices, or a permission request), never that its text sounds like a
# request. A prompt is a cursor on a numbered option, e.g. "❯ 1. Yes" in
# Claude Code or "› 1. Yes, proceed" in Codex, plus at least one more option.
SELECTED_OPTION_LINE = re.compile(r"^\s*[❯›▶]\s*\d+\.\s+\S")
OPTION_LINE = re.compile(r"^\s*(?:[❯›▶]\s*)?\d+\.\s+\S")
SELECTION_TAIL_LINES = 25
# Footer of Claude Code's question and permission dialogs, e.g.
# "Enter to select · Tab/Arrow keys to navigate · Esc to cancel". Anchored to
# the line start so the same words inside agent output don't match.
DIALOG_FOOTER = re.compile(r"^ ?(?:Enter to select|Esc to cancel)\b")
# Codex, OpenCode, and older Claude Code builds show an interrupt hint while working.
WORKING_HINT = re.compile(r"\besc\s+(?:to\s+)?interrupt\b", re.IGNORECASE)
ACTIVITY_TAIL_LINES = 15
# Renamed sessions (/rename) embed the name in the top border:
# "──────── openapi-typed-frontend-client ─".
INPUT_BOX_BORDER = re.compile(r"^─{10,}(?:\s.*\s─+)?$")
# First line inside the input box: "❯ " (Claude), "> " (agy), "› " (Codex), or "! " in bash mode.
PROMPT_INPUT_LINE = re.compile(r"^[❯>!›](?:\s|$)")
# Claude Code spinner, e.g. "✽ Hatching… (16s · ↓ 1.2k tokens)". Once a turn
# ends it becomes "✻ Crunched for 1m 28s", which has no ellipsis.
SPINNER_LINE = re.compile(r"^[^\s\w]\s+\w[\w\s'-]*…\s*\((?:\d+h\s*)?(?:\d+m\s*)?\d+s\b")
# Antigravity CLI (agy) renders a Braille spinner above its step checklist and input box.
BRAILLE_SPINNER_LINE = re.compile(r"^[\u2801-\u28ff]\s+\S")
AGY_SPINNER_LOOKBACK_LINES = 15
BACKGROUND_WAIT = re.compile(r"\bWaiting for \d+ background agents? to finish\b")
BACKGROUND_AGENT_ROW = re.compile(r"\d+s\s*·\s*↓\s*[\d.]+[kKmM]?\s+tokens\b")


def strip_ansi(text: str) -> str:
    return ANSI_PATTERN.sub("", text)


def pane_requires_user_feedback(lines: list[str]) -> bool:
    """True only when the pane is showing a selection prompt for the user."""
    cleaned = _clean_lines(lines)
    if not cleaned:
        return False
    return _pane_requires_user_feedback_cleaned(cleaned, _input_box_borders(cleaned))


def _pane_requires_user_feedback_cleaned(
    cleaned: list[str], box: tuple[int, int] | None
) -> bool:
    if not cleaned or _has_prompt_input_box(cleaned, box):
        return False
    tail = cleaned[-SELECTION_TAIL_LINES:]
    if any(DIALOG_FOOTER.match(line) for line in tail):
        return True
    if not any(SELECTED_OPTION_LINE.match(line) for line in tail):
        return False
    return sum(bool(OPTION_LINE.match(line)) for line in tail) >= 2


def age_minutes(ts: float | None, now: float | None = None) -> float | None:
    if ts is None:
        return None
    current = dt.datetime.now().timestamp() if now is None else now
    return max(0.0, (current - ts) / 60.0)


def _score_session_with_context(
    rec: SessionRecord,
    matching: list[ProcessInfo],
    active_minutes: int,
    recent_hours: int,
    normalized_cwds: dict[int, str | None] | None,
    now: float,
) -> None:
    for proc in matching:
        if rec.session_id and rec.session_id in proc.session_ids:
            rec.matched_process = proc
            rec.score += 70
            rec.reasons.append("session id matched process command")
            break

    if rec.matched_process is None and rec.cwd:
        for proc in matching:
            if not proc.cwd:
                continue
            proc_cwd = (
                normalized_cwds.get(proc.pid)
                if normalized_cwds is not None
                else normalize_cwd(proc.cwd)
            )
            if proc_cwd == rec.cwd:
                rec.matched_process = proc
                rec.score += 45
                rec.reasons.append("cwd matched running process")
                break

    mins = age_minutes(rec.last_write, now)
    if mins is not None:
        if mins <= active_minutes:
            rec.score += 35
            rec.reasons.append(f"session file updated within {active_minutes} minutes")
        elif mins <= recent_hours * 60:
            rec.score += 15
            rec.reasons.append(f"session file updated within {recent_hours} hours")

    if rec.matched_process is not None and rec.matched_process.tty:
        rec.score += 10
        rec.reasons.append("interactive tty detected")

    if rec.matched_process is not None:
        runtime = rec.matched_process.etime_seconds
        if runtime is not None and runtime <= active_minutes * 60:
            rec.score += 10
            rec.reasons.append("process started recently")

    if rec.score >= 70:
        rec.status = "active"
    elif rec.score >= 30:
        rec.status = "recent"
    else:
        rec.status = "stale"


def score_session(
    rec: SessionRecord,
    processes: list[ProcessInfo],
    active_minutes: int,
    recent_hours: int,
) -> None:
    matching = [p for p in processes if p.tool == rec.tool]
    _score_session_with_context(
        rec, matching, active_minutes, recent_hours, None, time.time()
    )


def score_sessions(
    records: list[SessionRecord],
    processes: list[ProcessInfo],
    active_minutes: int,
    recent_hours: int,
) -> None:
    """Batch-score records, normalizing each process cwd and grouping by tool once."""
    if not records:
        return
    by_tool: dict[str, list[ProcessInfo]] = {}
    normalized_cwds: dict[int, str | None] = {}
    for proc in processes:
        by_tool.setdefault(proc.tool, []).append(proc)
        if proc.cwd:
            normalized_cwds[proc.pid] = normalize_cwd(proc.cwd)
    now = time.time()
    for rec in records:
        _score_session_with_context(
            rec,
            by_tool.get(rec.tool, []),
            active_minutes,
            recent_hours,
            normalized_cwds,
            now,
        )


def _clean_lines(lines: list[str]) -> list[str]:
    return [strip_ansi(line).rstrip() for line in lines if line.strip()]


def _input_box_borders(lines: list[str]) -> tuple[int, int] | None:
    """Return (top, bottom) indexes of the last bordered input box, if any."""
    borders = [i for i, line in enumerate(lines) if INPUT_BOX_BORDER.match(line)]
    if len(borders) < 2:
        return None
    return borders[-2], borders[-1]


def _has_prompt_input_box(
    lines: list[str], box: tuple[int, int] | None = None
) -> bool:
    """True when Claude Code's normal input box (not a dialog) is on screen.

    Claude Code swaps the input box for its question and permission dialogs, so
    a visible input box means nothing is waiting on the user, whatever the
    agent's last message says.
    """
    if box is None:
        box = _input_box_borders(lines)
    if box is None or box[1] - box[0] < 2:
        return False
    first = lines[box[0] + 1]
    return bool(PROMPT_INPUT_LINE.match(first)) and not SELECTED_OPTION_LINE.match(first)


def _pane_is_working_cleaned(
    cleaned: list[str], box: tuple[int, int] | None
) -> bool:
    if not cleaned:
        return False
    if any(WORKING_HINT.search(line) for line in cleaned[-ACTIVITY_TAIL_LINES:]):
        return True

    if box is None:
        return False
    top, bottom = box
    # Claude Code draws its spinner just above the input box and lists running
    # background agents in the footer below it; scrollback is ignored.
    above = cleaned[max(0, top - 3):top]
    if any(SPINNER_LINE.match(line) or BACKGROUND_WAIT.search(line) for line in above):
        return True
    # Antigravity CLI draws a Braille spinner above a multi-line step checklist.
    agy_above = cleaned[max(0, top - AGY_SPINNER_LOOKBACK_LINES):top]
    if any(BRAILLE_SPINNER_LINE.match(line) for line in agy_above):
        return True
    return any(BACKGROUND_AGENT_ROW.search(line) for line in cleaned[bottom + 1:])


def pane_is_working(lines: list[str]) -> bool:
    cleaned = _clean_lines(lines)
    if not cleaned:
        return False
    return _pane_is_working_cleaned(cleaned, _input_box_borders(cleaned))


def classify_pane_activity(
    records: list[SessionRecord],
    preview_callback: Callable[[SessionRecord, int], list[str]],
    limit: int = 30,
) -> None:
    """Mark live sessions as waiting (needs input), active (working), or idle."""
    records_by_pane_id: dict[str, SessionRecord] = {}
    for rec in records:
        if rec.tmux_pane is None or rec.tmux_pane.pane_id in records_by_pane_id:
            continue
        records_by_pane_id[rec.tmux_pane.pane_id] = rec

    if not records_by_pane_id:
        return

    previews_by_pane_id: dict[str, list[str]] | None = None
    if preview_callback is capture_tmux_pane_preview:
        previews_by_pane_id = capture_tmux_pane_previews(records_by_pane_id, limit)

    if previews_by_pane_id is None:
        previews_by_pane_id = {}
        max_workers = min(8, len(records_by_pane_id))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(preview_callback, rec, limit): pane_id
                for pane_id, rec in records_by_pane_id.items()
            }
            for future, pane_id in futures.items():
                previews_by_pane_id[pane_id] = future.result()

    # Analyze each pane's lines once even if multiple records share a pane.
    pane_state: dict[str, tuple[bool, bool]] = {}
    for pane_id, preview in previews_by_pane_id.items():
        cleaned = _clean_lines(preview)
        box = _input_box_borders(cleaned) if cleaned else None
        needs_feedback = _pane_requires_user_feedback_cleaned(cleaned, box)
        working = False if needs_feedback else _pane_is_working_cleaned(cleaned, box)
        pane_state[pane_id] = (needs_feedback, working)

    for rec in records:
        if rec.tmux_pane is None:
            continue
        needs_feedback, pane_working = pane_state.get(
            rec.tmux_pane.pane_id, (False, False)
        )
        if not needs_feedback:
            is_working = pane_working or (
                rec.tool == "agy" and rec.metadata.get("run_state") == "running"
            )
            if rec.status == "active" and not is_working:
                rec.status = "idle"
                reason = "tmux pane shows no work in progress"
                if reason not in rec.reasons:
                    rec.reasons.append(reason)
            continue
        rec.requires_user_feedback = True
        rec.status = "waiting"
        reason = "tmux pane is showing a selection prompt"
        if reason not in rec.reasons:
            rec.reasons.append(reason)


def add_process_only_records(
    records: list[SessionRecord], processes: list[ProcessInfo]
) -> list[SessionRecord]:
    matched_pids = {
        rec.matched_process.pid for rec in records if rec.matched_process is not None
    }

    for proc in processes:
        if proc.pid in matched_pids:
            continue
        rec = SessionRecord(
            tool=proc.tool,
            session_id=proc.session_ids[0] if proc.session_ids else f"pid-{proc.pid}",
            path=None,
            last_write=None,
            cwd=normalize_cwd(proc.cwd),
            metadata={"title": BLANK_SESSION_TITLE},
            matched_process=proc,
            score=80,
            status="active",
            reasons=["running process without a matching session file"],
        )
        if proc.tty:
            rec.score += 10
            rec.reasons.append("interactive tty detected")
        records.append(rec)

    return records


def sort_records(records: list[SessionRecord]) -> list[SessionRecord]:
    status_order = {"waiting": 0, "active": 1, "idle": 2, "recent": 3, "stale": 4}
    return sorted(
        records,
        key=lambda r: (
            status_order.get(r.status, 99),
            -(r.score or 0),
            -(r.last_write or 0),
            r.tool,
            r.session_id,
        ),
    )
