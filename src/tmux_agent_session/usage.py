"""Rolling Claude Code and Antigravity (agy) token usage with estimated API cost from transcripts."""
from __future__ import annotations

import bisect
import datetime as dt
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from .session_cache import CACHE_ENABLED, fingerprint, resolve_cached_path


USAGE_WINDOW_SECONDS = 24 * 60 * 60
USAGE_HISTORY_DAYS = 14
USAGE_CACHE_VERSION = 1


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens. Cache writes bill at 1.25x input (5m TTL) or 2x input (1h TTL)."""

    input: float
    output: float
    cache_read: float

    @property
    def cache_write_5m(self) -> float:
        return self.input * 1.25

    @property
    def cache_write_1h(self) -> float:
        return self.input * 2


# Anthropic first-party API list prices as of 2026-10. Keys are model id prefixes;
# the longest match wins so dated ids like claude-haiku-4-5-20251001 resolve.
CLAUDE_PRICES: dict[str, ModelPrice] = {
    "claude-fable-5-1": ModelPrice(10.00, 50.00, 0.25),
    "claude-mythos-5-1": ModelPrice(10.00, 50.00, 0.25),
    "claude-fable-5": ModelPrice(10.00, 50.00, 1.00),
    "claude-mythos-5": ModelPrice(10.00, 50.00, 1.00),
    "claude-opus-5-5": ModelPrice(4.00, 20.00, 0.20),
    "claude-opus-5": ModelPrice(5.00, 25.00, 0.50),
    "claude-opus-4-8": ModelPrice(5.00, 25.00, 0.50),
    "claude-opus-4-7": ModelPrice(5.00, 25.00, 0.50),
    "claude-opus-4-6": ModelPrice(5.00, 25.00, 0.50),
    "claude-opus-4-5": ModelPrice(5.00, 25.00, 0.50),
    "claude-sonnet-5-5": ModelPrice(2.00, 10.00, 0.20),
    "claude-sonnet-5": ModelPrice(2.00, 10.00, 0.20),
    "claude-sonnet-4-6": ModelPrice(3.00, 15.00, 0.30),
    "claude-sonnet-4-5": ModelPrice(3.00, 15.00, 0.30),
    "claude-haiku-5-5": ModelPrice(0.10, 0.50, 0.01),
    "claude-haiku-4-5": ModelPrice(1.00, 5.00, 0.10),
}
# Google Gemini API list prices as of 2026-11. Effort/variant suffixes such as
# gemini-4-neon-high and gemini-4-neon-xhigh resolve via prefix matching.
GEMINI_PRICES: dict[str, ModelPrice] = {
    "gemini-4-argon": ModelPrice(4.00, 20.00, 0.20),
    "gemini-4-carbon": ModelPrice(4.00, 20.00, 0.20),
    "gemini-4-neon": ModelPrice(3.00, 15.00, 0.15),
    "gemini-4-hydrogen": ModelPrice(1.50, 7.50, 0.075),
    "gemini-3.8-flash": ModelPrice(0.75, 3.75, 0.075),
    "gemini-3.7-flash": ModelPrice(0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": ModelPrice(0.30, 2.50, 0.03),
    "gemini-3.1-pro": ModelPrice(2.00, 12.00, 0.20),
    "gemini-3.1-flash-lite": ModelPrice(0.25, 1.50, 0.025),
    "gemini-3-pro": ModelPrice(2.00, 12.00, 0.20),
    "gemini-3-flash": ModelPrice(0.50, 3.00, 0.05),
    "gemini-2.5-pro": ModelPrice(1.25, 10.00, 0.125),
    "gemini-2.5-flash-lite": ModelPrice(0.10, 0.40, 0.01),
    "gemini-2.5-flash": ModelPrice(0.30, 2.50, 0.03),
}
MODEL_PRICES: dict[str, ModelPrice] = {**CLAUDE_PRICES, **GEMINI_PRICES}
# Models that bill prompts above a token threshold at a higher tier.
LONG_CONTEXT_PRICES: dict[str, tuple[int, ModelPrice]] = {
    "claude-haiku-5-5": (100_000, ModelPrice(0.50, 2.50, 0.05)),
    "gemini-3.1-pro": (200_000, ModelPrice(4.00, 18.00, 0.40)),
    "gemini-3-pro": (200_000, ModelPrice(4.00, 18.00, 0.40)),
    "gemini-2.5-pro": (200_000, ModelPrice(2.50, 15.00, 0.25)),
}
# Fast mode (Opus 5 / Opus 5.5) runs at 2x standard rates.
FAST_MODE_MULTIPLIER = 2.0


@lru_cache(maxsize=256)
def _price_key(model: str) -> str | None:
    normalized = model.strip().lower().removeprefix("models/")
    matches = [key for key in MODEL_PRICES if normalized == key or normalized.startswith(key + "-")]
    return max(matches, key=len) if matches else None


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


@dataclass(frozen=True)
class UsageEntry:
    timestamp: float
    model: str
    input_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    cache_read_tokens: int
    output_tokens: int
    fast: bool = False
    tool: str = "claude"

    @classmethod
    def from_usage(cls, timestamp: float, model: str, usage: dict[str, Any]) -> UsageEntry:
        creation = usage.get("cache_creation")
        if isinstance(creation, dict):
            write_5m = _int(creation.get("ephemeral_5m_input_tokens"))
            write_1h = _int(creation.get("ephemeral_1h_input_tokens"))
        else:
            write_5m = _int(usage.get("cache_creation_input_tokens"))
            write_1h = 0
        return cls(
            timestamp=timestamp,
            model=model,
            input_tokens=_int(usage.get("input_tokens")),
            cache_write_5m_tokens=write_5m,
            cache_write_1h_tokens=write_1h,
            cache_read_tokens=_int(usage.get("cache_read_input_tokens")),
            output_tokens=_int(usage.get("output_tokens")),
            fast=usage.get("speed") == "fast",
            tool="claude",
        )

    @classmethod
    def from_agy_entry(cls, timestamp: float, model: str, item: dict[str, Any]) -> UsageEntry:
        return cls(
            timestamp=timestamp,
            model=model,
            input_tokens=_int(item.get("input_tokens")),
            cache_write_5m_tokens=_int(item.get("cache_write_tokens")),
            cache_write_1h_tokens=0,
            cache_read_tokens=_int(item.get("cache_read_tokens")),
            output_tokens=_int(item.get("output_tokens")),
            tool="agy",
        )

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_write_5m_tokens + self.cache_write_1h_tokens + self.cache_read_tokens

    def cost(self) -> float | None:
        key = _price_key(self.model)
        if key is None:
            return None
        price = MODEL_PRICES[key]
        long_context = LONG_CONTEXT_PRICES.get(key)
        if long_context is not None and self.prompt_tokens > long_context[0]:
            price = long_context[1]
        dollars = (
            self.input_tokens * price.input
            + self.cache_write_5m_tokens * price.cache_write_5m
            + self.cache_write_1h_tokens * price.cache_write_1h
            + self.cache_read_tokens * price.cache_read
            + self.output_tokens * price.output
        ) / 1_000_000
        return dollars * FAST_MODE_MULTIPLIER if self.fast else dollars


@dataclass
class UsageTotals:
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    unpriced_models: set[str] = field(default_factory=set)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens + self.output_tokens

    def add(self, entry: UsageEntry) -> None:
        self._add_with_cost(entry, entry.cost())

    def _add_with_cost(self, entry: UsageEntry, cost: float | None) -> None:
        self.input_tokens += entry.input_tokens
        self.cache_write_tokens += entry.cache_write_5m_tokens + entry.cache_write_1h_tokens
        self.cache_read_tokens += entry.cache_read_tokens
        self.output_tokens += entry.output_tokens
        if cost is None:
            self.unpriced_models.add(entry.model)
        else:
            self.cost += cost


def _parse_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_usage_entries(path: Path) -> dict[tuple[str, str], UsageEntry]:
    """Map (message id, request id) -> usage for each assistant response in a Claude transcript.

    Claude writes one line per content block, each repeating the message's usage,
    so entries are keyed to count every response once (the last line wins).
    """
    entries: dict[tuple[str, str], UsageEntry] = {}
    try:
        with path.open("rb") as f:
            for line in f:
                if b'"usage"' not in line:
                    continue
                try:
                    item = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(item, dict) or item.get("type") != "assistant":
                    continue
                message = item.get("message")
                if not isinstance(message, dict):
                    continue
                usage = message.get("usage")
                model = message.get("model")
                timestamp = _parse_timestamp(item.get("timestamp"))
                if not isinstance(usage, dict) or not isinstance(model, str) or timestamp is None:
                    continue
                if model.startswith("<"):  # e.g. "<synthetic>" placeholder turns
                    continue
                key = (str(message.get("id") or ""), str(item.get("requestId") or item.get("uuid") or ""))
                entries[key] = UsageEntry.from_usage(timestamp, model, usage)
    except OSError:
        return {}
    return entries


def read_agy_usage_entries(path: Path) -> dict[tuple[str, str], UsageEntry]:
    """Read per-turn token usage from an Antigravity (agy) transcript.jsonl file."""
    entries: dict[tuple[str, str], UsageEntry] = {}
    file_key = f"agy:{path}"
    try:
        with path.open("rb") as f:
            for line_no, line in enumerate(f):
                if b'"PLANNER_RESPONSE"' not in line:
                    continue
                try:
                    item = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(item, dict) or item.get("type") != "PLANNER_RESPONSE":
                    continue
                model = item.get("model")
                raw_created_at = item.get("created_at")
                timestamp = _parse_timestamp(raw_created_at)
                if not isinstance(model, str) or not model.strip() or timestamp is None:
                    continue
                model = model.strip()
                if model.startswith("<"):
                    continue
                entry = UsageEntry.from_agy_entry(timestamp, model, item)
                if entry.prompt_tokens == 0 and entry.output_tokens == 0:
                    continue
                step_index = item.get("step_index")
                step_id = str(step_index) if isinstance(step_index, int) and not isinstance(step_index, bool) else f"line:{line_no}"
                entries[(file_key, f"{step_id}:{raw_created_at}")] = entry
    except OSError:
        return {}
    return entries


def _stamp_from_stat(stat: os.stat_result) -> tuple[int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _scan_jsonl_recent(
    directory: Path, cutoff: float
) -> Iterable[tuple[Path, tuple[int, int, int, int]]]:
    stack = [str(directory)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=True):
                            st = entry.stat()
                            if st.st_mtime >= cutoff:
                                yield Path(entry.path), _stamp_from_stat(st)
                    except OSError:
                        continue
        except OSError:
            continue


def _recent_transcript_stamps(
    base_paths: Iterable[Path], cutoff: float
) -> Iterable[tuple[Path, tuple[int, int, int, int]]]:
    for base in base_paths:
        yield from _scan_jsonl_recent(base, cutoff)


def _recent_transcripts(base_paths: Iterable[Path], cutoff: float) -> Iterable[Path]:
    for path, _stamp in _recent_transcript_stamps(base_paths, cutoff):
        yield path


def _recent_agy_transcript_stamps(
    base_paths: Iterable[Path], cutoff: float
) -> Iterable[tuple[Path, tuple[int, int, int, int]]]:
    """Yield recently modified agy transcript.jsonl files with stat stamps without traversing chunks."""
    for base in base_paths:
        brain = base / "brain"
        root = brain if brain.is_dir() else base
        try:
            with os.scandir(root) as it:
                children = [entry.path for entry in it]
        except OSError:
            continue
        for child in children:
            candidate_str = os.path.join(child, ".system_generated", "logs", "transcript.jsonl")
            try:
                st = os.stat(candidate_str)
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                yield Path(candidate_str), _stamp_from_stat(st)


def _recent_agy_transcripts(base_paths: Iterable[Path], cutoff: float) -> Iterable[Path]:
    """Yield recently modified agy transcript.jsonl files without traversing chunks or full copies."""
    for path, _stamp in _recent_agy_transcript_stamps(base_paths, cutoff):
        yield path


def _serialize_usage_entries(entries: dict[tuple[str, str], UsageEntry]) -> str:
    return json.dumps(
        [
            [
                key[0],
                key[1],
                e.timestamp,
                e.model,
                e.input_tokens,
                e.cache_write_5m_tokens,
                e.cache_write_1h_tokens,
                e.cache_read_tokens,
                e.output_tokens,
                1 if e.fast else 0,
                e.tool,
            ]
            for key, e in entries.items()
        ],
        separators=(",", ":"),
    )


def _deserialize_usage_entries(payload: str) -> dict[tuple[str, str], UsageEntry] | None:
    try:
        items = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    entries: dict[tuple[str, str], UsageEntry] = {}
    try:
        for row in items:
            entries[(row[0], row[1])] = UsageEntry(
                timestamp=row[2],
                model=row[3],
                input_tokens=row[4],
                cache_write_5m_tokens=row[5],
                cache_write_1h_tokens=row[6],
                cache_read_tokens=row[7],
                output_tokens=row[8],
                fast=bool(row[9]),
                tool=row[10],
            )
    except (IndexError, TypeError):
        return None
    return entries


class _UsageDiskCache:
    """Best-effort persistent SQLite cache of per-file parsed usage entries."""

    def __init__(self) -> None:
        self.conn: sqlite3.Connection | None = None
        self.rows: dict[str, tuple[str, str]] = {}
        self.pending: list[tuple[str, int, str, str]] = []
        self.dir_cache: dict[str, str] = {}
        if not CACHE_ENABLED.get():
            return
        base = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser()
        try:
            directory = base / "tmux-agent-session"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.conn = sqlite3.connect(directory / "metadata.sqlite3", timeout=0.05)
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS usage_entries "
                "(path TEXT PRIMARY KEY, version INTEGER, fingerprint TEXT, payload TEXT)"
            )
            self.rows = {
                path: (fp, payload)
                for path, fp, payload in self.conn.execute(
                    "SELECT path, fingerprint, payload FROM usage_entries WHERE version=?",
                    (USAGE_CACHE_VERSION,),
                )
            }
        except (OSError, sqlite3.Error):
            self.close()

    def read(
        self, resolved_path: str, stamp_json: str
    ) -> dict[tuple[str, str], UsageEntry] | None:
        cached = self.rows.get(resolved_path)
        if cached is None or cached[0] != stamp_json:
            return None
        return _deserialize_usage_entries(cached[1])

    def write(
        self,
        path: Path,
        resolved_path: str,
        stamp: tuple[int, int, int, int],
        stamp_json: str,
        entries: dict[tuple[str, str], UsageEntry],
    ) -> None:
        if self.conn is None or fingerprint(path) != stamp:
            return
        self.pending.append(
            (resolved_path, USAGE_CACHE_VERSION, stamp_json, _serialize_usage_entries(entries))
        )

    def close(self) -> None:
        if self.conn is not None:
            if self.pending:
                try:
                    with self.conn:
                        self.conn.executemany(
                            "INSERT OR REPLACE INTO usage_entries VALUES (?, ?, ?, ?)",
                            self.pending,
                        )
                except sqlite3.Error:
                    pass
                self.pending.clear()
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None


@dataclass(frozen=True)
class DailyUsage:
    day: dt.date
    totals: UsageTotals
    models: dict[str, UsageTotals] = field(default_factory=dict)
    tools: dict[str, UsageTotals] = field(default_factory=dict)


@dataclass
class UsageReport:
    """Rolling-window totals plus one bucket per local calendar day, oldest first, ending today."""

    window: UsageTotals
    days: list[DailyUsage]
    tools: dict[str, UsageTotals] = field(default_factory=dict)


class UsageTracker:
    """Totals Claude and agy usage over a rolling window and recent days, re-reading only changed transcripts."""

    def __init__(
        self,
        claude_paths: list[Path] | None = None,
        agy_paths: list[Path] | None = None,
        window_seconds: int = USAGE_WINDOW_SECONDS,
        history_days: int = USAGE_HISTORY_DAYS,
    ) -> None:
        self.claude_paths = list(claude_paths or [])
        self.agy_paths = list(agy_paths or [])
        self.window_seconds = window_seconds
        self.history_days = history_days
        self.file_cache: dict[Path, tuple[tuple | None, dict[tuple[str, str], UsageEntry]]] = {}

    def _read_cached(
        self,
        path: Path,
        stamp: tuple[int, int, int, int] | None,
        reader: Callable[[Path], dict[tuple[str, str], UsageEntry]],
        live_cache: dict[Path, tuple[tuple | None, dict[tuple[str, str], UsageEntry]]],
        disk_cache: _UsageDiskCache | None = None,
    ) -> dict[tuple[str, str], UsageEntry]:
        if stamp is None:
            stamp = fingerprint(path)
        cached = self.file_cache.get(path)
        if cached is not None and stamp is not None and cached[0] == stamp:
            entries = cached[1]
        else:
            entries = None
            resolved_path: str | None = None
            stamp_json: str | None = None
            if disk_cache is not None and disk_cache.conn is not None and stamp is not None:
                try:
                    resolved_path = resolve_cached_path(path, disk_cache.dir_cache)
                    stamp_json = f"[{stamp[0]}, {stamp[1]}, {stamp[2]}, {stamp[3]}]"
                    entries = disk_cache.read(resolved_path, stamp_json)
                except OSError:
                    entries = None
            if entries is None:
                entries = reader(path)
                if (
                    disk_cache is not None
                    and disk_cache.conn is not None
                    and stamp is not None
                    and resolved_path is not None
                    and stamp_json is not None
                ):
                    disk_cache.write(path, resolved_path, stamp, stamp_json, entries)
        live_cache[path] = (stamp, entries)
        return entries

    def _entries(self, cutoff: float) -> Iterable[UsageEntry]:
        merged: dict[tuple[str, str], UsageEntry] = {}
        live_cache: dict[Path, tuple[tuple | None, dict[tuple[str, str], UsageEntry]]] = {}
        disk_cache = _UsageDiskCache()
        try:
            for path, stamp in _recent_transcript_stamps(self.claude_paths, cutoff):
                # Resumed or forked sessions copy earlier responses into new files.
                merged.update(self._read_cached(path, stamp, read_usage_entries, live_cache, disk_cache))
            for path, stamp in _recent_agy_transcript_stamps(self.agy_paths, cutoff):
                merged.update(self._read_cached(path, stamp, read_agy_usage_entries, live_cache, disk_cache))
        finally:
            disk_cache.close()
        self.file_cache = live_cache
        return merged.values()

    def report(self, now: float | None = None) -> UsageReport:
        now = time.time() if now is None else now
        window_start = now - self.window_seconds
        today = dt.datetime.fromtimestamp(now).date()
        num_days = max(1, self.history_days)
        first_day = today - dt.timedelta(days=num_days - 1)
        day_list = [
            DailyUsage(first_day + dt.timedelta(days=offset), UsageTotals())
            for offset in range(num_days)
        ]
        # Exact local midnight boundaries (handles DST 23h/25h days accurately).
        boundaries = [
            dt.datetime.combine(first_day + dt.timedelta(days=offset), dt.time()).timestamp()
            for offset in range(num_days + 1)
        ]
        history_start = boundaries[0]
        history_end = boundaries[-1]

        window = UsageTotals()
        window_tools: dict[str, UsageTotals] = {}
        for entry in self._entries(min(window_start, history_start)):
            ts = entry.timestamp
            in_window = ts >= window_start
            day: DailyUsage | None = None
            if history_start <= ts < history_end:
                day = day_list[bisect.bisect_right(boundaries, ts) - 1]
            if not in_window and day is None:
                continue
            cost = entry.cost()
            if in_window:
                window._add_with_cost(entry, cost)
                tool_totals = window_tools.get(entry.tool)
                if tool_totals is None:
                    tool_totals = UsageTotals()
                    window_tools[entry.tool] = tool_totals
                tool_totals._add_with_cost(entry, cost)
            if day is not None:
                day.totals._add_with_cost(entry, cost)
                model_totals = day.models.get(entry.model)
                if model_totals is None:
                    model_totals = UsageTotals()
                    day.models[entry.model] = model_totals
                model_totals._add_with_cost(entry, cost)
                day_tool_totals = day.tools.get(entry.tool)
                if day_tool_totals is None:
                    day_tool_totals = UsageTotals()
                    day.tools[entry.tool] = day_tool_totals
                day_tool_totals._add_with_cost(entry, cost)
        return UsageReport(window, day_list, window_tools)

    def totals(self, now: float | None = None) -> UsageTotals:
        return self.report(now).window


class ClaudeUsageTracker(UsageTracker):
    """Backwards-compatible tracker for Claude transcripts."""

    def __init__(
        self,
        base_paths: list[Path],
        window_seconds: int = USAGE_WINDOW_SECONDS,
        history_days: int = USAGE_HISTORY_DAYS,
    ) -> None:
        super().__init__(
            claude_paths=base_paths,
            agy_paths=[],
            window_seconds=window_seconds,
            history_days=history_days,
        )
        self.base_paths = self.claude_paths
