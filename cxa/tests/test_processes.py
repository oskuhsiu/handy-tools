from __future__ import annotations

from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cxa.processes import (
    CodexProcess,
    ProcessManagerError,
    close_codex_processes,
    list_codex_processes,
)


class CodexProcessTest(unittest.TestCase):
    def test_process_scan_matches_codex_executable_names_without_command_args(self) -> None:
        output = (
            " 101 /usr/local/bin/codex\n"
            " 102 /Applications/Codex.app/Contents/MacOS/Codex\n"
            " 103 Codex Helper (Renderer)\n"
            " 104 /usr/bin/python3\n"
            " 105 /tmp/not-codex\n"
        )
        with patch("cxa.processes.subprocess.run") as run:
            run.return_value.stdout = output
            processes = list_codex_processes()

        self.assertEqual([101, 102, 103], [process.pid for process in processes])
        self.assertEqual(
            ["Codex CLI", "Codex desktop app", "Codex desktop helper"],
            [process.display_name for process in processes],
        )
        run.assert_called_once_with(
            ["ps", "-axo", "pid=,comm="],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_close_sends_only_sigterm_and_waits_for_process_exit(self) -> None:
        process = CodexProcess(101, "/usr/local/bin/codex")
        with (
            patch("cxa.processes.list_codex_processes", side_effect=[[process], []]),
            patch("cxa.processes.os.kill") as kill,
        ):
            close_codex_processes([process])

        kill.assert_called_once_with(process.pid, signal.SIGTERM)

    def test_close_does_not_force_kill_a_process_that_does_not_exit(self) -> None:
        process = CodexProcess(101, "/usr/local/bin/codex")
        with (
            patch("cxa.processes.list_codex_processes", return_value=[process]),
            patch("cxa.processes.os.kill") as kill,
            self.assertRaisesRegex(ProcessManagerError, "still running"),
        ):
            close_codex_processes([process], timeout=0)

        kill.assert_called_once_with(process.pid, signal.SIGTERM)

    def test_close_asks_desktop_app_to_quit_without_signalling_it(self) -> None:
        app = CodexProcess(102, "/Applications/Codex.app/Contents/MacOS/Codex")
        with (
            patch("cxa.processes.sys.platform", "darwin"),
            patch("cxa.processes.list_codex_processes", side_effect=[[app], []]),
            patch("cxa.processes.subprocess.run") as run,
            patch("cxa.processes.os.kill") as kill,
        ):
            run.return_value.returncode = 0
            close_codex_processes([app])

        run.assert_called_once_with(
            ["osascript", "-e", 'tell application "Codex" to quit'],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
