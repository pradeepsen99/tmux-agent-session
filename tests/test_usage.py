from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from pathlib import Path

import pytest

from tmux_agent_session import cli
from tmux_agent_session.picker import usage_text, usage_tooltip
from tmux_agent_session.usage import (
    ClaudeUsageTracker,
    DailyUsage,
    UsageEntry,
    UsageReport,
    UsageTotals,
    UsageTracker,
)
from tmux_agent_session.usage_view import bar_cells, day_row, model_breakdown, usage_footnote, usage_overview


NOW = 1_800_000_000.0


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def assistant_line(message_id: str, ts: float, model: str = "claude-opus-5-5", **usage) -> str:
    return json.dumps({
        "type": "assistant",
        "timestamp": iso(ts),
        "requestId": f"req_{message_id}",
        "message": {"id": message_id, "model": model, "usage": usage},
    })


def agy_planner_line(
    step_index: int,
    ts: float,
    model: str = "gemini-4-neon-high",
    *,
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    output_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> str:
    payload = {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": iso(ts),
        "model": model,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
    }
    if cache_write_tokens:
        payload["cache_write_tokens"] = cache_write_tokens
    return json.dumps(payload)


def write_agy_transcript(base: Path, conv_id: str, lines: list[str], *, filename: str = "transcript.jsonl") -> Path:
    path = base / "brain" / conv_id / ".system_generated" / "logs" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_entry_cost_uses_cache_ttl_split() -> None:
    entry = UsageEntry.from_usage(NOW, "claude-opus-5-5", {
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "cache_creation": {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 1_000_000},
    })
    # 4 input + 20 output + 0.20 read + 5 (1.25x) + 8 (2x)
    assert entry.cost() == pytest.approx(37.20)


def test_entry_cost_handles_dated_ids_fast_mode_and_unknown_models() -> None:
    usage = {"input_tokens": 1_000_000}
    assert UsageEntry.from_usage(NOW, "claude-haiku-4-5-20251001", usage).cost() == pytest.approx(1.00)
    assert UsageEntry.from_usage(NOW, "claude-opus-5", usage).cost() == pytest.approx(5.00)
    fast = UsageEntry.from_usage(NOW, "claude-opus-5-5", {**usage, "speed": "fast"})
    assert fast.cost() == pytest.approx(8.00)
    assert UsageEntry.from_usage(NOW, "gpt-5", usage).cost() is None


def test_haiku_long_context_tier() -> None:
    short = UsageEntry.from_usage(NOW, "claude-haiku-5-5", {"input_tokens": 100_000})
    long = UsageEntry.from_usage(NOW, "claude-haiku-5-5", {"input_tokens": 200_000})
    assert short.cost() == pytest.approx(0.01)
    assert long.cost() == pytest.approx(0.10)


def test_gemini_pricing_and_long_context_tiers() -> None:
    neon = UsageEntry.from_agy_entry(NOW, "gemini-4-neon-high", {
        "input_tokens": 1_000_000,
        "cache_read_tokens": 1_000_000,
        "output_tokens": 1_000_000,
    })
    # 3.00 input + 0.15 cache read + 15.00 output
    assert neon.cost() == pytest.approx(18.15)
    assert neon.tool == "agy"

    xhigh = UsageEntry.from_agy_entry(NOW, "gemini-4-neon-xhigh", {"input_tokens": 1_000_000})
    assert xhigh.cost() == pytest.approx(3.00)

    carbon = UsageEntry.from_agy_entry(NOW, "gemini-4-carbon-high", {"input_tokens": 1_000_000, "output_tokens": 1_000_000})
    assert carbon.cost() == pytest.approx(24.00)

    prefixed = UsageEntry.from_agy_entry(NOW, "models/gemini-3-flash", {"input_tokens": 1_000_000})
    assert prefixed.cost() == pytest.approx(0.50)

    pro_short = UsageEntry.from_agy_entry(NOW, "gemini-3.1-pro-preview", {"input_tokens": 100_000, "output_tokens": 10_000})
    pro_long = UsageEntry.from_agy_entry(NOW, "gemini-3.1-pro-preview", {
        "input_tokens": 100_000,
        "cache_read_tokens": 150_000,
        "output_tokens": 10_000,
    })
    # <=200k: 2/12; >200k: 4/18 with 0.40 cache read
    assert pro_short.cost() == pytest.approx((100_000 * 2.0 + 10_000 * 12.0) / 1_000_000)
    assert pro_long.cost() == pytest.approx((100_000 * 4.0 + 150_000 * 0.40 + 10_000 * 18.0) / 1_000_000)


def test_usage_tracker_reads_agy_transcripts_and_combines_with_claude(tmp_path: Path) -> None:
    now = time.time()
    claude_dir = tmp_path / "claude"
    agy_dir = tmp_path / "agy"
    claude_dir.mkdir()

    (claude_dir / "session.jsonl").write_text(
        assistant_line("msg_1", now - 60, model="claude-opus-5-5", input_tokens=1_000, output_tokens=500) + "\n",
        encoding="utf-8",
    )

    conv_lines = [
        json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": iso(now - 300), "content": "hi"}),
        # Same step_index retried at two different timestamps must both be counted.
        agy_planner_line(1, now - 200, "gemini-4-neon-high", input_tokens=2_000, cache_read_tokens=10_000, output_tokens=200),
        agy_planner_line(1, now - 100, "gemini-4-neon-high", input_tokens=3_000, cache_read_tokens=5_000, output_tokens=300),
        # Duplicate write of the same (step_index, created_at) should dedupe (last line wins).
        agy_planner_line(1, now - 100, "gemini-4-neon-high", input_tokens=3_000, cache_read_tokens=5_000, output_tokens=300),
        # Zero-token and synthetic entries are ignored.
        agy_planner_line(2, now - 90, "gemini-4-neon-high"),
        agy_planner_line(3, now - 80, "<synthetic>", input_tokens=999),
        # Entry outside rolling 24h window.
        agy_planner_line(4, now - 2 * 86400, "gemini-4-carbon-high", input_tokens=9_999),
        "not json",
    ]
    write_agy_transcript(agy_dir, "conv-main", conv_lines)
    # Full transcript and chunk files must not double count.
    write_agy_transcript(agy_dir, "conv-main", conv_lines, filename="transcript_full.jsonl")
    chunk = agy_dir / "brain" / "conv-main" / ".system_generated" / "logs" / "chunks" / "transcript" / "00000000.jsonl"
    chunk.parent.mkdir(parents=True, exist_ok=True)
    chunk.write_text("\n".join(conv_lines) + "\n", encoding="utf-8")

    # Parallel subagent conversation starting at the exact same second and step_index must not collide.
    write_agy_transcript(
        agy_dir,
        "conv-subagent",
        [agy_planner_line(1, now - 200, "gemini-4-neon-xhigh", input_tokens=1_000, output_tokens=100)],
    )

    tracker = UsageTracker(claude_paths=[claude_dir], agy_paths=[agy_dir])
    for _ in range(2):  # second pass hits per-file cache
        report = tracker.report(now=now)
        assert report.window.input_tokens == 1_000 + 2_000 + 3_000 + 1_000
        assert report.window.cache_read_tokens == 15_000
        assert report.window.output_tokens == 500 + 200 + 300 + 100
        assert report.window.unpriced_models == set()

        expected_claude_cost = (1_000 * 4.0 + 500 * 20.0) / 1_000_000
        expected_agy_cost = (6_000 * 3.0 + 15_000 * 0.15 + 600 * 15.0) / 1_000_000
        assert report.window.cost == pytest.approx(expected_claude_cost + expected_agy_cost)
        assert set(report.tools) == {"claude", "agy"}
        assert report.tools["claude"].cost == pytest.approx(expected_claude_cost)
        assert report.tools["agy"].cost == pytest.approx(expected_agy_cost)
        assert report.tools["agy"].total_tokens == 21_600

        today = report.days[-1]
        assert set(today.models) == {"claude-opus-5-5", "gemini-4-neon-high", "gemini-4-neon-xhigh"}
        assert set(today.tools) == {"claude", "agy"}


def test_tracker_dedupes_responses_and_honors_window(tmp_path: Path) -> None:
    now = time.time()
    project = tmp_path / "-tmp-project"
    (project / "session" / "subagents").mkdir(parents=True)
    (project / "session.jsonl").write_text("\n".join([
        json.dumps({"type": "user", "message": {"content": "hi"}}),
        # One response logged across two content-block lines.
        assistant_line("msg_a", now - 60, input_tokens=10, output_tokens=5),
        assistant_line("msg_a", now - 60, input_tokens=10, output_tokens=5),
        assistant_line("msg_old", now - 2 * 86400, input_tokens=999, output_tokens=999),
        assistant_line("msg_syn", now - 60, model="<synthetic>", input_tokens=7),
        "not json",
    ]) + "\n")
    (project / "session" / "subagents" / "agent-1.jsonl").write_text(
        assistant_line("msg_b", now - 120, model="claude-sonnet-5-5", cache_read_input_tokens=100) + "\n"
    )
    # A resumed session that replays msg_a must not double count it.
    (project / "resumed.jsonl").write_text(assistant_line("msg_a", now - 60, input_tokens=10, output_tokens=5) + "\n")

    tracker = ClaudeUsageTracker([tmp_path])
    for _ in range(2):  # second pass is served from the per-file cache
        totals = tracker.totals(now=now)
        assert (totals.input_tokens, totals.output_tokens, totals.cache_read_tokens) == (10, 5, 100)
        assert totals.total_tokens == 115
        assert totals.cost == pytest.approx((10 * 4 + 5 * 20 + 100 * 0.20) / 1_000_000)
        assert totals.unpriced_models == set()

    # The rolling window moves on even while the transcript stays in the daily history.
    assert tracker.totals(now=now + 3 * 86400).total_tokens == 0


def local_noon(days_ago: int) -> float:
    day = dt.date.today() - dt.timedelta(days=days_ago)
    return dt.datetime.combine(day, dt.time(12)).timestamp()


def test_report_buckets_usage_by_local_day(tmp_path: Path) -> None:
    (tmp_path / "session.jsonl").write_text("\n".join([
        assistant_line("msg_today", local_noon(0), input_tokens=10),
        assistant_line("msg_today_2", local_noon(0) - 3600, output_tokens=5),
        assistant_line("msg_two_days", local_noon(2), model="claude-sonnet-5-5", cache_read_input_tokens=100),
        assistant_line("msg_too_old", local_noon(20), input_tokens=999),
    ]) + "\n")

    report = ClaudeUsageTracker([tmp_path], history_days=7).report(now=local_noon(0) + 60)
    assert [day.day for day in report.days] == [dt.date.today() - dt.timedelta(days=n) for n in range(6, -1, -1)]
    tokens = {day.day: day.totals.total_tokens for day in report.days}
    assert tokens[dt.date.today()] == 15
    assert tokens[dt.date.today() - dt.timedelta(days=2)] == 100
    assert sum(tokens.values()) == 115
    assert report.window.total_tokens == 15
    by_day = {day.day: day for day in report.days}
    today = by_day[dt.date.today()].models
    assert set(today) == {"claude-opus-5-5"} and today["claude-opus-5-5"].total_tokens == 15
    assert set(by_day[dt.date.today() - dt.timedelta(days=2)].models) == {"claude-sonnet-5-5"}
    assert by_day[dt.date.today() - dt.timedelta(days=1)].models == {}


def test_bar_cells_track_cumulative_total() -> None:
    assert bar_cells([50, 50], 100, 10) == [5, 5]
    assert bar_cells([1, 1, 1], 3, 10) == [3, 4, 3]
    assert sum(bar_cells([7, 0, 13, 2], 40, 33)) == round(22 / 40 * 33)
    assert bar_cells([5], 0, 10) == [0]


def sample_report() -> UsageReport:
    today = dt.date.today()
    claude_today = UsageTotals(input_tokens=1_000, cache_read_tokens=2_000_000, output_tokens=20_000, cost=11.0)
    agy_today = UsageTotals(cache_read_tokens=500_000, cost=1.345)
    heavy = UsageTotals(input_tokens=1_000, cache_read_tokens=2_500_000, output_tokens=20_000, cost=12.345)
    light = UsageTotals(input_tokens=400_000, output_tokens=100_000, cost=3.5)
    days = [DailyUsage(today - dt.timedelta(days=n), UsageTotals()) for n in range(13, -1, -1)]
    days[-1] = DailyUsage(
        today,
        heavy,
        {
            "claude-opus-5-5": claude_today,
            "gemini-4-neon-high": agy_today,
        },
        {"claude": claude_today, "agy": agy_today},
    )
    days[-3] = DailyUsage(today - dt.timedelta(days=2), light, {"claude-sonnet-5-5": light}, {"claude": light})
    return UsageReport(window=heavy, days=days, tools={"claude": claude_today, "agy": agy_today})


def render_text(*renderables, width: int = 100) -> str:
    from rich.console import Console

    console = Console(width=width, record=True)
    for renderable in renderables:
        console.print(renderable)
    return console.export_text()


def test_usage_renders_tiles_daily_rows_and_model_breakdown() -> None:
    report = sample_report()
    today = report.days[-1].day
    text = render_text(usage_overview(report), usage_footnote(report))
    assert "Last 14 days" in text and "Busiest day" in text
    assert "Tokens per day · last 14 days" in text
    assert "Claude" in text and "agy" in text
    assert "$15.85" in text  # 14-day total
    assert "Estimated at API list prices" in text

    header = usage_text(report.window).plain
    assert header.startswith("Usage 24h")
    tooltip = usage_tooltip(report.window, report.tools)
    assert "Claude" in tooltip and "agy" in tooltip
    assert "Estimated at API list prices." in tooltip

    scale = max(day.totals.total_tokens for day in report.days)
    assert "› Today" in render_text(day_row(report.days[-1], scale, today, selected=True))
    yesterday = render_text(day_row(report.days[-2], scale, today))
    assert "Yesterday" in yesterday and "›" not in yesterday
    assert "500.0K" in render_text(day_row(report.days[-3], scale, today))

    breakdown = render_text(model_breakdown(report.days[-1], today), width=50)
    assert breakdown.index("opus-5-5") < breakdown.index("gemini-4-neon-high")  # heaviest model first
    assert "80%" in breakdown and "$11.00" in breakdown
    assert "No usage on this day." in render_text(model_breakdown(report.days[-2], today))


def test_picker_shows_usage_in_header_and_usage_tab() -> None:
    report = sample_report()

    async def scenario() -> None:
        app = cli.SessionPickerApp([], details_callback=lambda _rec: {}, usage_callback=lambda: report)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            text = str(app.query_one("#usage").render())
            assert "Usage 24h" in text
            assert "2.5M tokens" in text
            assert "$12.35" in text

            tabs = app.query_one("#tabs")
            assert tabs.active == "sessions-tab"
            await pilot.click("#tabs-list Tab#--content-tab-usage-tab")
            await pilot.pause()
            assert tabs.active == "usage-tab"
            assert app.focused is app.query_one("#usage-days")
            detail = lambda: render_text(app.query_one("#usage-detail").content)
            assert "opus-5-5" in detail()
            assert "gemini-4-neon-high" in detail()
            await pilot.press("j")
            assert "No usage on this day." in detail()
            await pilot.press("down")
            assert "100.0K" in detail()
            await pilot.press("1")
            assert tabs.active == "sessions-tab"
            await pilot.press("2")
            assert tabs.active == "usage-tab"
            await pilot.press("q")

    asyncio.run(scenario())


def test_usage_tracker_reuses_persistent_disk_cache_across_instances(
    tmp_path: Path, monkeypatch
) -> None:
    from tmux_agent_session import usage as usage_mod

    now = time.time()
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    transcript = claude_dir / "session.jsonl"
    transcript.write_text(
        assistant_line("msg_1", now - 60, model="claude-opus-5-5", input_tokens=1_000, output_tokens=500) + "\n",
        encoding="utf-8",
    )

    first = UsageTracker(claude_paths=[claude_dir]).report(now=now)
    assert first.window.total_tokens == 1_500

    # A brand new tracker instance should serve the unchanged file from disk cache.
    monkeypatch.setattr(
        usage_mod,
        "read_usage_entries",
        lambda _path: (_ for _ in ()).throw(AssertionError("should hit disk cache")),
    )
    second = UsageTracker(claude_paths=[claude_dir]).report(now=now)
    assert second.window.total_tokens == 1_500
    assert second.window.cost == pytest.approx(first.window.cost)


def test_picker_defers_usage_until_initial_records_finish() -> None:
    report = sample_report()
    order: list[str] = []

    def load_records() -> list[cli.SessionRecord]:
        order.append("records")
        return []

    def load_usage() -> UsageReport:
        order.append("usage")
        return report

    async def scenario() -> None:
        app = cli.SessionPickerApp(
            [],
            records_callback=load_records,
            details_callback=lambda _rec: {},
            usage_callback=load_usage,
        )
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert order == ["records", "usage"]
            assert "2.5M tokens" in str(app.query_one("#usage").render())
            await pilot.press("q")

    asyncio.run(scenario())
