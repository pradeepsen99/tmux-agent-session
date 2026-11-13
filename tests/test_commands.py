from __future__ import annotations

import sys
import time

from tmux_agent_session.commands import BackgroundCommand


def test_background_command_returns_stdout() -> None:
    command = BackgroundCommand([sys.executable, "-c", "print('hello')"])

    assert command.pid is not None
    assert command.result() == "hello\n"


def test_background_command_returns_empty_on_failure() -> None:
    command = BackgroundCommand([sys.executable, "-c", "print('x'); raise SystemExit(3)"])

    assert command.result() == ""


def test_background_command_handles_missing_executable() -> None:
    command = BackgroundCommand(["tas-definitely-not-a-real-command"])

    assert command.pid is None
    assert command.result() == ""
    command.cancel()


def test_background_command_cancel_kills_running_process() -> None:
    command = BackgroundCommand([sys.executable, "-c", "import time; time.sleep(30)"])

    started = time.monotonic()
    command.cancel()

    assert time.monotonic() - started < 5
    assert command.result() == ""


def test_background_command_cancel_after_result_is_noop() -> None:
    command = BackgroundCommand([sys.executable, "-c", "print('done')"])

    assert command.result() == "done\n"
    command.cancel()
