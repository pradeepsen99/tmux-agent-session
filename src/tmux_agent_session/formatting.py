from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path
from typing import Any

from .models import SessionRecord
from .tmux import tmux_target


# Ranked by utility in the picker: these fields are the most useful for deciding
# which session to jump into without having to inspect the backing files.
PICKER_METADATA_PRIMARY = [
    ("Model", ("model",)),
    ("Summary", ("summary", "title")),
    ("Approval", ("approval_policy",)),
    ("Activity", ("timestamp", "updated_at", "created_at")),
    ("Origin", ("originator", "source")),
]
PICKER_METADATA_SECONDARY = [
    ("Provider", ("model_provider",)),
    ("CLI", ("cli_version",)),
    ("Style", ("personality",)),
    ("State", ("status",)),
]


def format_ts(ts: float | None) -> str:
    if ts is None:
        return "—"
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_iso_ts(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return text


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if sec or not parts:
        parts.append(f"{sec}s")
    return " ".join(parts)


def format_age(ts: float | None, now: float | None = None) -> str | None:
    if ts is None:
        return None
    seconds = max(0, int((time.time() if now is None else now) - ts))
    if seconds < 60:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return None


def truncate(text: str | None, width: int) -> str:
    if not text:
        return "—"
    if len(text) <= width:
        return text
    return text[: width - 1] + "…"


def pad(text: str | None, width: int) -> str:
    return truncate(text, width).ljust(width)


def metadata_text(key: str, value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if key in {"summary", "title"} and text.lower() in {"none", "null"}:
            return None
        if key in {"timestamp", "updated_at", "created_at"}:
            return format_iso_ts(text)
        return text
    if isinstance(value, (int, float, bool)):
        return str(value)
    return None


def first_metadata_value(rec: SessionRecord, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        text = metadata_text(key, rec.metadata.get(key))
        if text:
            return text
    return None


def joined_metadata_value(rec: SessionRecord, keys: tuple[str, ...]) -> str | None:
    values: list[str] = []
    for key in keys:
        text = metadata_text(key, rec.metadata.get(key))
        if text and text not in values:
            values.append(text)
    if not values:
        return None
    return " / ".join(values)


def picker_metadata_items(rec: SessionRecord, limit: int = 5) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    used_labels: set[str] = set()

    for label, keys in PICKER_METADATA_PRIMARY:
        value = (
            joined_metadata_value(rec, keys)
            if label == "Origin"
            else first_metadata_value(rec, keys)
        )
        if value:
            items.append((label, value))
            used_labels.add(label)

    for label, keys in PICKER_METADATA_SECONDARY:
        if len(items) >= limit or label in used_labels:
            break
        value = first_metadata_value(rec, keys)
        if value:
            items.append((label, value))

    return items[:limit]


def display_cwd(rec: SessionRecord) -> str | None:
    cwd = rec.cwd or (rec.matched_process.cwd if rec.matched_process else None)
    if not cwd:
        return None
    return Path(cwd).name or cwd


SESSION_VIEWS = ("directory", "recent")
DEFAULT_SESSION_VIEW = "directory"
SESSION_VIEW_LABELS = {"directory": "By directory", "recent": "Last used"}


def record_cwd(rec: SessionRecord) -> str | None:
    return rec.cwd or (rec.matched_process.cwd if rec.matched_process else None)


def directory_name(rec: SessionRecord) -> str | None:
    cwd = record_cwd(rec)
    return (Path(cwd).name or cwd) if cwd else None


def sort_records_by_last_used(records: list[SessionRecord]) -> list[SessionRecord]:
    """Most recently written first; sessions with no known write time sink to the end."""
    return sorted(records, key=lambda rec: (rec.last_write is None, -(rec.last_write or 0)))


def group_records_for_view(
    records: list[SessionRecord], view: str
) -> list[tuple[str | None, list[SessionRecord]]]:
    """Arrange records for a session view; a None label means an ungrouped list."""
    if view == "recent":
        return [(None, sort_records_by_last_used(records))] if records else []
    return list(group_records_by_directory(records))


def group_records_by_directory(
    records: list[SessionRecord],
) -> list[tuple[str, list[SessionRecord]]]:
    """Group by full cwd, keeping the existing session order within each group."""
    groups: dict[str, list[SessionRecord]] = {}
    for rec in records:
        cwd = record_cwd(rec)
        key = str(Path(cwd)) if cwd else ""
        groups.setdefault(key, []).append(rec)

    names = {cwd: Path(cwd).name or cwd for cwd in groups if cwd}
    counts: dict[str, int] = {}
    for name in names.values():
        counts[name] = counts.get(name, 0) + 1

    result = []
    for cwd in sorted(groups, key=lambda cwd: (not cwd, names.get(cwd, "").casefold(), cwd)):
        name = names.get(cwd, "Unknown directory")
        label = cwd if cwd and counts[name] > 1 else name
        result.append((label, groups[cwd]))
    return result


def display_model(rec: SessionRecord) -> str | None:
    model = first_metadata_value(rec, ("model",))
    if model:
        return model
    provider = first_metadata_value(rec, ("model_provider",))
    return provider


def short_model(model: str | None) -> str | None:
    """Compact model name for list rows; the tool name is already shown alongside."""
    if not model:
        return model
    return re.sub(r"-\d{8}$", "", model.removeprefix("claude-"))


# Named ANSI colors (not RGB) so the picker inherits the terminal's theme,
# the way fzf, lazygit, and git do. Values are Rich color names.
PALETTE = {
    "accent": "cyan",
    "muted": "bright_black",
    "border": "bright_black",
}

STATUS_STYLES = {
    "waiting": "bold yellow",
    "active": "bold green",
    "idle": "bright_black",
    "recent": "blue",
    "stale": "magenta",
}


# Statuses whose agent process is still running in a tmux pane.
LIVE_STATUSES = {"waiting", "active", "idle"}


def status_text(status: str):
    from rich.text import Text

    return Text(status, style=STATUS_STYLES.get(status, ""))


def process_summary(rec: SessionRecord) -> str:
    if rec.matched_process is None:
        return "—"
    parts = [f"pid {rec.matched_process.pid}"]
    if rec.matched_process.tty:
        parts.append(rec.matched_process.tty)
    runtime = format_duration(rec.matched_process.etime_seconds)
    if runtime != "—":
        parts.append(runtime)
    return " ".join(parts)


def record_details(rec: SessionRecord) -> str:
    details: list[str] = []
    if rec.requires_user_feedback:
        details.append("requires user feedback")
    model = display_model(rec)
    if model:
        details.append(f"model {model}")
    process = process_summary(rec)
    if process != "—":
        details.append(process)
    updated = format_ts(rec.last_write)
    if updated != "—":
        details.append(updated)
    summary = first_metadata_value(rec, ("summary", "title"))
    if summary:
        details.append(summary)
    return " | ".join(details) if details else "—"


def view_heading(view: str) -> str:
    return f"Agent sessions  ·  View: {SESSION_VIEW_LABELS.get(view, view)}"


def print_table(
    records: list[SessionRecord], console: Any | None = None, view: str = DEFAULT_SESSION_VIEW
) -> None:
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    output = console or Console()
    output.print(Text(view_heading(view), style="bold"))
    if not records:
        output.print(Text("No sessions available.", style="dim"))
    for directory, group in group_records_for_view(records, view):
        output.print()
        if directory is not None:
            heading = Text(directory, style="bold")
            heading.append(f"  {len(group)}", style="dim")
            output.print(heading)
        table = Table(box=None, expand=True, padding=(0, 1), header_style="dim")
        table.add_column("", width=1)
        if directory is None:
            table.add_column("DIRECTORY", no_wrap=True, overflow="ellipsis", max_width=24)
        table.add_column("TOOL", no_wrap=True)
        table.add_column("STATUS", no_wrap=True)
        table.add_column("TARGET", no_wrap=True)
        table.add_column("DETAILS", ratio=1, overflow="fold")
        for rec in group:
            marker = "●" if rec.status in LIVE_STATUSES else "○"
            cells = [Text(marker, style=status_text(rec.status).style)]
            if directory is None:
                cells.append(Text(directory_name(rec) or "—"))
            cells.extend([
                Text(rec.tool),
                status_text(rec.status),
                Text(tmux_target(rec)),
                Text(record_details(rec)),
            ])
            table.add_row(*cells)
        output.print(table)


def print_json(records: list[SessionRecord]) -> None:
    payload = []
    for rec in records:
        payload.append(
            {
                "tool": rec.tool,
                "status": rec.status,
                "session_id": rec.session_id,
                "path": str(rec.path) if rec.path is not None else None,
                "last_write": format_ts(rec.last_write),
                "cwd": rec.cwd,
                "metadata": rec.metadata,
                "score": rec.score,
                "requires_user_feedback": rec.requires_user_feedback,
                "reasons": rec.reasons,
                "tmux": None
                if rec.tmux_pane is None
                else {
                    "session_name": rec.tmux_pane.session_name,
                    "window_index": rec.tmux_pane.window_index,
                    "window_name": rec.tmux_pane.window_name,
                    "pane_index": rec.tmux_pane.pane_index,
                    "pane_id": rec.tmux_pane.pane_id,
                    "pane_tty": rec.tmux_pane.pane_tty,
                    "target": tmux_target(rec),
                },
                "process": None
                if rec.matched_process is None
                else {
                    "pid": rec.matched_process.pid,
                    "ppid": rec.matched_process.ppid,
                    "tty": rec.matched_process.tty,
                    "cwd": rec.matched_process.cwd,
                    "etime_seconds": rec.matched_process.etime_seconds,
                    "command": rec.matched_process.command,
                },
            }
        )
    print(json.dumps(payload, indent=2))


def tmux_status_text(records: list[SessionRecord]) -> str:
    """Render a tmux status-line segment: working, needs-you, and idle counts.

    Only foreground styles are emitted so the segment inherits whatever
    background block tmux.conf wraps around ``#(tas --status)``.
    """
    segments = (
        ("active", "#[fg=colour46]● {} live"),
        ("waiting", "#[fg=colour214,bold]▲ {} need you#[nobold]"),
        ("idle", "#[fg=colour250]○ {} idle"),
    )
    parts = []
    for status, template in segments:
        count = sum(rec.status == status for rec in records)
        if count:
            parts.append(template.format(count))
    return " ".join(parts) or "#[fg=colour250]○ 0 agents"
