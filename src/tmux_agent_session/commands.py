from __future__ import annotations

import subprocess


def run_command(cmd: list[str]) -> str:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return result.stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


class BackgroundCommand:
    """A command started immediately whose output is collected or discarded later.

    Mirrors ``run_command`` semantics: a missing executable or a non-zero exit
    yields an empty string.
    """

    def __init__(self, cmd: list[str]) -> None:
        self._output: str | None = None
        try:
            self._proc: subprocess.Popen[str] | None = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except FileNotFoundError:
            self._proc = None
            self._output = ""

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def result(self) -> str:
        """Wait for the command and return its stdout."""
        if self._output is None:
            assert self._proc is not None
            stdout, _ = self._proc.communicate()
            self._output = stdout if self._proc.returncode == 0 else ""
        return self._output

    def cancel(self) -> None:
        """Discard the command, killing it if still running. No-op once collected."""
        if self._output is not None:
            return
        assert self._proc is not None
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.communicate()
        self._output = ""


def start_command(cmd: list[str]) -> BackgroundCommand:
    return BackgroundCommand(cmd)
