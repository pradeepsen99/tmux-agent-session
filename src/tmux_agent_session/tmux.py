from __future__ import annotations

import subprocess
import uuid

from .commands import run_command
from .models import SessionRecord, TmuxPane
from .processes import normalize_tty
from .session_files import normalize_cwd


def detect_tmux_panes() -> list[TmuxPane]:
    output = run_command(
        [
            "tmux",
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{window_index}\t#{window_name}\t#{pane_index}\t#{pane_id}\t#{pane_tty}\t#{pane_current_path}",
        ]
    )
    panes: list[TmuxPane] = []
    for raw_line in output.splitlines():
        line = raw_line.rstrip("\n")
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        (
            session_name,
            window_index,
            window_name,
            pane_index,
            pane_id,
            pane_tty,
            pane_current_path,
        ) = parts
        panes.append(
            TmuxPane(
                session_name=session_name,
                window_index=window_index,
                window_name=window_name,
                pane_index=pane_index,
                pane_id=pane_id,
                pane_tty=normalize_tty(pane_tty),
                pane_current_path=normalize_cwd(pane_current_path),
            )
        )
    return panes


def attach_tmux_panes(records: list[SessionRecord], panes: list[TmuxPane]) -> None:
    panes_by_tty = {pane.pane_tty: pane for pane in panes if pane.pane_tty is not None}
    for rec in records:
        if rec.matched_process is None:
            continue
        rec.tmux_pane = panes_by_tty.get(normalize_tty(rec.matched_process.tty))


def deduplicate_tmux_pane_records(
    records: list[SessionRecord], tool: str
) -> list[SessionRecord]:
    best_by_pane: dict[str, tuple[int, SessionRecord]] = {}

    for index, rec in enumerate(records):
        if rec.tool != tool or rec.tmux_pane is None:
            continue
        current = best_by_pane.get(rec.tmux_pane.pane_id)
        if current is None or _tmux_pane_record_rank(rec, index) > _tmux_pane_record_rank(
            current[1], current[0]
        ):
            best_by_pane[rec.tmux_pane.pane_id] = (index, rec)

    kept = {id(rec) for _, rec in best_by_pane.values()}
    return [
        rec
        for rec in records
        if rec.tool != tool or rec.tmux_pane is None or id(rec) in kept
    ]


def _tmux_pane_record_rank(rec: SessionRecord, index: int) -> tuple[int, float, int]:
    return (rec.score, rec.last_write or 0.0, -index)


def tmux_target(rec: SessionRecord) -> str:
    if rec.tmux_pane is None:
        return "—"
    return (
        f"{rec.tmux_pane.session_name}:{rec.tmux_pane.window_index}."
        f"{rec.tmux_pane.pane_index}"
    )


def focus_tmux_pane(rec: SessionRecord) -> bool:
    if rec.tmux_pane is None:
        return False

    cmd = [
        "tmux",
        "switch-client",
        "-t",
        rec.tmux_pane.session_name,
        ";",
        "select-window",
        "-t",
        f"{rec.tmux_pane.session_name}:{rec.tmux_pane.window_index}",
        ";",
        "select-pane",
        "-t",
        rec.tmux_pane.pane_id,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except OSError:
        return False
    return result.returncode == 0


def capture_tmux_pane_preview(rec: SessionRecord, limit: int = 12) -> list[str]:
    if rec.tmux_pane is None:
        return []

    try:
        result = subprocess.run(
            [
                "tmux",
                "capture-pane",
                "-p",
                "-e",
                "-t",
                rec.tmux_pane.pane_id,
                "-S",
                f"-{max(1, limit)}",
            ],
            capture_output=True,
            text=True,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []

    lines = [line.rstrip() for line in result.stdout.splitlines()]
    if len(lines) > limit:
        lines = lines[-limit:]
    return lines


def capture_tmux_pane_previews(
    records_by_pane_id: dict[str, SessionRecord], limit: int = 30
) -> dict[str, list[str]] | None:
    """Capture previews for multiple panes in one ``tmux`` invocation.

    Returns ``None`` if the batched command fails (e.g. a pane disappeared
    mid-capture) so the caller can fall back to per-pane captures.
    """
    if not records_by_pane_id:
        return {}
    if len(records_by_pane_id) == 1:
        pane_id, rec = next(iter(records_by_pane_id.items()))
        return {pane_id: capture_tmux_pane_preview(rec, limit)}

    marker = f"__TAS_PANE_{uuid.uuid4().hex}__"
    start_line = f"-{max(1, limit)}"
    cmd: list[str] = ["tmux"]
    for index, pane_id in enumerate(records_by_pane_id):
        if index:
            cmd.append(";")
        cmd.extend(
            [
                "display-message",
                "-p",
                f"{marker}:{pane_id}",
                ";",
                "capture-pane",
                "-p",
                "-e",
                "-t",
                pane_id,
                "-S",
                start_line,
            ]
        )

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None

    prefix = f"{marker}:"
    previews: dict[str, list[str]] = {pane_id: [] for pane_id in records_by_pane_id}
    current_pane: str | None = None
    for raw_line in result.stdout.splitlines():
        if raw_line.startswith(prefix):
            pane_id = raw_line[len(prefix) :]
            if pane_id in previews:
                current_pane = pane_id
                continue
        if current_pane is not None:
            previews[current_pane].append(raw_line.rstrip())

    for pane_id, lines in previews.items():
        if len(lines) > limit:
            previews[pane_id] = lines[-limit:]
    return previews
