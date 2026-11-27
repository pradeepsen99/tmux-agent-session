from __future__ import annotations

import argparse
import datetime as dt

import pytest

from tmux_agent_session import cli


def test_build_arg_parser_defaults() -> None:
    parser = cli.build_arg_parser()
    args = parser.parse_args([])

    assert args.tool == "all"
    assert args.active_minutes == 10
    assert args.recent_hours == 12
    assert args.json is False
    assert args.pick is False
    assert args.view == "recent"
    assert args.include_stale is False


def test_build_records_filters_stale_and_honors_tool_selection(monkeypatch) -> None:
    load_calls: list[str] = []
    pane = cli.TmuxPane(
        session_name="work",
        window_index="1",
        window_name="editor",
        pane_index="0",
        pane_id="%1",
        pane_tty="ttys001",
    )
    active = cli.SessionRecord(
        tool="codex",
        session_id="active",
        path=None,
        last_write=None,
        status="active",
        tmux_pane=pane,
    )
    stale = cli.SessionRecord(
        tool="opencode",
        session_id="stale",
        path=None,
        last_write=None,
        status="stale",
    )

    monkeypatch.setattr(cli, "detect_processes", lambda: [])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [])

    def fake_load_sessions(tool: str, _paths, _candidates=None):
        load_calls.append(tool)
        return [active] if tool == "codex" else [stale]

    monkeypatch.setattr(cli, "load_sessions", fake_load_sessions)
    monkeypatch.setattr(cli, "score_session", lambda rec, *_args: None)
    monkeypatch.setattr(
        cli, "add_process_only_records", lambda records, _processes: records
    )
    monkeypatch.setattr(cli, "attach_tmux_panes", lambda _records, _panes: None)
    monkeypatch.setattr(cli, "sort_records", lambda records: records)

    args = argparse.Namespace(
        tool="all",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        claude_dir=cli.DEFAULT_CLAUDE_DIR,
        agy_dir=cli.DEFAULT_AGY_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    records = cli.build_records(args)

    assert set(load_calls) == {"codex", "opencode", "cursor-agent", "claude", "agy"}
    assert [rec.session_id for rec in records] == ["active"]


def test_build_records_filters_process_only_records_by_tool(monkeypatch) -> None:
    codex_proc = cli.ProcessInfo(
        pid=1,
        ppid=0,
        tty="ttys001",
        etime_seconds=30,
        cwd="/tmp/codex",
        command="codex",
        tool="codex",
    )
    opencode_proc = cli.ProcessInfo(
        pid=2,
        ppid=0,
        tty="ttys002",
        etime_seconds=30,
        cwd="/tmp/opencode",
        command="opencode",
        tool="opencode",
    )
    pane = cli.TmuxPane(
        session_name="work",
        window_index="1",
        window_name="editor",
        pane_index="0",
        pane_id="%1",
        pane_tty="ttys001",
    )

    monkeypatch.setattr(cli, "detect_processes", lambda: [codex_proc, opencode_proc])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [pane])
    monkeypatch.setattr(cli, "load_sessions", lambda _tool, _paths, _candidates=None: [])

    args = argparse.Namespace(
        tool="codex",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    records = cli.build_records(args)

    assert [rec.tool for rec in records] == ["codex"]
    assert [rec.session_id for rec in records] == ["pid-1"]


def test_build_records_uses_tmux_pane_cwd_before_lsof(monkeypatch, tmp_path) -> None:
    proc = cli.ProcessInfo(
        pid=1,
        ppid=0,
        tty="ttys001",
        etime_seconds=30,
        cwd=None,
        command="codex",
        tool="codex",
    )
    pane = cli.TmuxPane(
        session_name="work",
        window_index="1",
        window_name="editor",
        pane_index="0",
        pane_id="%1",
        pane_tty="ttys001",
        pane_current_path=str(tmp_path.resolve()),
    )
    candidates_seen: list[cli.SessionCandidates] = []

    monkeypatch.setattr(cli, "detect_processes", lambda: [proc])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [pane])
    monkeypatch.setattr(
        cli,
        "resolve_process_cwds",
        lambda _processes: (_ for _ in ()).throw(
            AssertionError("pane cwd should avoid lsof fallback")
        ),
    )

    def fake_load_sessions(_tool, _paths, candidates=None):
        candidates_seen.append(candidates)
        return []

    monkeypatch.setattr(cli, "load_sessions", fake_load_sessions)
    monkeypatch.setattr(cli, "capture_tmux_pane_preview", lambda _rec, _limit: [])

    args = argparse.Namespace(
        tool="codex",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    records = cli.build_records(args)

    assert candidates_seen[0].cwds == frozenset({str(tmp_path.resolve())})
    assert records[0].cwd == str(tmp_path.resolve())


def test_build_records_resolves_cwd_when_pane_has_no_path(monkeypatch, tmp_path) -> None:
    proc = cli.ProcessInfo(
        pid=1,
        ppid=0,
        tty="ttys001",
        etime_seconds=30,
        cwd=None,
        command="codex",
        tool="codex",
    )
    pane = cli.TmuxPane(
        session_name="work",
        window_index="1",
        window_name="editor",
        pane_index="0",
        pane_id="%1",
        pane_tty="ttys001",
    )
    resolved_pids: list[int] = []
    candidates_seen: list[cli.SessionCandidates] = []

    monkeypatch.setattr(cli, "detect_processes", lambda: [proc])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [pane])

    def fake_resolve(processes):
        resolved_pids.extend(process.pid for process in processes)
        for process in processes:
            process.cwd = str(tmp_path.resolve())

    def fake_load_sessions(_tool, _paths, candidates=None):
        candidates_seen.append(candidates)
        return []

    monkeypatch.setattr(cli, "resolve_process_cwds", fake_resolve)
    monkeypatch.setattr(cli, "load_sessions", fake_load_sessions)
    monkeypatch.setattr(cli, "capture_tmux_pane_preview", lambda _rec, _limit: [])

    args = argparse.Namespace(
        tool="codex",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    records = cli.build_records(args)

    assert resolved_pids == [1]
    assert candidates_seen[0].cwds == frozenset({str(tmp_path.resolve())})
    assert records[0].cwd == str(tmp_path.resolve())


@pytest.mark.parametrize("tool", ["codex", "opencode", "agy"])
def test_build_records_keeps_one_session_per_tmux_pane(monkeypatch, tool) -> None:
    now = dt.datetime.now().timestamp()
    cwd = cli.normalize_cwd("/tmp/repo")
    proc = cli.ProcessInfo(
        pid=1,
        ppid=0,
        tty="ttys001",
        etime_seconds=30,
        cwd="/tmp/repo",
        command=tool,
        tool=tool,
    )
    pane = cli.TmuxPane(
        session_name="work",
        window_index="1",
        window_name="editor",
        pane_index="0",
        pane_id="%1",
        pane_tty="ttys001",
    )
    older = cli.SessionRecord(
        tool=tool,
        session_id="older",
        path=None,
        last_write=now - 1_800,
        cwd=cwd,
    )
    newer = cli.SessionRecord(
        tool=tool,
        session_id="newer",
        path=None,
        last_write=now - 60,
        cwd=cwd,
    )

    monkeypatch.setattr(cli, "detect_processes", lambda: [proc])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [pane])
    monkeypatch.setattr(
        cli, "load_sessions", lambda _tool, _paths, _candidates=None: [older, newer]
    )
    monkeypatch.setattr(cli, "capture_tmux_pane_preview", lambda _rec, _limit: [])

    args = argparse.Namespace(
        tool=tool,
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    records = cli.build_records(args)

    assert [rec.session_id for rec in records] == ["newer"]
    assert records[0].tmux_pane == pane


def test_build_records_marks_sessions_waiting_for_feedback(monkeypatch) -> None:
    proc = cli.ProcessInfo(
        pid=1,
        ppid=0,
        tty="ttys001",
        etime_seconds=30,
        cwd="/tmp/codex",
        command="codex --session session-1",
        tool="codex",
        session_ids=["session-1"],
    )
    pane = cli.TmuxPane(
        session_name="work",
        window_index="1",
        window_name="editor",
        pane_index="0",
        pane_id="%1",
        pane_tty="ttys001",
    )
    rec = cli.SessionRecord(
        tool="codex",
        session_id="session-1",
        path=None,
        last_write=None,
    )

    monkeypatch.setattr(cli, "detect_processes", lambda: [proc])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [pane])
    monkeypatch.setattr(cli, "load_sessions", lambda _tool, _paths, _candidates=None: [rec])
    monkeypatch.setattr(
        cli,
        "capture_tmux_pane_preview",
        lambda _rec, _limit: ["Allow command?", "› 1. Yes", "  2. No"],
    )

    args = argparse.Namespace(
        tool="codex",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    records = cli.build_records(args)

    assert records[0].status == "waiting"
    assert records[0].requires_user_feedback is True


def test_build_records_excludes_sessions_without_tmux_panes(monkeypatch) -> None:
    proc = cli.ProcessInfo(
        pid=1,
        ppid=0,
        tty="ttys999",
        etime_seconds=30,
        cwd="/tmp/codex",
        command="codex",
        tool="codex",
    )

    monkeypatch.setattr(cli, "detect_processes", lambda: [proc])
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [])
    monkeypatch.setattr(cli, "load_sessions", lambda _tool, _paths, _candidates=None: [])

    args = argparse.Namespace(
        tool="codex",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=True,
    )

    assert cli.build_records(args) == []


def test_build_records_skips_enrichment_for_unattached_processes(
    monkeypatch, fake_claude_agents
) -> None:
    from tmux_agent_session import processes

    ps_output = "\n".join(
        [
            " 300 1 ttys099 00:06 claude",
            " 500 1 ttys098 00:10 /usr/local/bin/agy",
        ]
    )
    commands: list[list[str]] = []

    def fake_run_command(cmd: list[str]) -> str:
        commands.append(cmd)
        if cmd[0] == "ps":
            return ps_output
        raise AssertionError(f"unexpected subprocess for unattached process: {cmd}")

    monkeypatch.setattr(processes, "run_command", fake_run_command)
    monkeypatch.setattr(cli, "detect_tmux_panes", lambda: [])
    monkeypatch.setattr(cli, "load_sessions", lambda _tool, _paths, _candidates=None: [])

    args = argparse.Namespace(
        tool="all",
        codex_dir=cli.DEFAULT_CODEX_DIR,
        opencode_dir=[],
        cursor_dir=cli.DEFAULT_CURSOR_DIR,
        claude_dir=cli.DEFAULT_CLAUDE_DIR,
        agy_dir=cli.DEFAULT_AGY_DIR,
        active_minutes=10,
        recent_hours=12,
        include_stale=False,
    )

    assert cli.build_records(args) == []
    assert fake_claude_agents.commands == []
    assert [cmd[0] for cmd in commands] == ["ps"]


def test_main_prints_table_and_reasons(monkeypatch, capsys) -> None:
    rec = cli.SessionRecord(
        tool="codex",
        session_id="session-1",
        path=None,
        last_write=None,
        status="active",
        score=90,
        reasons=["matched by cwd"],
    )

    monkeypatch.setattr(cli, "build_records", lambda _args: [rec])
    monkeypatch.setattr(cli.sys, "argv", ["tas", "--show-reasons"])

    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "TOOL" in out
    assert "[codex] session-1 -> active (90)" in out
    assert "matched by cwd" in out


def test_main_prints_json(monkeypatch, capsys) -> None:
    rec = cli.SessionRecord(
        tool="codex",
        session_id="session-1",
        path=None,
        last_write=None,
    )

    monkeypatch.setattr(cli, "build_records", lambda _args: [rec])
    monkeypatch.setattr(cli.sys, "argv", ["tas", "--json"])

    assert cli.main() == 0
    assert '"session_id": "session-1"' in capsys.readouterr().out


def test_main_dispatches_to_picker(monkeypatch) -> None:
    monkeypatch.setattr(cli, "build_records", lambda _args: [])
    monkeypatch.setattr(cli, "run_picker", lambda records, **kwargs: 7 if records == [] and callable(kwargs["records_callback"]) else 1)
    monkeypatch.setattr(cli.sys, "argv", ["tas", "--pick"])

    assert cli.main() == 7


def test_main_picker_wires_claude_and_agy_usage_paths(monkeypatch, tmp_path) -> None:
    seen: list[tuple[list, list]] = []

    class FakeTracker:
        def __init__(self, claude_paths=None, agy_paths=None):
            seen.append((list(claude_paths or []), list(agy_paths or [])))

        def report(self):
            return None

    claude_dir = tmp_path / "claude"
    agy_dir = tmp_path / "agy"
    monkeypatch.setattr(cli, "UsageTracker", FakeTracker)
    monkeypatch.setattr(cli, "run_picker", lambda records, **kwargs: 0)

    for argv, expected in (
        (["tas", "--pick", "--claude-dir", str(claude_dir), "--agy-dir", str(agy_dir)], ([claude_dir], [agy_dir])),
        (["tas", "--pick", "--tool", "agy", "--claude-dir", str(claude_dir), "--agy-dir", str(agy_dir)], ([], [agy_dir])),
        (["tas", "--pick", "--tool", "claude", "--claude-dir", str(claude_dir), "--agy-dir", str(agy_dir)], ([claude_dir], [])),
    ):
        monkeypatch.setattr(cli.sys, "argv", argv)
        assert cli.main() == 0
        assert seen[-1] == expected



def test_main_passes_view_to_picker_and_table(monkeypatch, capsys) -> None:
    views: list[str] = []
    monkeypatch.setattr(cli, "build_records", lambda _args: [])
    monkeypatch.setattr(cli, "run_picker", lambda records, **kwargs: views.append(kwargs["view"]) or 0)
    monkeypatch.setattr(cli.sys, "argv", ["tas", "--pick", "--view", "directory"])
    assert cli.main() == 0
    monkeypatch.setattr(cli.sys, "argv", ["tas", "--pick"])
    assert cli.main() == 0
    assert views == ["directory", "recent"]

    monkeypatch.setattr(cli.sys, "argv", ["tas"])
    assert cli.main() == 0
    assert "View: Last used" in capsys.readouterr().out

    monkeypatch.setattr(cli.sys, "argv", ["tas", "--view", "directory"])
    assert cli.main() == 0
    assert "View: By directory" in capsys.readouterr().out

    monkeypatch.setattr(cli.sys, "argv", ["tas", "--view", "bogus"])
    with pytest.raises(SystemExit):
        cli.main()

def test_main_rejects_pick_with_json(monkeypatch) -> None:
    monkeypatch.setattr(cli.sys, "argv", ["tas", "--pick", "--json"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
