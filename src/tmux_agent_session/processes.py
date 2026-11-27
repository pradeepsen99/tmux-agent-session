from __future__ import annotations

import json
import re
import shlex
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .commands import BackgroundCommand, run_command, start_command
from .models import ProcessInfo


CLAUDE_AGENTS_COMMAND = ["claude", "agents", "--json"]
AGY_NON_INTERACTIVE_SUBCOMMANDS = frozenset(
    {
        "acp",
        "agent",
        "agents",
        "changelog",
        "help",
        "install",
        "mcp",
        "mic-serve",
        "models",
        "plugin",
        "plugins",
        "remote-control",
        "update",
    }
)
AGY_PRESENCE_LOCK_PATTERN = re.compile(r"/presence/([^/]+)\.lock$")
AGY_CONVERSATION_DB_PATTERN = re.compile(r"/conversations/([^/]+)\.db(?:-shm|-wal)?$")


SESSION_ID_PATTERNS = [
    re.compile(
        r"(?:(?:--session|--resume|--conversation|session_id|session)|(?<!\S)-r)"
        r"\s*[= ]\s*([A-Za-z0-9._:-]{6,})"
    ),
    re.compile(r"\b([a-f0-9]{16,64})\b"),
]


def parse_etime_to_seconds(raw: str) -> int | None:
    raw = raw.strip()
    if not raw:
        return None
    parts = raw.split("-")
    days = 0
    time_part = raw
    if len(parts) == 2:
        days = int(parts[0])
        time_part = parts[1]
    tparts = [int(x) for x in time_part.split(":")]
    if len(tparts) == 3:
        h, m, s = tparts
    elif len(tparts) == 2:
        h = 0
        m, s = tparts
    else:
        return None
    return days * 86400 + h * 3600 + m * 60 + s


def get_cwd(pid: int) -> str | None:
    cwd = _get_proc_cwd(pid)
    if cwd is not None:
        return cwd

    return get_cwds([pid]).get(pid)


def _get_proc_cwd(pid: int) -> str | None:
    proc_cwd = Path(f"/proc/{pid}/cwd")
    if proc_cwd.exists():
        try:
            return str(proc_cwd.resolve())
        except OSError:
            return None
    return None


def _parse_lsof_cwds(output: str) -> dict[int, str]:
    cwds: dict[int, str] = {}
    current_pid: int | None = None
    for line in output.splitlines():
        if line.startswith("p"):
            try:
                current_pid = int(line[1:])
            except ValueError:
                current_pid = None
        elif line.startswith("n") and current_pid is not None:
            cwds[current_pid] = line[1:]
    return cwds


def get_cwds(pids: list[int]) -> dict[int, str]:
    cwds: dict[int, str] = {}
    unresolved: list[int] = []
    for pid in dict.fromkeys(pids):
        cwd = _get_proc_cwd(pid)
        if cwd is None:
            unresolved.append(pid)
        else:
            cwds[pid] = cwd

    if not unresolved:
        return cwds

    output = run_command(
        [
            "lsof",
            "-n",
            "-P",
            "-a",
            "-p",
            ",".join(str(pid) for pid in unresolved),
            "-d",
            "cwd",
            "-Fn",
        ]
    )
    cwds.update(_parse_lsof_cwds(output))
    return cwds


def resolve_process_cwds(processes: list[ProcessInfo]) -> None:
    missing = [proc for proc in processes if proc.cwd is None]
    if not missing:
        return

    cwd_by_pid = get_cwds([proc.pid for proc in missing])
    for proc in missing:
        proc.cwd = cwd_by_pid.get(proc.pid)


def normalize_tty(value: str | None) -> str | None:
    if not value:
        return None
    return value.removeprefix("/dev/")


def extract_session_ids(command: str) -> list[str]:
    found: list[str] = []
    for pat in SESSION_ID_PATTERNS:
        for match in pat.findall(command):
            candidate = match.strip()
            if candidate not in found:
                found.append(candidate)
    return found


def detect_ps_processes(resolve_cwd: bool = False) -> list[ProcessInfo]:
    """Detect candidate agent processes from ``ps`` without running external enrichers."""
    return _parse_ps_processes(
        run_command(["ps", "-axo", "pid=,ppid=,tty=,etime=,command="]),
        resolve_cwd=resolve_cwd,
        ignored_pid=None,
    )


def enrich_processes(processes: list[ProcessInfo]) -> None:
    """Enrich Claude and agy processes with live session ids, concurrently when both exist."""
    has_claude = any(proc.tool == "claude" for proc in processes)
    has_agy = any(proc.tool == "agy" for proc in processes)
    if not has_claude and not has_agy:
        return

    if has_claude and has_agy:
        claude_agents = start_command(CLAUDE_AGENTS_COMMAND)
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                claude_future = executor.submit(
                    enrich_claude_sessions, processes, claude_agents
                )
                agy_future = executor.submit(enrich_agy_sessions, processes)
                claude_future.result()
                agy_future.result()
        finally:
            claude_agents.cancel()
        return

    if has_claude:
        claude_agents = start_command(CLAUDE_AGENTS_COMMAND)
        try:
            enrich_claude_sessions(processes, claude_agents)
        finally:
            claude_agents.cancel()
    else:
        enrich_agy_sessions(processes)


def detect_processes(resolve_cwd: bool = False) -> list[ProcessInfo]:
    # `claude agents --json` is the slowest lookup, so run it alongside `ps`
    # rather than after it, and kill it if no Claude process turns up.
    claude_agents = start_command(CLAUDE_AGENTS_COMMAND)
    try:
        processes = _parse_ps_processes(
            run_command(["ps", "-axo", "pid=,ppid=,tty=,etime=,command="]),
            resolve_cwd=resolve_cwd,
            ignored_pid=claude_agents.pid,
        )
        enrich_claude_sessions(processes, claude_agents)
        enrich_agy_sessions(processes)
    finally:
        claude_agents.cancel()
    return processes


def _is_agy_interactive(argv: list[str]) -> bool:
    for arg in argv[1:]:
        if arg in {"-p", "--print", "--prompt"}:
            return False
        if not arg.startswith("-"):
            return arg.lower() not in AGY_NON_INTERACTIVE_SUBCOMMANDS
    return True


def _parse_ps_processes(
    ps_output: str, resolve_cwd: bool, ignored_pid: int | None
) -> list[ProcessInfo]:
    """Parse agent processes from ``ps`` output.

    ``ignored_pid`` (and its direct children) are skipped so the concurrently
    running ``claude agents --json`` lookup is not reported as a Claude session.
    """
    processes: list[ProcessInfo] = []
    for line in ps_output.splitlines():
        line = line.rstrip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) != 5:
            continue
        pid, ppid, tty, etime, command = parts
        if ignored_pid is not None and str(ignored_pid) in (pid, ppid):
            continue
        lowered_command = command.lower()
        if (
            "codex" not in lowered_command
            and "opencode" not in lowered_command
            and "cursor-agent" not in lowered_command
            and "claude" not in lowered_command
            and "agy" not in lowered_command
        ):
            continue
        try:
            argv = shlex.split(command)
        except ValueError:
            argv = command.split()
        executable = Path(argv[0]).name.lower() if argv else ""
        tool = None
        if executable in {"codex", "codex.exe"}:
            tool = "codex"
        elif executable in {"opencode", "opencode.exe"}:
            tool = "opencode"
        elif executable in {"cursor-agent", "cursor-agent.exe"} or (
            "cursor-agent" in lowered_command and "worker-server" not in lowered_command
        ):
            # The cursor-agent launcher execs a bare `agent` binary whose command
            # line still references the cursor-agent install path. Skip the
            # detached worker-server child so only interactive sessions surface.
            tool = "cursor-agent"
        elif executable in {"claude", "claude.exe"}:
            tool = "claude"
        elif executable in {"agy", "agy.exe"} and _is_agy_interactive(argv):
            tool = "agy"
        if not tool:
            continue
        processes.append(
            ProcessInfo(
                pid=int(pid),
                ppid=int(ppid),
                tty=None if tty in {"?", "??"} else tty,
                etime_seconds=parse_etime_to_seconds(etime),
                cwd=get_cwd(int(pid)) if resolve_cwd else None,
                command=command,
                tool=tool,
                session_ids=extract_session_ids(command),
            )
        )
    return processes


def claude_live_sessions(output: str) -> dict[int, dict]:
    """Map pid -> live session entry from ``claude agents --json`` output.

    Claude does not place a session id on its command line, so this is the only
    reliable bridge from a running ``claude`` process to its session id. Returns
    an empty mapping when the command was unavailable or its output is not the
    expected JSON array.
    """
    if not output or not output.strip():
        return {}
    try:
        entries = json.loads(output)
    except json.JSONDecodeError:
        return {}
    if not isinstance(entries, list):
        return {}

    sessions: dict[int, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        if isinstance(pid, int):
            sessions[pid] = entry
    return sessions


def enrich_claude_sessions(
    processes: list[ProcessInfo], claude_agents: BackgroundCommand
) -> None:
    """Fill in session ids (and cwd) for detected ``claude`` processes.

    Only waits on the ``claude agents --json`` lookup when at least one claude
    process is present; otherwise the caller discards it unread.
    """
    claude_procs = [proc for proc in processes if proc.tool == "claude"]
    if not claude_procs:
        return

    sessions = claude_live_sessions(claude_agents.result())
    if not sessions:
        return

    for proc in claude_procs:
        entry = sessions.get(proc.pid)
        if entry is None:
            continue
        session_id = entry.get("sessionId")
        if isinstance(session_id, str) and session_id not in proc.session_ids:
            proc.session_ids.append(session_id)
        if proc.cwd is None:
            cwd = entry.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                proc.cwd = cwd


def _agy_session_id_from_paths(paths: list[str]) -> str | None:
    """Extract the active conversation id from open file paths of an ``agy`` process.

    Running ``agy`` processes hold an open lock at ``.../presence/<id>.lock`` for
    their active conversation. Fall back to ``.../conversations/<id>.db`` only if
    no presence lock is present.
    """
    db_fallback: str | None = None
    for path in paths:
        normalized = path.replace("\\", "/")
        match = AGY_PRESENCE_LOCK_PATTERN.search(normalized)
        if match:
            return match.group(1)
        if db_fallback is None:
            db_match = AGY_CONVERSATION_DB_PATTERN.search(normalized)
            if db_match:
                db_fallback = db_match.group(1)
    return db_fallback


def _get_proc_agy_session_id(pid: int) -> str | None:
    fd_dir = Path(f"/proc/{pid}/fd")
    if not fd_dir.is_dir():
        return None
    paths: list[str] = []
    try:
        for entry in fd_dir.iterdir():
            try:
                paths.append(str(entry.resolve()))
            except OSError:
                continue
    except OSError:
        return None
    return _agy_session_id_from_paths(paths)


def _parse_lsof_agy_sessions(output: str) -> dict[int, str]:
    paths_by_pid: dict[int, list[str]] = {}
    current_pid: int | None = None
    for line in output.splitlines():
        if line.startswith("p"):
            try:
                current_pid = int(line[1:])
            except ValueError:
                current_pid = None
        elif line.startswith("n") and current_pid is not None:
            paths_by_pid.setdefault(current_pid, []).append(line[1:])

    sessions: dict[int, str] = {}
    for pid, paths in paths_by_pid.items():
        session_id = _agy_session_id_from_paths(paths)
        if session_id:
            sessions[pid] = session_id
    return sessions


def get_agy_session_ids(pids: list[int]) -> dict[int, str]:
    sessions: dict[int, str] = {}
    unresolved: list[int] = []
    for pid in dict.fromkeys(pids):
        session_id = _get_proc_agy_session_id(pid)
        if session_id is None:
            unresolved.append(pid)
        else:
            sessions[pid] = session_id

    if not unresolved:
        return sessions

    output = run_command(
        [
            "lsof",
            "-n",
            "-P",
            "-a",
            "-p",
            ",".join(str(pid) for pid in unresolved),
            "-Fn",
        ]
    )
    sessions.update(_parse_lsof_agy_sessions(output))
    return sessions


def enrich_agy_sessions(processes: list[ProcessInfo]) -> None:
    """Fill in active conversation ids for detected ``agy`` processes."""
    agy_procs = [proc for proc in processes if proc.tool == "agy"]
    if not agy_procs:
        return

    sessions = get_agy_session_ids([proc.pid for proc in agy_procs])
    if not sessions:
        return

    for proc in agy_procs:
        session_id = sessions.get(proc.pid)
        if not session_id:
            continue
        if session_id in proc.session_ids:
            proc.session_ids.remove(session_id)
        # Prefer the live presence lock id over any initial --resume argv flag.
        proc.session_ids.insert(0, session_id)
