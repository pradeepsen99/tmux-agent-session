from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

from tmux_agent_session.models import SessionRecord
from tmux_agent_session import session_details as details


def record(path: Path | None, tool: str = "codex") -> SessionRecord:
    return SessionRecord(tool=tool, session_id="session-1", path=path, last_write=None)


def test_codex_details_read_title_branch_original_prompt_and_latest_reply(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions" / "2026"
    sessions.mkdir(parents=True)
    path = sessions / "rollout.jsonl"
    entries = [
        {"type": "session_meta", "payload": {"git": {"branch": "original-branch"}}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Original prompt\nwith details"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "Earlier answer"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Follow-up prompt"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "Latest answer"},
        ]}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Unanswered prompt"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": "x" * 140000}},
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n{partial")
    (tmp_path / "session_index.jsonl").write_text(
        json.dumps({"id": "session-1", "thread_name": "Old title"}) + "\n" +
        json.dumps({"id": "session-1", "thread_name": "Renamed title"})
    )
    result = details.load_session_details(record(path))
    assert result == {
        "title": "Renamed title", "recorded_branch": "original-branch",
        "original_prompt": "Original prompt\nwith details", "last_agent_message": "Latest answer",
    }


def test_codex_skips_injected_context_and_tool_output(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    def message(role: str, text: str) -> dict:
        return {"type": "response_item", "payload": {"type": "message", "role": role,
                "content": [{"type": "input_text", "text": text}]}}
    path.write_text("\n".join(json.dumps(entry) for entry in [
        message("user", "# AGENTS.md instructions for /tmp"), message("user", "<environment_context>x"),
        message("user", "Real prompt"),
        message("developer", "Internal instructions"),
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "Tool output"}},
    ]))
    result = details.load_session_details(record(path))
    assert result == {"original_prompt": "Real prompt"}


def test_opencode_details_read_ordered_text_parts_for_selected_session(tmp_path: Path) -> None:
    path = tmp_path / "opencode.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE session (id TEXT, title TEXT, project_id TEXT);
        CREATE TABLE project (id TEXT, name TEXT, worktree TEXT);
        CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT);
        CREATE TABLE part (id TEXT, message_id TEXT, time_created INT, data TEXT);
        INSERT INTO session VALUES ('session-1', 'Fix bug', 'project-1');
        INSERT INTO project VALUES ('project-1', 'My project', '/tmp/repo');
    """)
    for msg_id, session, timestamp, role in [
        ("user", "session-1", 1, "user"), ("answer", "session-1", 2, "assistant"),
        ("tool", "session-1", 3, "assistant"), ("other", "other-session", 4, "user"),
        ("followup", "session-1", 5, "user"),
    ]:
        conn.execute("INSERT INTO message VALUES (?, ?, ?, ?)", (msg_id, session, timestamp, json.dumps({"role": role})))
    for part_id, msg_id, timestamp, payload in [
        ("p1", "user", 1, {"type": "text", "text": "Please fix it"}),
        ("p2", "answer", 3, {"type": "text", "text": "Second paragraph"}),
        ("p3", "answer", 2, {"type": "text", "text": "First paragraph"}),
        ("p4", "tool", 4, {"type": "tool", "text": "Should not appear"}),
        ("p5", "other", 5, {"type": "text", "text": "Wrong session"}),
        ("p6", "user", 6, {"type": "text", "text": "Injected", "synthetic": True}),
        ("p7", "followup", 7, {"type": "text", "text": "Follow-up"}),
    ]:
        conn.execute("INSERT INTO part VALUES (?, ?, ?, ?)", (part_id, msg_id, timestamp, json.dumps(payload)))
    conn.commit()
    conn.close()
    assert details.load_session_details(record(path, "opencode")) == {
        "title": "Fix bug", "project": "My project", "original_prompt": "Please fix it",
        "last_agent_message": "First paragraph\nSecond paragraph",
    }


def test_claude_details_skip_commands_meta_and_tool_traffic(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    def user(content, **flags) -> dict:
        return {"type": "user", "message": {"role": "user", "content": content}, **flags}
    def assistant(*blocks: dict, **flags) -> dict:
        return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}, **flags}
    path.write_text("\n".join(json.dumps(entry) for entry in [
        {"type": "file-history-snapshot"},
        user("<local-command-caveat>Caveat</local-command-caveat>", isMeta=True),
        user("<command-name>/clear</command-name>"),
        user([{"type": "text", "text": "Original prompt"}, {"type": "image"}]),
        assistant({"type": "text", "text": "Earlier reply"}),
        user("Follow-up"),
        assistant({"type": "thinking", "thinking": "hmm"}),
        assistant({"type": "text", "text": "Final reply"}),
        assistant({"type": "tool_use", "name": "Read"}),
        user([{"type": "tool_result", "content": "file contents"}]),
        assistant({"type": "text", "text": "Subagent reply"}, isSidechain=True),
        {"type": "ai-title", "aiTitle": "Title"},
    ]))
    result = details.load_session_details(record(path, "claude"))
    assert result == {"original_prompt": "Original prompt", "last_agent_message": "Final reply"}


def test_agy_details_read_user_request_and_latest_planner_reply(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    entries = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": (
                "<USER_REQUEST>\nHow can this project be extended?\n</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>"
            ),
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "thinking": "internal reasoning only",
            "tool_calls": [{"name": "read_file"}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "content": "Tool output that should not appear",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "First full answer.",
        },
        {
            "step_index": 4,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>\nMake the change.\n</USER_REQUEST>",
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "Implemented agy support.",
        },
        {
            "step_index": 6,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "thinking": "trailing tool call with no prose",
        },
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")

    result = details.load_session_details(record(path, "agy"))
    assert result == {
        "original_prompt": "How can this project be extended?",
        "last_agent_message": "Implemented agy support.",
    }


def test_missing_or_unsupported_storage_is_harmless(tmp_path: Path) -> None:
    assert details.load_session_details(record(tmp_path / "missing.jsonl")) == {}
    assert details.load_session_details(record(tmp_path / "missing.db", "opencode")) == {}
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    assert details.load_session_details(record(path, "opencode")) == {}
    assert details.load_session_details(record(None)) == {}
    assert details.load_session_details(record(tmp_path / "missing.jsonl", "claude")) == {}
    assert details.load_session_details(record(path, "cursor-agent")) == {}


def test_git_project_and_detached_head(monkeypatch) -> None:
    rec = record(None)
    rec.cwd = "/repo/subdirectory"
    answers = {("rev-parse", "--show-toplevel"): "/repo", ("rev-parse", "--short", "HEAD"): "abc123"}
    monkeypatch.setattr(details, "_git", lambda cwd, *args: answers.get(args, ""))
    assert details.load_session_details(rec) == {"project": "repo", "git_branch": "Detached HEAD (abc123)"}


def test_git_timeout_is_harmless(monkeypatch) -> None:
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1)
    monkeypatch.setattr(details.subprocess, "run", timeout)
    rec = record(None)
    rec.cwd = "/repo/subdirectory"
    assert details.load_session_details(rec) == {"project": "subdirectory"}


def test_long_messages_are_explicitly_truncated() -> None:
    result = details._excerpt("x" * (details.MAX_TEXT_CHARS + 1))
    assert result.endswith("… [truncated]")


def test_git_details_read_dot_git_directly_without_subprocess(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        details.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("git subprocess should not run")),
    )

    repo = tmp_path / "my-repo"
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/fast\n", encoding="utf-8")

    rec = record(None)
    rec.cwd = str(sub)
    assert details.load_session_details(rec) == {"project": "my-repo", "git_branch": "feat/fast"}

    # Detached HEAD
    (repo / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    assert details.load_session_details(rec) == {
        "project": "my-repo",
        "git_branch": "Detached HEAD (0123456)",
    }

    # Git worktree .git file pointer
    wt_gitdir = tmp_path / "actual-gitdir"
    wt_gitdir.mkdir()
    (wt_gitdir / "HEAD").write_text("ref: refs/heads/worktree-branch\n", encoding="utf-8")
    wt = tmp_path / "wt-repo"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
    rec.cwd = str(wt)
    assert details.load_session_details(rec) == {
        "project": "wt-repo",
        "git_branch": "worktree-branch",
    }
