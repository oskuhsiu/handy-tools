from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cxa.auth import AuthError, parse_auth_bytes, read_auth
from cxa.cli import main
from cxa.processes import CodexProcess, ProcessManagerError
from cxa.settings_catalog import (
    SettingDefinition,
    load_catalog,
    merge_definitions,
    parse_config_schema,
    parse_feature_list,
)
from cxa.settings_tui import (
    ALL_CATEGORY,
    COMMON_CATEGORY,
    MISSING,
    SettingsModel,
    SettingsScreen,
    _display_width,
    _read_key,
    add_model_choices,
    setting_category,
)
from cxa.usage import (
    FIVE_HOUR_WINDOW_MINUTES,
    WEEKLY_WINDOW_MINUTES,
    fetch_remote_usage,
    merge_usage,
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def make_auth(
    email: str,
    user_id: str,
    account_id: str,
    *,
    plan: str = "plus",
    access_token: str | None = None,
) -> bytes:
    claims = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": user_id,
            "user_id": user_id,
            "chatgpt_plan_type": plan,
        },
    }
    token = ".".join(
        [
            _b64url(b'{"alg":"none","typ":"JWT"}'),
            _b64url(json.dumps(claims).encode("utf-8")),
            "signature",
        ]
    )
    return (
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "OPENAI_API_KEY": None,
                "tokens": {
                    "id_token": token,
                    "access_token": access_token or f"access-{account_id}",
                    "refresh_token": f"refresh-{account_id}",
                    "account_id": account_id,
                },
                "last_refresh": "2026-07-28T00:00:00Z",
            }
        ).encode("utf-8")
        + b"\n"
    )


def write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)


class CxaCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "codex-home"
        self.home.mkdir()
        self.auth_a = make_auth("a@example.com", "user-a", "account-a", access_token="access-a-v1")
        self.auth_b = make_auth("b@example.com", "user-b", "account-b", plan="pro")
        write_private(self.home / "auth.json", self.auth_a)

    def run_cxa(self, *args: str, home: Path | None = None) -> tuple[int, str, str]:
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch.dict(os.environ, {"CODEX_HOME": str(home or self.home)}, clear=False),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            result = main(list(args))
        return result, output.getvalue(), errors.getvalue()

    def test_add_list_and_switch_preserve_sessions(self) -> None:
        sessions = self.home / "sessions" / "2026" / "07" / "28"
        sessions.mkdir(parents=True)
        sentinel = sessions / "keep-me.txt"
        sentinel.write_text("session data", encoding="utf-8")

        code, output, errors = self.run_cxa("add", "--alias", "personal")
        self.assertEqual(0, code, errors)
        self.assertIn("personal", output)

        write_private(self.home / "auth.json", self.auth_b)
        code, output, errors = self.run_cxa("add", "--alias", "work")
        self.assertEqual(0, code, errors)
        self.assertIn("work", output)

        code, output, errors = self.run_cxa("list")
        self.assertEqual(0, code, errors)
        self.assertIn("personal", output)
        self.assertIn("work", output)
        self.assertIn("b@example.com", output)

        with patch("cxa.cli.list_codex_processes", return_value=[]):
            code, output, errors = self.run_cxa("switch", "personal")
        self.assertEqual(0, code, errors)
        self.assertIn("Switched to personal", output)
        active, _ = read_auth(self.home / "auth.json")
        self.assertEqual("a@example.com", active.email)
        self.assertEqual("session data", sentinel.read_text(encoding="utf-8"))

        with patch("cxa.cli.list_codex_processes", return_value=[]):
            code, _, errors = self.run_cxa("switch", "work")
        self.assertEqual(0, code, errors)
        active, _ = read_auth(self.home / "auth.json")
        self.assertEqual("b@example.com", active.email)

        state_mode = stat.S_IMODE((self.home / ".cxa").stat().st_mode)
        registry_mode = stat.S_IMODE((self.home / ".cxa" / "registry.json").stat().st_mode)
        self.assertEqual(0o700, state_mode)
        self.assertEqual(0o600, registry_mode)
        for snapshot in (self.home / ".cxa" / "accounts").glob("*.json"):
            self.assertEqual(0o600, stat.S_IMODE(snapshot.stat().st_mode))

    def test_switch_refuses_to_overwrite_an_untracked_login(self) -> None:
        code, _, errors = self.run_cxa("add", "--alias", "personal")
        self.assertEqual(0, code, errors)
        write_private(self.home / "auth.json", self.auth_b)

        code, _, errors = self.run_cxa("switch", "personal")
        self.assertEqual(1, code)
        self.assertIn("not cached", errors)
        self.assertEqual(self.auth_b, (self.home / "auth.json").read_bytes())

    def test_switch_prompts_before_closing_clients_even_when_account_is_already_active(self) -> None:
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        auth_before = (self.home / "auth.json").read_bytes()
        process = CodexProcess(42001, "/usr/local/bin/codex")

        with (
            patch("cxa.cli.list_codex_processes", return_value=[process]),
            patch("cxa.cli.close_codex_processes") as close_processes,
            patch("cxa.cli.sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="yes") as prompt,
        ):
            close_processes.return_value = 1
            code, output, errors = self.run_cxa("switch", "personal")

        self.assertEqual(0, code, errors)
        self.assertIn("Closing a Codex CLI process may interrupt active work", errors)
        self.assertIn("Codex CLI: codex (PID 42001)", errors)
        self.assertIn("Already using personal", output)
        self.assertIn("Reopen Codex clients", output)
        prompt.assert_called_once_with(
            "Close them and switch to personal (a@example.com)? [y/N] "
        )
        close_processes.assert_called_once_with([process])
        self.assertEqual(auth_before, (self.home / "auth.json").read_bytes())

    def test_declining_client_close_cancels_switch_without_touching_auth(self) -> None:
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        auth_before = (self.home / "auth.json").read_bytes()
        process = CodexProcess(42002, "/usr/local/bin/codex")

        with (
            patch("cxa.cli.list_codex_processes", return_value=[process]),
            patch("cxa.cli.close_codex_processes") as close_processes,
            patch("cxa.cli.sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="n"),
        ):
            code, output, errors = self.run_cxa("switch", "personal")

        self.assertEqual(1, code)
        self.assertIn("switch cancelled", errors)
        self.assertNotIn("Already using", output)
        close_processes.assert_not_called()
        self.assertEqual(auth_before, (self.home / "auth.json").read_bytes())

    def test_noninteractive_switch_refuses_to_close_detected_clients(self) -> None:
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        auth_before = (self.home / "auth.json").read_bytes()
        process = CodexProcess(42003, "/usr/local/bin/codex")

        with (
            patch("cxa.cli.list_codex_processes", return_value=[process]),
            patch("cxa.cli.close_codex_processes") as close_processes,
            patch("cxa.cli.sys.stdin.isatty", return_value=False),
            patch("builtins.input") as prompt,
        ):
            code, _, errors = self.run_cxa("switch", "personal")

        self.assertEqual(1, code)
        self.assertIn("from an interactive terminal", errors)
        close_processes.assert_not_called()
        prompt.assert_not_called()
        self.assertEqual(auth_before, (self.home / "auth.json").read_bytes())

    def test_switch_aborts_if_accepted_clients_do_not_close(self) -> None:
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        auth_before = (self.home / "auth.json").read_bytes()
        process = CodexProcess(42004, "/usr/local/bin/codex")

        with (
            patch("cxa.cli.list_codex_processes", return_value=[process]),
            patch(
                "cxa.cli.close_codex_processes",
                side_effect=ProcessManagerError("still running"),
            ) as close_processes,
            patch("cxa.cli.sys.stdin.isatty", return_value=True),
            patch("builtins.input", return_value="y"),
        ):
            code, output, errors = self.run_cxa("switch", "personal")

        self.assertEqual(1, code)
        self.assertIn("could not close Codex clients", errors)
        self.assertNotIn("Already using", output)
        close_processes.assert_called_once_with([process])
        self.assertEqual(auth_before, (self.home / "auth.json").read_bytes())

    def test_same_email_workspaces_require_alias_or_id(self) -> None:
        first = make_auth("same@example.com", "user-same", "workspace-1")
        second = make_auth("same@example.com", "user-same", "workspace-2")
        write_private(self.home / "auth.json", first)
        self.assertEqual(0, self.run_cxa("add")[0])
        write_private(self.home / "auth.json", second)
        self.assertEqual(0, self.run_cxa("add")[0])

        code, _, errors = self.run_cxa("switch", "same@example.com")
        self.assertEqual(1, code)
        self.assertIn("multiple workspaces", errors)

    def test_remove_active_cache_leaves_live_auth_untouched(self) -> None:
        sessions = self.home / "sessions"
        sessions.mkdir()
        sentinel = sessions / "sentinel"
        sentinel.write_text("keep", encoding="utf-8")
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        before = (self.home / "auth.json").read_bytes()

        code, output, errors = self.run_cxa("remove", "personal")
        self.assertEqual(0, code, errors)
        self.assertIn("Removed personal", output)
        self.assertEqual(before, (self.home / "auth.json").read_bytes())
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))

    def test_export_and_import_restore_alias(self) -> None:
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        export_dir = Path(self.temp.name) / "export"
        code, _, errors = self.run_cxa("export", str(export_dir))
        self.assertEqual(0, code, errors)
        self.assertEqual(0o700, stat.S_IMODE(export_dir.stat().st_mode))
        for exported in export_dir.glob("*.json"):
            self.assertEqual(0o600, stat.S_IMODE(exported.stat().st_mode))

        second_home = Path(self.temp.name) / "second-home"
        second_home.mkdir()
        write_private(second_home / "auth.json", self.auth_b)
        code, _, errors = self.run_cxa("import", str(export_dir), home=second_home)
        self.assertEqual(0, code, errors)
        code, output, errors = self.run_cxa("list", home=second_home)
        self.assertEqual(0, code, errors)
        self.assertIn("personal", output)
        self.assertIn("a@example.com", output)

    def test_clear_only_removes_cxa_cache(self) -> None:
        sessions = self.home / "sessions"
        sessions.mkdir()
        sentinel = sessions / "sentinel"
        sentinel.write_text("keep", encoding="utf-8")
        self.assertEqual(0, self.run_cxa("add")[0])
        live = (self.home / "auth.json").read_bytes()

        code, _, errors = self.run_cxa("clear", "--yes")
        self.assertEqual(0, code, errors)
        self.assertEqual(live, (self.home / "auth.json").read_bytes())
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))
        registry = json.loads((self.home / ".cxa" / "registry.json").read_bytes())
        self.assertEqual({}, registry["accounts"])

    def test_local_usage_is_shown_only_after_account_activation(self) -> None:
        five_hour_used = 20.0
        weekly_used = 10.0
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        observed = datetime.now(timezone.utc) + timedelta(seconds=1)
        rollout = self.home / "sessions" / "2026" / "07" / "28" / "rollout-test.jsonl"
        rollout.parent.mkdir(parents=True)
        event = {
            "timestamp": observed.isoformat(),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": five_hour_used,
                        "window_minutes": FIVE_HOUR_WINDOW_MINUTES,
                    },
                    "secondary": {
                        "used_percent": weekly_used,
                        "window_minutes": WEEKLY_WINDOW_MINUTES,
                    },
                    "plan_type": "plus",
                },
            },
        }
        rollout.write_text(json.dumps(event) + "\n", encoding="utf-8")

        code, output, errors = self.run_cxa("list")
        self.assertEqual(0, code, errors)
        self.assertIn("5H", output)
        self.assertRegex(
            output,
            rf"personal\s+a@example\.com\s+Plus\s+"
            rf"{100 - five_hour_used:.0f}%\s+{100 - weekly_used:.0f}%\s+",
        )

    def test_first_add_seeds_usage_from_latest_preexisting_rollout(self) -> None:
        five_hour_used = 20.0
        weekly_used = 10.0
        observed = datetime.now(timezone.utc) - timedelta(minutes=1)
        rollout = self.home / "sessions" / "2026" / "07" / "28" / "rollout-before-add.jsonl"
        rollout.parent.mkdir(parents=True)
        event = {
            "timestamp": observed.isoformat(),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": five_hour_used,
                        "window_minutes": FIVE_HOUR_WINDOW_MINUTES,
                    },
                    "secondary": {
                        "used_percent": weekly_used,
                        "window_minutes": WEEKLY_WINDOW_MINUTES,
                    },
                    "plan_type": "plus",
                },
            },
        }
        rollout.write_text(json.dumps(event) + "\n", encoding="utf-8")

        code, _, errors = self.run_cxa("add", "--alias", "personal")
        self.assertEqual(0, code, errors)
        code, output, errors = self.run_cxa("list")
        self.assertEqual(0, code, errors)
        self.assertIn("5H", output)
        self.assertRegex(
            output,
            rf"personal\s+a@example\.com\s+Plus\s+"
            rf"{100 - five_hour_used:.0f}%\s+{100 - weekly_used:.0f}%\s+",
        )

    def test_list_displays_local_usage_when_cache_is_read_only(self) -> None:
        five_hour_used = 25.0
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        observed = datetime.now(timezone.utc) + timedelta(seconds=1)
        rollout = self.home / "sessions" / "2026" / "07" / "28" / "rollout-read-only.jsonl"
        rollout.parent.mkdir(parents=True)
        event = {
            "timestamp": observed.isoformat(),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": five_hour_used,
                        "window_minutes": FIVE_HOUR_WINDOW_MINUTES,
                    },
                    "secondary": None,
                    "plan_type": "plus",
                },
            },
        }
        rollout.write_text(json.dumps(event) + "\n", encoding="utf-8")

        with patch(
            "cxa.cli.Store.locked",
            side_effect=PermissionError("read-only cache"),
        ):
            code, output, errors = self.run_cxa("list")

        self.assertEqual(0, code, errors)
        self.assertRegex(
            output,
            rf"personal\s+a@example\.com\s+Plus\s+"
            rf"{100 - five_hour_used:.0f}%\s+unknown\s+",
        )

    def test_only_cached_account_can_display_pre_activation_usage(self) -> None:
        weekly_used = 9.0
        weekly_reset_at = 1785728826
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])
        observed = datetime.now(timezone.utc) - timedelta(minutes=1)
        rollout = self.home / "sessions" / "2026" / "07" / "28" / "rollout-pre-activation.jsonl"
        rollout.parent.mkdir(parents=True)
        event = {
            "timestamp": observed.isoformat(),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": weekly_used,
                        "window_minutes": WEEKLY_WINDOW_MINUTES,
                        "resets_at": weekly_reset_at,
                    },
                    "secondary": None,
                    "plan_type": "plus",
                },
            },
        }
        rollout.write_text(json.dumps(event) + "\n", encoding="utf-8")

        code, output, errors = self.run_cxa("list")
        self.assertEqual(0, code, errors)
        expected_reset = (
            datetime.fromtimestamp(weekly_reset_at, timezone.utc)
            .astimezone()
            .strftime("%m-%d %H:%M")
        )
        self.assertIn(expected_reset, output)
        self.assertIn("RESET", output)
        self.assertIn("5H", output)
        self.assertRegex(
            output,
            rf"personal\s+a@example\.com\s+Plus\s+unknown\s+"
            rf"{100 - weekly_used:.0f}%\s+",
        )

    def test_refresh_preserves_local_windows_and_separates_accounts(self) -> None:
        personal_five_hour_used = 9.0
        personal_weekly_used = 20.0
        work_weekly_used = 30.0
        now = datetime.now(timezone.utc)
        personal_activated_at = now - timedelta(minutes=2)
        personal_usage_observed_at = now - timedelta(minutes=1)
        remote_observed_at = now.isoformat()
        weekly_reset_at = int((now + timedelta(days=7)).timestamp())
        self.assertEqual(0, self.run_cxa("add", "--alias", "personal")[0])

        registry_path = self.home / ".cxa" / "registry.json"
        registry = json.loads(registry_path.read_bytes())
        registry["active_since"] = personal_activated_at.isoformat()
        write_private(
            registry_path,
            json.dumps(registry).encode("utf-8") + b"\n",
        )

        rollout = self.home / "sessions" / "2026" / "07" / "28" / "rollout-personal.jsonl"
        rollout.parent.mkdir(parents=True)
        event = {
            "timestamp": personal_usage_observed_at.isoformat(),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {
                        "used_percent": personal_five_hour_used,
                        "window_minutes": FIVE_HOUR_WINDOW_MINUTES,
                    },
                    "secondary": None,
                    "plan_type": "plus",
                },
            },
        }
        rollout.write_text(json.dumps(event) + "\n", encoding="utf-8")
        code, output, errors = self.run_cxa("list")
        self.assertEqual(0, code, errors)
        self.assertRegex(
            output,
            rf"personal\s+a@example\.com\s+Plus\s+"
            rf"{100 - personal_five_hour_used:.0f}%\s+unknown\s+",
        )

        write_private(self.home / "auth.json", self.auth_b)
        self.assertEqual(0, self.run_cxa("add", "--alias", "work")[0])

        def remote_usage(auth_path: Path) -> dict[str, object]:
            info, _ = read_auth(auth_path)
            used_percent = (
                personal_weekly_used
                if info.account_id == "account-a"
                else work_weekly_used
            )
            return {
                "primary": {
                    "used_percent": used_percent,
                    "window_minutes": WEEKLY_WINDOW_MINUTES,
                    "resets_at": weekly_reset_at,
                },
                "secondary": None,
                "reset_credits": None,
                "plan_type": info.plan,
                "source": "remote",
                "observed_at": remote_observed_at,
            }

        with patch("cxa.cli.fetch_remote_usage", side_effect=remote_usage):
            code, output, errors = self.run_cxa("list", "--refresh")

        self.assertEqual(0, code, errors)
        personal = next(line for line in output.splitlines() if "personal" in line)
        work = next(line for line in output.splitlines() if "work" in line)
        self.assertIn("5H", output)
        self.assertRegex(
            personal,
            rf"personal\s+a@example\.com\s+Plus\s+"
            rf"{100 - personal_five_hour_used:.0f}%\s+"
            rf"{100 - personal_weekly_used:.0f}%\s+",
        )
        self.assertRegex(
            work,
            rf"work\s+b@example\.com\s+Pro\s+unknown\s+"
            rf"{100 - work_weekly_used:.0f}%\s+",
        )

        registry = json.loads(registry_path.read_bytes())
        records = {record["alias"]: record for record in registry["accounts"].values()}
        personal_windows = {
            window["window_minutes"]: window["used_percent"]
            for window in (
                records["personal"]["usage"]["primary"],
                records["personal"]["usage"]["secondary"],
            )
            if window is not None
        }
        work_windows = {
            window["window_minutes"]: window["used_percent"]
            for window in (
                records["work"]["usage"]["primary"],
                records["work"]["usage"]["secondary"],
            )
            if window is not None
        }
        self.assertEqual(
            {
                FIVE_HOUR_WINDOW_MINUTES: personal_five_hour_used,
                WEEKLY_WINDOW_MINUTES: personal_weekly_used,
            },
            personal_windows,
        )
        self.assertEqual(
            {WEEKLY_WINDOW_MINUTES: work_weekly_used},
            work_windows,
        )

    def test_auth_parser_rejects_mismatched_account_ids(self) -> None:
        data = json.loads(self.auth_a)
        data["tokens"]["account_id"] = "wrong"
        with self.assertRaisesRegex(AuthError, "do not match"):
            parse_auth_bytes(json.dumps(data).encode("utf-8"))

    def test_import_rejects_symlink(self) -> None:
        source = Path(self.temp.name) / "source.json"
        source.write_bytes(self.auth_a)
        link = Path(self.temp.name) / "source-link.json"
        link.symlink_to(source)
        code, _, errors = self.run_cxa("import", str(link))
        self.assertEqual(1, code)
        self.assertIn("symlinked import", errors)

    def test_state_directory_symlink_is_rejected(self) -> None:
        external = Path(self.temp.name) / "external"
        external.mkdir()
        (self.home / ".cxa").symlink_to(external, target_is_directory=True)
        code, _, errors = self.run_cxa("add")
        self.assertEqual(1, code)
        self.assertIn("symlinked state directory", errors)
        self.assertEqual([], list(external.iterdir()))

    def test_export_refuses_a_previous_export_directory(self) -> None:
        self.assertEqual(0, self.run_cxa("add")[0])
        export_dir = Path(self.temp.name) / "export"
        self.assertEqual(0, self.run_cxa("export", str(export_dir))[0])
        code, _, errors = self.run_cxa("export", str(export_dir))
        self.assertEqual(1, code)
        self.assertIn("already contains", errors)

    def test_python_entrypoint_runs_as_a_process(self) -> None:
        environment = os.environ.copy()
        environment["CODEX_HOME"] = str(self.home)
        added = subprocess.run(
            [sys.executable, str(ROOT / "cxa.py"), "add", "--alias", "process"],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertEqual(0, added.returncode, added.stderr)
        listed = subprocess.run(
            [sys.executable, str(ROOT / "cxa.py"), "list"],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertEqual(0, listed.returncode, listed.stderr)
        self.assertIn("process", listed.stdout)

    def test_all_help_pages_include_examples(self) -> None:
        commands = [
            None,
            "add",
            "list",
            "switch",
            "remove",
            "alias",
            "import",
            "export",
            "clear",
            "settings",
        ]
        for command in commands:
            arguments = [sys.executable, str(ROOT / "cxa.py")]
            if command is not None:
                arguments.append(command)
            arguments.append("--help")
            result = subprocess.run(
                arguments,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("Examples:", result.stdout, command or "top-level")


class SettingsCatalogTest(unittest.TestCase):
    def test_schema_flattens_boolean_enum_and_nested_settings(self) -> None:
        properties: dict[str, object] = {
            f"filler_{index}": {"type": "boolean"}
            for index in range(50)
        }
        properties.update(
            {
                "enabled": {
                    "type": "boolean",
                    "description": "Enable the example.",
                },
                "mode": {"$ref": "#/definitions/Mode"},
                "group": {
                    "type": "object",
                    "properties": {
                        "child": {"type": "boolean"},
                    },
                },
                "servers": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "required": {"type": "boolean"},
                        },
                    },
                },
            }
        )
        schema = {
            "type": "object",
            "properties": properties,
            "definitions": {
                "Mode": {
                    "type": "string",
                    "enum": ["one", "two"],
                },
            },
        }

        definitions = {
            item.key: item
            for item in parse_config_schema(json.dumps(schema))
        }

        self.assertEqual("boolean", definitions["enabled"].kind)
        self.assertEqual("enum", definitions["mode"].kind)
        self.assertEqual(("one", "two"), definitions["mode"].choices)
        self.assertEqual("boolean", definitions["group.child"].kind)
        self.assertIn("servers.<name>.required", definitions)
        self.assertTrue(definitions["servers.<name>.required"].is_dynamic)

    def test_feature_stages_are_merged_into_documented_settings(self) -> None:
        documented = [
            SettingDefinition(
                "features.apps",
                "boolean",
                "Apps",
                "boolean",
            )
        ]
        features = parse_feature_list(
            "apps stable true\nold_flag removed false\n"
        )

        merged = {item.key: item for item in merge_definitions(documented, features)}

        self.assertEqual("stable", merged["features.apps"].stage)
        self.assertEqual("removed", merged["features.old_flag"].stage)
        self.assertFalse(merged["features.old_flag"].editable(local=False))

    def test_bundled_catalog_contains_current_codex_settings(self) -> None:
        definitions, metadata = load_catalog(Path("/missing/catalog.json"))
        by_key = {definition.key: definition for definition in definitions}

        self.assertGreater(len(definitions), 500)
        self.assertEqual(1, metadata["schema_version"])
        self.assertEqual("boolean", by_key["agents.enabled"].kind)
        self.assertEqual("enum", by_key["sandbox_mode"].kind)
        self.assertIn("features.multi_agent", by_key)


class SettingsModelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.definitions = [
            SettingDefinition("enabled", "boolean", "", "boolean"),
            SettingDefinition(
                "mode",
                "one | two",
                "",
                "enum",
                ("one", "two"),
            ),
            SettingDefinition("name", "string", "", "readonly"),
        ]

    def test_toggle_uses_inherited_boolean_and_enum_cycles_through_unset(self) -> None:
        model = SettingsModel(
            self.definitions,
            {},
            {"enabled": True},
            local=False,
        )

        model.toggle(0)
        model.cycle(1, 1)

        self.assertIs(False, model.value(0))
        self.assertEqual("one", model.value(1))
        model.cycle(1, -1)
        self.assertIs(MISSING, model.value(1))

    def test_save_and_restore_generate_only_changed_edits(self) -> None:
        model = SettingsModel(
            self.definitions,
            {"enabled": True, "mode": "one"},
            {"enabled": True, "mode": "one"},
            local=False,
        )
        model.toggle(0)
        model.cycle(1, -1)

        edits = model.edits(model.draft)
        self.assertEqual(
            [
                {
                    "keyPath": "enabled",
                    "value": False,
                    "mergeStrategy": "upsert",
                },
                {
                    "keyPath": "mode",
                    "value": None,
                    "mergeStrategy": "upsert",
                },
            ],
            edits,
        )

        model.saved()
        model.restore_draft()
        restore = model.edits(model.original)
        self.assertEqual(True, restore[0]["value"])
        self.assertEqual("one", restore[1]["value"])

    def test_models_become_left_right_choices(self) -> None:
        definitions = [
            SettingDefinition("model", "string", "", "readonly"),
            SettingDefinition("other", "string", "", "readonly"),
        ]

        updated = add_model_choices(definitions, ["gpt-a", "gpt-b"])

        self.assertEqual("enum", updated[0].kind)
        self.assertEqual(("gpt-a", "gpt-b"), updated[0].choices)
        self.assertEqual("readonly", updated[1].kind)

    def test_arrow_key_sequence_is_not_mistaken_for_escape(self) -> None:
        for sequence, expected in (
            (b"\x1b[B", "down"),
            (b"\x1b[Z", "backtab"),
            (b"\t", "tab"),
            (b"\x7f", "backspace"),
        ):
            with self.subTest(expected=expected):
                read_descriptor, write_descriptor = os.pipe()
                os.write(write_descriptor, sequence)
                os.close(write_descriptor)
                with os.fdopen(
                    read_descriptor,
                    "r",
                    encoding="utf-8",
                ) as stream:
                    self.assertEqual(expected, _read_key(stream))

    def test_common_category_overlaps_topic_categories_without_copying_values(
        self,
    ) -> None:
        definitions = [
            SettingDefinition(
                "model",
                "string",
                "Model choice",
                "enum",
                ("gpt-a", "gpt-b"),
            ),
            SettingDefinition(
                "features.fast_mode",
                "boolean",
                "Fast mode",
                "boolean",
            ),
            SettingDefinition(
                "tui.animations",
                "boolean",
                "Animations",
                "boolean",
            ),
        ]
        model = SettingsModel(definitions, {}, {}, local=False)
        screen = SettingsScreen(model, Path("/tmp/config.toml"))

        self.assertEqual(COMMON_CATEGORY, screen.category)
        self.assertEqual([0, 1], screen._matching_indices())
        self.assertEqual(
            [
                COMMON_CATEGORY,
                ALL_CATEGORY,
                "Models & Agents",
                "Interface",
                "Features",
            ],
            screen.categories,
        )
        title = re.sub(
            r"\x1b\[[0-9;]*m",
            "",
            screen._render_frame(40, 12).splitlines()[0],
        )
        self.assertTrue(title.startswith("[Common 1/5]"), title)

        model.cycle(screen.selected, 1)
        screen._change_category(1)

        self.assertEqual(ALL_CATEGORY, screen.category)
        self.assertEqual(0, screen.selected)
        self.assertEqual("gpt-a", model.value(screen.selected))

    def test_filter_matches_current_category_and_can_be_cancelled(self) -> None:
        definitions = [
            SettingDefinition(
                "model",
                "string",
                "Choose the primary model",
                "enum",
                ("gpt-a", "gpt-b"),
            ),
            SettingDefinition(
                "web_search",
                "disabled | live",
                "Search mode",
                "enum",
                ("disabled", "live"),
            ),
            SettingDefinition(
                "tui.animations",
                "boolean",
                "Smooth movement",
                "boolean",
            ),
        ]
        screen = SettingsScreen(
            SettingsModel(definitions, {}, {}, local=False),
            Path("/tmp/config.toml"),
        )

        screen._begin_filter()
        for character in "LIVE":
            screen._filter_key(character)
        screen._filter_key("enter")

        self.assertEqual([1], screen._matching_indices())
        self.assertEqual(1, screen.selected)
        self.assertFalse(screen.filtering)

        screen.filter_text = ""
        screen._ensure_selection()
        screen._begin_filter()
        for character in "no-match":
            screen._filter_key(character)

        self.assertEqual([], screen._matching_indices())
        self.assertEqual(-1, screen.selected)
        self.assertIn(
            "No settings match",
            screen._render_frame(80, 24),
        )

        screen._filter_key("escape")

        self.assertEqual("", screen.filter_text)
        self.assertEqual(1, screen.selected)
        self.assertFalse(screen.filtering)

    def test_filter_prioritizes_setting_key_matches(self) -> None:
        definitions = [
            SettingDefinition(
                "agents.interrupt_message",
                "boolean",
                "Record a model-visible message",
                "boolean",
            ),
            SettingDefinition(
                "debug.save_model_fields",
                "boolean",
                "Debug output",
                "boolean",
            ),
            SettingDefinition(
                "model",
                "string",
                "Primary choice",
                "enum",
                ("gpt-a", "gpt-b"),
            ),
        ]
        screen = SettingsScreen(
            SettingsModel(definitions, {}, {}, local=False),
            Path("/tmp/config.toml"),
        )
        screen._change_category(1)
        screen.filter_text = "model"
        screen._ensure_selection()

        self.assertEqual(ALL_CATEGORY, screen.category)
        self.assertEqual([2, 1, 0], screen._matching_indices())
        self.assertEqual(2, screen.selected)

    def test_settings_are_assigned_to_one_topic_category(self) -> None:
        self.assertEqual("Models & Agents", setting_category("model"))
        self.assertEqual(
            "Safety & Access",
            setting_category("sandbox_workspace_write.network_access"),
        )
        self.assertEqual(
            "Tools & MCP",
            setting_category("mcp_servers.example.enabled"),
        )
        self.assertEqual(
            "Features",
            setting_category("features.prevent_idle_sleep"),
        )
        self.assertEqual("Advanced", setting_category("windows.sandbox"))

    def test_layout_stays_within_terminal_at_common_sizes(self) -> None:
        definitions = [
            SettingDefinition(
                f"very_long_setting_group.setting_number_{index}",
                "one | two | a-very-long-option",
                "First line.\nSecond line with \x1b[31mcontrol text.",
                "enum",
                ("one", "two", "a-very-long-option"),
            )
            for index in range(30)
        ]
        model = SettingsModel(definitions, {}, {}, local=False)
        screen = SettingsScreen(
            model,
            Path("/a/very/long/repository/path/.codex/config.toml"),
        )
        ansi = re.compile(r"\x1b\[[0-9;]*m")

        for width, height in ((40, 12), (60, 16), (80, 24), (120, 30)):
            with self.subTest(width=width, height=height):
                frame = screen._render_frame(width, height)
                lines = frame.splitlines()
                self.assertLessEqual(len(lines), height)
                self.assertNotIn("\n", frame.replace("\r\n", ""))
                for line in lines:
                    visible = ansi.sub("", line)
                    self.assertLessEqual(_display_width(visible), width - 1, visible)

        narrow_header = ansi.sub("", screen._render_frame(40, 12).splitlines()[1])
        wide_header = ansi.sub("", screen._render_frame(80, 24).splitlines()[1])
        self.assertNotIn("TYPE", narrow_header)
        self.assertIn("TYPE", wide_header)

    def test_selected_row_remains_in_frame_when_scrolling(self) -> None:
        definitions = [
            SettingDefinition(f"setting_{index}", "boolean", "", "boolean")
            for index in range(40)
        ]
        screen = SettingsScreen(
            SettingsModel(definitions, {}, {}, local=False),
            Path("/tmp/config.toml"),
        )

        for _ in range(30):
            frame = screen._render_frame(80, 24)
            highlighted = [
                line for line in frame.splitlines() if line.startswith("\x1b[7m")
            ]
            self.assertEqual(1, len(highlighted))
            self.assertIn(f"setting_{screen.selected}", highlighted[0])
            screen._move(1)


class UsageMergeTest(unittest.TestCase):
    def test_each_window_uses_its_own_observation_time(self) -> None:
        initial_five_hour_used = 9.0
        newer_five_hour_used = 12.0
        weekly_used = 20.0
        latest_observed_at = "2026-07-28T03:18:00+00:00"
        five_hour = {
            "primary": {
                "used_percent": initial_five_hour_used,
                "window_minutes": FIVE_HOUR_WINDOW_MINUTES,
            },
            "secondary": None,
            "source": "local",
            "observed_at": "2026-07-28T02:46:00+00:00",
        }
        weekly = {
            "primary": {
                "used_percent": weekly_used,
                "window_minutes": WEEKLY_WINDOW_MINUTES,
            },
            "secondary": None,
            "source": "remote",
            "observed_at": latest_observed_at,
        }
        newer_five_hour = {
            "primary": {
                "used_percent": newer_five_hour_used,
                "window_minutes": FIVE_HOUR_WINDOW_MINUTES,
            },
            "secondary": None,
            "source": "local",
            "observed_at": "2026-07-28T03:00:00+00:00",
        }

        cached = merge_usage(five_hour, weekly)
        merged = merge_usage(cached, newer_five_hour)
        self.assertIsNotNone(merged)
        windows = {
            window["window_minutes"]: window["used_percent"]
            for window in (merged["primary"], merged["secondary"])
            if window is not None
        }
        self.assertEqual(
            {
                FIVE_HOUR_WINDOW_MINUTES: newer_five_hour_used,
                WEEKLY_WINDOW_MINUTES: weekly_used,
            },
            windows,
        )
        self.assertEqual(latest_observed_at, merged["observed_at"])


class UsageHttpTest(unittest.TestCase):
    def test_remote_usage_sends_expected_headers_and_parses_response(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            auth_path = Path(directory) / "auth.json"
            write_private(auth_path, make_auth("api@example.com", "user-api", "account-api"))
            captured: dict[str, str] = {}

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    captured["authorization"] = self.headers.get("Authorization", "")
                    captured["account"] = self.headers.get("ChatGPT-Account-Id", "")
                    body = json.dumps(
                        {
                            "plan_type": "plus",
                            "rate_limit": {
                                "primary_window": {
                                    "used_percent": 25,
                                    "limit_window_seconds": 18000,
                                    "reset_at": 100,
                                },
                                "secondary_window": {
                                    "used_percent": 40,
                                    "limit_window_seconds": 604800,
                                    "reset_at": 200,
                                },
                            },
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format: str, *args: object) -> None:
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            usage = fetch_remote_usage(
                auth_path,
                f"http://127.0.0.1:{server.server_port}/usage",
            )
            self.assertEqual("Bearer access-account-api", captured["authorization"])
            self.assertEqual("account-api", captured["account"])
            self.assertEqual(25.0, usage["primary"]["used_percent"])
            self.assertEqual(40.0, usage["secondary"]["used_percent"])
            self.assertEqual(
                FIVE_HOUR_WINDOW_MINUTES,
                usage["primary"]["window_minutes"],
            )
            self.assertEqual(
                WEEKLY_WINDOW_MINUTES,
                usage["secondary"]["window_minutes"],
            )


if __name__ == "__main__":
    unittest.main()
