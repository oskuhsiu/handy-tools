"""Find and gracefully close running Codex clients."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


class ProcessManagerError(RuntimeError):
    """Raised when Codex processes cannot be safely listed or closed."""


@dataclass(frozen=True)
class CodexProcess:
    pid: int
    executable: str

    @property
    def name(self) -> str:
        return Path(self.executable).name

    @property
    def is_desktop_app(self) -> bool:
        return self.name == "Codex"

    @property
    def is_desktop_helper(self) -> bool:
        return self.name.lower().startswith("codex helper")

    @property
    def display_name(self) -> str:
        if self.is_desktop_app:
            return "Codex desktop app"
        if self.is_desktop_helper:
            return "Codex desktop helper"
        return "Codex CLI"


def _is_codex_executable(executable: str) -> bool:
    name = Path(executable).name.lower()
    return (
        name in {"codex", "codex.exe"}
        or name.startswith("codex helper")
        or name.startswith("codex-")
    )


def list_codex_processes() -> list[CodexProcess]:
    """Return Codex clients using executable names only, never command-line args."""
    if os.name != "posix":
        raise ProcessManagerError("running Codex process detection currently requires macOS or Linux")
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,comm="],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessManagerError("could not read the process list") from exc

    processes: list[CodexProcess] = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2:
            continue
        try:
            pid = int(fields[0])
        except ValueError:
            continue
        executable = fields[1].strip()
        if executable and _is_codex_executable(executable):
            processes.append(CodexProcess(pid, executable))
    return sorted(processes, key=lambda process: (process.display_name, process.pid))


def _request_desktop_quit() -> None:
    try:
        result = subprocess.run(
            ["osascript", "-e", 'tell application "Codex" to quit'],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessManagerError("could not ask the Codex desktop app to quit") from exc
    if result.returncode != 0:
        raise ProcessManagerError("could not ask the Codex desktop app to quit")


def close_codex_processes(
    processes: list[CodexProcess],
    *,
    timeout: float = 5.0,
) -> int:
    """Ask Codex Desktop to quit and send SIGTERM to CLI processes, then verify."""
    if not processes:
        return 0

    original_by_pid = {process.pid: process for process in processes}
    current = list_codex_processes()
    new_processes = [process for process in current if process.pid not in original_by_pid]
    changed_processes = [
        process
        for process in current
        if process.pid in original_by_pid
        and process.executable != original_by_pid[process.pid].executable
    ]
    if new_processes or changed_processes:
        appeared = new_processes + changed_processes
        details = ", ".join(
            f"{process.display_name} (PID {process.pid})" for process in appeared
        )
        raise ProcessManagerError(
            f"the process list changed after confirmation ({details}); "
            "rerun the switch to review the current clients"
        )
    processes = [
        original_by_pid[process.pid]
        for process in current
        if process.pid in original_by_pid
    ]
    if not processes:
        return 0

    desktop_apps = [process for process in processes if process.is_desktop_app]
    if sys.platform == "darwin" and desktop_apps:
        _request_desktop_quit()

    for process in processes:
        if process.is_desktop_app and sys.platform == "darwin":
            continue
        # Let Codex Desktop close its own helper processes when possible.
        if sys.platform == "darwin" and desktop_apps and process.is_desktop_helper:
            continue
        try:
            os.kill(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            raise ProcessManagerError(
                f"could not request Codex process {process.pid} to quit"
            ) from exc

    deadline = time.monotonic() + timeout
    while True:
        remaining = list_codex_processes()
        if not remaining:
            return len(processes)
        if time.monotonic() >= deadline:
            details = ", ".join(
                f"{process.display_name} (PID {process.pid})" for process in remaining
            )
            raise ProcessManagerError(
                f"Codex processes are still running: {details}; close them manually. "
                "The account was not switched."
            )
        time.sleep(0.15)
