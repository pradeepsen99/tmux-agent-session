from __future__ import annotations

import pytest

from tmux_agent_session import processes


@pytest.fixture(autouse=True)
def isolated_metadata_cache(tmp_path, monkeypatch):
    """Keep loader tests from reading or writing the real metadata cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))


class FakeBackgroundCommand:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.output = ""
        self.pid: int | None = None
        self.collected = False
        self.cancelled = False

    def start(self, cmd: list[str]) -> FakeBackgroundCommand:
        self.commands.append(cmd)
        return self

    def result(self) -> str:
        self.collected = True
        return self.output

    def cancel(self) -> None:
        self.cancelled = True


@pytest.fixture(autouse=True)
def fake_claude_agents(monkeypatch) -> FakeBackgroundCommand:
    """Keep process detection from launching the real ``claude agents --json``."""
    fake = FakeBackgroundCommand()
    monkeypatch.setattr(processes, "start_command", fake.start)
    return fake
