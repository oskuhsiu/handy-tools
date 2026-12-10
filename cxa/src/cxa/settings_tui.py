"""Interactive terminal UI for simple Codex settings."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import selectors
import shutil
import sys
import termios
import tempfile
import tty
from typing import Any, TextIO
import unicodedata

from .codex_config import (
    CodexAppServer,
    CodexConfigError,
    config_layers,
    effective_from_layers,
    layer_for_path,
    nested_value,
)
from .settings_catalog import SettingDefinition
from .store import atomic_write


class _MissingValue:
    def __deepcopy__(self, _: dict[int, Any]) -> "_MissingValue":
        return self


MISSING = _MissingValue()


class SettingsUiError(RuntimeError):
    """Raised when the interactive settings screen cannot run."""


COMMON_CATEGORY = "Common"
ALL_CATEGORY = "All"

COMMON_SETTING_KEYS = frozenset(
    {
        "agents.enabled",
        "approvals_reviewer",
        "check_for_update_on_startup",
        "features.apps",
        "features.fast_mode",
        "features.image_generation",
        "features.in_app_browser",
        "features.memories",
        "features.multi_agent",
        "features.plugins",
        "history.persistence",
        "model",
        "model_reasoning_effort",
        "model_reasoning_summary",
        "model_verbosity",
        "personality",
        "plan_mode_reasoning_effort",
        "sandbox_mode",
        "service_tier",
        "tui.vim_mode_default",
        "web_search",
    }
)

_CATEGORY_RULES = (
    (
        "Models & Agents",
        (
            "agents.",
            "hide_agent_reasoning",
            "memories.",
            "model",
            "model_auto_compact_token_limit_scope",
            "model_reasoning_effort",
            "model_reasoning_summary",
            "model_verbosity",
            "personality",
            "plan_mode_reasoning_effort",
            "review_model",
            "service_tier",
            "show_raw_agent_reasoning",
            "features.concurrent_reasoning_summaries",
            "features.external_agent_memory_import",
            "features.memories",
            "features.memory_tool",
            "features.multi_agent",
            "features.multi_agent_v2.",
            "features.personality",
            "features.use_agent_identity",
        ),
    ),
    (
        "Safety & Access",
        (
            "allow_login_shell",
            "approval_policy.",
            "approvals_reviewer",
            "include_permissions_instructions",
            "sandbox_mode",
            "sandbox_workspace_write.",
            "shell_environment_policy.",
        ),
    ),
    (
        "Apps & Extensions",
        (
            "apps.",
            "marketplaces.",
            "orchestrator.",
            "plugins.",
            "skills.",
            "features.apps",
            "features.apps_mcp_path_override.",
            "features.connectors",
            "features.enable_mcp_apps",
            "features.plugin_sharing",
            "features.plugins",
            "features.remote_plugin",
            "features.skill_mcp_dependency_install",
            "features.skill_search",
        ),
    ),
    (
        "Tools & MCP",
        (
            "mcp_oauth_credentials_store",
            "mcp_servers.",
            "tool_suggest.",
            "tools.",
            "web_search",
            "features.browser_use",
            "features.browser_use_external",
            "features.browser_use_full_cdp_access",
            "features.code_mode.",
            "features.code_mode_buffered_exec",
            "features.code_mode_host.",
            "features.code_mode_only",
            "features.in_app_browser",
            "features.non_prefixed_mcp_tool_names.",
            "features.shell_tool",
            "features.standalone_web_search",
            "features.tool_call_mcp_elicitation",
            "features.tool_suggest",
            "features.unified_exec",
            "features.web_search",
            "features.web_search_cached",
            "features.web_search_request",
        ),
    ),
    (
        "Interface",
        (
            "check_for_update_on_startup",
            "disable_paste_burst",
            "feedback.",
            "file_opener",
            "notice.",
            "suppress_unstable_features_warning",
            "tui.",
            "features.in_app_updates",
            "features.mentions_v2",
            "features.terminal_visualization_instructions",
        ),
    ),
    (
        "Context & History",
        (
            "experimental_thread_store.",
            "ghost_snapshot.",
            "history.",
            "include_apps_instructions",
            "include_collaboration_mode_instructions",
            "include_environment_context",
            "features.local_thread_store_compression",
            "features.remote_compaction_v2",
            "features.shell_snapshot",
            "features.workspace_dependencies",
        ),
    ),
    (
        "Network & Realtime",
        (
            "model_providers.",
            "realtime.",
            "features.network_proxy.",
            "features.realtime_conversation",
            "features.respect_system_proxy",
        ),
    ),
    (
        "Authentication",
        (
            "cli_auth_credentials_store",
            "forced_login_method",
            "features.auth_elicitation",
            "features.secret_auth_storage",
        ),
    ),
    (
        "Diagnostics",
        (
            "analytics.",
            "debug.",
            "otel.",
            "features.rollout_budget.",
            "features.runtime_metrics",
        ),
    ),
    ("Features", ("features.", "experimental_")),
)


def _matches_category_rule(key: str, rule: str) -> bool:
    return key.startswith(rule) if rule.endswith(".") else key == rule


def setting_category(key: str) -> str:
    for category, rules in _CATEGORY_RULES:
        if any(_matches_category_rule(key, rule) for rule in rules):
            return category
    return "Advanced"


class SettingsModel:
    def __init__(
        self,
        definitions: list[SettingDefinition],
        scoped_config: dict[str, Any],
        effective_config: dict[str, Any],
        *,
        local: bool,
    ):
        self.definitions = definitions
        self.local = local
        self.effective_config = effective_config
        self.original = {
            definition.key: deepcopy(
                nested_value(scoped_config, definition.key, MISSING)
            )
            for definition in definitions
        }
        self.persisted = deepcopy(self.original)
        self.draft = deepcopy(self.original)
        self.saved_once = False

    def editable(self, index: int) -> bool:
        return self.definitions[index].editable(local=self.local)

    def value(self, index: int) -> Any:
        return self.draft[self.definitions[index].key]

    def effective_value(self, index: int) -> Any:
        definition = self.definitions[index]
        return nested_value(self.effective_config, definition.key, MISSING)

    def toggle(self, index: int) -> None:
        if not self.editable(index):
            return
        definition = self.definitions[index]
        if definition.kind != "boolean":
            return
        current = self.value(index)
        if not isinstance(current, bool):
            current = self.effective_value(index)
        self.draft[definition.key] = not current if isinstance(current, bool) else True

    def cycle(self, index: int, direction: int) -> None:
        if not self.editable(index):
            return
        definition = self.definitions[index]
        if definition.kind != "enum" or not definition.choices:
            return
        values: list[Any] = [MISSING, *definition.choices]
        current = self.value(index)
        try:
            position = values.index(current)
        except ValueError:
            position = 0
        self.draft[definition.key] = values[(position + direction) % len(values)]

    @staticmethod
    def _same(left: Any, right: Any) -> bool:
        if left is MISSING or right is MISSING:
            return left is right
        return left == right

    def dirty(self) -> bool:
        return any(
            not self._same(self.draft[key], self.persisted[key])
            for key in self.draft
        )

    def edits(self, target: dict[str, Any]) -> list[dict[str, Any]]:
        edits: list[dict[str, Any]] = []
        for definition in self.definitions:
            key = definition.key
            if not definition.editable(local=self.local):
                continue
            value = target[key]
            if self._same(value, self.persisted[key]):
                continue
            edits.append(
                {
                    "keyPath": key,
                    "value": None if value is MISSING else value,
                    "mergeStrategy": "upsert",
                }
            )
        return edits

    def saved(self) -> None:
        self.persisted = deepcopy(self.draft)
        self.saved_once = True

    def restore_draft(self) -> None:
        self.draft = deepcopy(self.original)

    def restored(self) -> None:
        self.persisted = deepcopy(self.original)
        self.draft = deepcopy(self.original)
        self.saved_once = True


def add_runtime_choices(
    definitions: list[SettingDefinition],
    options: dict[str, list[str]],
) -> list[SettingDefinition]:
    choices_by_key = {
        "model": options.get("models", []),
        "review_model": options.get("models", []),
        "model_reasoning_effort": options.get("efforts", []),
        "plan_mode_reasoning_effort": options.get("efforts", []),
        "agents.default_subagent_reasoning_effort": options.get("efforts", []),
        "service_tier": options.get("service_tiers", []),
    }
    result: list[SettingDefinition] = []
    for definition in definitions:
        choices = choices_by_key.get(definition.key, [])
        if choices:
            result.append(
                replace(
                    definition,
                    kind="enum",
                    choices=tuple(choices),
                )
            )
        else:
            result.append(definition)
    return result


def add_model_choices(
    definitions: list[SettingDefinition],
    models: list[str],
) -> list[SettingDefinition]:
    return add_runtime_choices(definitions, {"models": models})


def _format_value(value: Any, width: int) -> str:
    if value is MISSING:
        return "unset"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        text = str(value)
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return _fit(text, width).rstrip()


def _safe_line(text: str) -> str:
    normalized = " ".join(text.split())
    return "".join(
        character
        for character in normalized
        if ord(character) >= 32 and character != "\x7f"
    )


def _display_width(text: str) -> int:
    width = 0
    for character in text:
        if unicodedata.combining(character):
            continue
        width += 2 if unicodedata.east_asian_width(character) in {"F", "W"} else 1
    return width


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    text = _safe_line(text)
    if _display_width(text) <= width:
        return text + (" " * (width - _display_width(text)))

    result: list[str] = []
    used = 0
    limit = max(0, width - 1)
    for character in text:
        character_width = (
            0
            if unicodedata.combining(character)
            else 2
            if unicodedata.east_asian_width(character) in {"F", "W"}
            else 1
        )
        if used + character_width > limit:
            break
        result.append(character)
        used += character_width
    return "".join(result) + "~" + (" " * max(0, width - used - 1))


def _read_key(stream: TextIO) -> str:
    descriptor = stream.fileno()
    character = os.read(descriptor, 1)
    if character in {b"\r", b"\n"}:
        return "enter"
    if character == b"\t":
        return "tab"
    if character in {b"\x08", b"\x7f"}:
        return "backspace"
    if character != b"\x1b":
        return character.decode("utf-8", errors="ignore").lower()

    selector = selectors.DefaultSelector()
    try:
        selector.register(descriptor, selectors.EVENT_READ)
        if not selector.select(0.04):
            return "escape"
        second = os.read(descriptor, 1)
        if second != b"[" or not selector.select(0.04):
            return "escape"
        third = os.read(descriptor, 1)
    finally:
        selector.close()
    return {
        b"A": "up",
        b"B": "down",
        b"C": "right",
        b"D": "left",
        b"Z": "backtab",
    }.get(third, "escape")


class SettingsScreen:
    def __init__(
        self,
        model: SettingsModel,
        path: Path,
        *,
        input_stream: TextIO = sys.stdin,
        output_stream: TextIO = sys.stdout,
    ):
        self.model = model
        self.path = path
        self.input = input_stream
        self.output = output_stream
        self.selected = 0
        self.offset = 0
        self.message = ""
        self.filter_text = ""
        self.filtering = False
        self._filter_before_edit = ""
        self._selected_before_filter = 0
        base_categories = {
            setting_category(definition.key)
            for definition in self.model.definitions
        }
        categories = [
            category
            for category, _ in _CATEGORY_RULES
            if category in base_categories
        ]
        if "Advanced" in base_categories:
            categories.append("Advanced")
        common_exists = any(
            definition.key in COMMON_SETTING_KEYS
            for definition in self.model.definitions
        )
        self.categories = (
            ([COMMON_CATEGORY] if common_exists else [])
            + [ALL_CATEGORY]
            + categories
        )
        self.category_index = 0
        self._ensure_selection()

    @property
    def category(self) -> str:
        return self.categories[self.category_index]

    def _category_indices(self) -> list[int]:
        if self.category == ALL_CATEGORY:
            return list(range(len(self.model.definitions)))
        if self.category == COMMON_CATEGORY:
            return [
                index
                for index, definition in enumerate(self.model.definitions)
                if definition.key in COMMON_SETTING_KEYS
            ]
        return [
            index
            for index, definition in enumerate(self.model.definitions)
            if setting_category(definition.key) == self.category
        ]

    def _matching_indices(self) -> list[int]:
        indices = self._category_indices()
        query = self.filter_text.strip().casefold()
        if not query:
            return indices
        exact_key_matches: list[int] = []
        leading_key_matches: list[int] = []
        other_key_matches: list[int] = []
        metadata_matches: list[int] = []
        for index in indices:
            definition = self.model.definitions[index]
            key = definition.key.casefold()
            if key == query:
                exact_key_matches.append(index)
                continue
            if key.startswith(query):
                leading_key_matches.append(index)
                continue
            if query in key:
                other_key_matches.append(index)
                continue
            metadata = " ".join(
                (
                    definition.description,
                    definition.value_type,
                    *definition.choices,
                )
            ).casefold()
            if query in metadata:
                metadata_matches.append(index)
        return (
            exact_key_matches
            + leading_key_matches
            + other_key_matches
            + metadata_matches
        )

    def _ensure_selection(self) -> None:
        indices = self._matching_indices()
        if not indices:
            self.selected = -1
        elif self.selected not in indices:
            self.selected = indices[0]
        self.offset = 0

    def _move(self, direction: int) -> None:
        indices = self._matching_indices()
        if not indices:
            return
        try:
            position = indices.index(self.selected)
        except ValueError:
            position = 0
        self.selected = indices[(position + direction) % len(indices)]

    def _change_category(self, direction: int) -> None:
        self.category_index = (
            self.category_index + direction
        ) % len(self.categories)
        self._ensure_selection()

    def _begin_filter(self) -> None:
        self.filtering = True
        self._filter_before_edit = self.filter_text
        self._selected_before_filter = self.selected

    def _filter_key(self, key: str) -> None:
        if key == "enter":
            self.filtering = False
            return
        if key == "escape":
            self.filter_text = self._filter_before_edit
            self.selected = self._selected_before_filter
            self.filtering = False
            self._ensure_selection()
            return
        if key == "backspace":
            self.filter_text = self.filter_text[:-1]
        elif len(key) == 1 and key.isprintable():
            self.filter_text += key
        else:
            return
        self._ensure_selection()

    def _render_frame(self, width: int, height: int) -> str:
        # Leave the terminal's final column unused. Writing into it can trigger
        # an implicit wrap before the explicit CRLF and consume an extra row.
        width = max(1, width - 1)
        height = max(6, height)
        controls = (
            [
                "Up/Down Move Enter Toggle Left/Right Choose Tab Category",
                "/ Filter X Clear S Save R Restore Esc Cancel/Exit",
            ]
            if width >= 72
            else [
                "Up/Down Move Enter Toggle",
                "Left/Right Choose Tab Category",
                "/ Filter X Clear S/R Save/Restore Esc",
            ]
        )
        visible_rows = max(1, height - len(controls) - 3)
        indices = self._matching_indices()
        if self.selected in indices:
            selected_position = indices.index(self.selected)
            if selected_position < self.offset:
                self.offset = selected_position
            elif selected_position >= self.offset + visible_rows:
                self.offset = selected_position - visible_rows + 1
        else:
            selected_position = -1
            self.offset = 0

        scope = "local" if self.model.local else "user"
        filter_label = (
            f"/{self.filter_text}{'_' if self.filtering else ''}"
            if self.filter_text or self.filtering
            else "-"
        )
        title = (
            f"[{self.category} {self.category_index + 1}/"
            f"{len(self.categories)}] Codex settings [{scope}] "
            f"({selected_position + 1 if selected_position >= 0 else 0}/"
            f"{len(indices)}) filter:{filter_label}  {self.path}"
        )
        show_type = width >= 60
        value_width = min(14 if width >= 80 else 11, max(5, width // 3))
        type_width = min(22, max(14, width // 5)) if show_type else 0
        key_width = width - 3 - value_width
        if show_type:
            key_width -= type_width + 1
        lines = [
            f"\x1b[1m{_fit(title, width)}\x1b[0m",
            (
                "  "
                + _fit("SETTING", key_width)
                + " "
                + _fit("VALUE", value_width)
                + ((" " + _fit("TYPE", type_width)) if show_type else "")
            ),
        ]
        end = min(len(indices), self.offset + visible_rows)
        for position in range(self.offset, end):
            index = indices[position]
            definition = self.model.definitions[index]
            selected = index == self.selected
            editable = self.model.editable(index)
            marker = ">" if selected else " "
            value = self.model.value(index)
            if value is MISSING:
                inherited = self.model.effective_value(index)
                display = (
                    f"~ {_format_value(inherited, value_width - 2)}"
                    if inherited is not MISSING
                    else "unset"
                )
            else:
                display = _format_value(value, value_width)
            row = (
                f"{marker} "
                f"{_fit(definition.key, key_width)} "
                f"{_fit(display, value_width)}"
                + (
                    f" {_fit(definition.value_type, type_width)}"
                    if show_type
                    else ""
                )
            )
            if selected:
                row = f"\x1b[7m{row}\x1b[0m"
            elif not editable:
                row = f"\x1b[2m{row}\x1b[0m"
            lines.append(row)

        if self.selected >= 0:
            detail = (
                self.message
                or self.model.definitions[self.selected].description
            )
        else:
            detail = self.message or "No settings match this category and filter."
        lines.extend(_fit(control, width) for control in controls)
        lines.append(_fit(detail, width))
        # Raw terminal mode disables the usual LF-to-CRLF output conversion.
        return "\r\n".join(lines)

    def _render(self) -> None:
        try:
            size = os.get_terminal_size(self.output.fileno())
            width, height = size.columns, size.lines
        except OSError:
            width, height = shutil.get_terminal_size((100, 24))
        self.output.write("\x1b[H\x1b[2J" + self._render_frame(width, height))
        self.output.flush()

    def run(self, save: Any, restore: Any) -> str:
        if not self.input.isatty() or not self.output.isatty():
            raise SettingsUiError("settings requires an interactive terminal")
        if not self.model.definitions:
            raise SettingsUiError("settings catalog is empty")

        descriptor = self.input.fileno()
        previous = termios.tcgetattr(descriptor)
        self.output.write("\x1b[?1049h\x1b[?25l")
        self.output.flush()
        try:
            tty.setraw(descriptor)
            while True:
                self._render()
                key = _read_key(self.input)
                self.message = ""
                if self.filtering:
                    self._filter_key(key)
                elif key == "up":
                    self._move(-1)
                elif key == "down":
                    self._move(1)
                elif key == "enter" and self.selected >= 0:
                    self.model.toggle(self.selected)
                elif key == "left" and self.selected >= 0:
                    self.model.cycle(self.selected, -1)
                elif key == "right" and self.selected >= 0:
                    self.model.cycle(self.selected, 1)
                elif key == "tab":
                    self._change_category(1)
                elif key == "backtab":
                    self._change_category(-1)
                elif key == "/":
                    self._begin_filter()
                elif key == "x":
                    self.filter_text = ""
                    self._ensure_selection()
                elif key == "s":
                    if not self.model.dirty():
                        self.message = "No changes to save."
                        continue
                    save(self.model.edits(self.model.draft))
                    self.model.saved()
                    self.message = "Saved."
                elif key == "r":
                    self.model.restore_draft()
                    edits = self.model.edits(self.model.original)
                    if edits:
                        restore(edits)
                        self.model.restored()
                        self.message = "Restored to values from when this screen opened."
                    else:
                        self.message = "Draft restored."
                elif key == "escape":
                    return "saved" if self.model.saved_once else "cancelled"
        finally:
            termios.tcsetattr(descriptor, termios.TCSADRAIN, previous)
            self.output.write("\x1b[?25h\x1b[?1049l")
            self.output.flush()


def _local_config_through_app_server(
    source: bytes | None,
    edits: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], bytes | None]:
    with tempfile.TemporaryDirectory(prefix="cxa-local-config-") as directory:
        temporary_home = Path(directory).resolve()
        temporary_config = temporary_home / "config.toml"
        if source is not None:
            atomic_write(temporary_config, source)
        with CodexAppServer(codex_home=temporary_home) as local_server:
            result = local_server.read_config(temporary_home)
            layers = config_layers(result)
            scoped_config, version = layer_for_path(layers, temporary_config)
            if edits:
                local_server.write_config(
                    temporary_config,
                    edits,
                    expected_version=version,
                )
                return scoped_config, temporary_config.read_bytes()
            return scoped_config, source


def run_settings_editor(
    definitions: list[SettingDefinition],
    path: Path,
    cwd: Path,
    *,
    local: bool,
) -> str:
    with CodexAppServer() as server:
        result = server.read_config(cwd)
        layers = config_layers(result)
        if local:
            if path.parent.is_symlink():
                raise SettingsUiError(
                    f"refusing symlinked local config directory: {path.parent}"
                )
            if path.is_symlink():
                raise SettingsUiError(f"refusing symlinked local config: {path}")
            local_snapshot = path.read_bytes() if path.is_file() else None
            scoped_config, _ = _local_config_through_app_server(
                local_snapshot,
                None,
            )
        else:
            scoped_config, version = layer_for_path(layers, path)
        try:
            definitions = add_runtime_choices(definitions, server.model_options())
        except CodexConfigError:
            pass
        definitions = [
            definition
            for definition in definitions
            if definition.kind in {"boolean", "enum"}
            and not definition.is_dynamic
            and definition.stage != "removed"
        ]
        model = SettingsModel(
            definitions,
            scoped_config,
            effective_from_layers(layers),
            local=local,
        )

        def write(edits: list[dict[str, Any]]) -> None:
            if local:
                nonlocal local_snapshot
                current = path.read_bytes() if path.is_file() else None
                if current != local_snapshot:
                    raise SettingsUiError(
                        f"local config changed while settings was open: {path}"
                    )
                _, updated = _local_config_through_app_server(
                    local_snapshot,
                    edits,
                )
                if updated is None:
                    raise SettingsUiError("Codex did not produce a local config")
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                atomic_write(path, updated, preserve_mode=True)
                local_snapshot = updated
                return

            nonlocal version
            server.write_config(path, edits, expected_version=version)
            refreshed = server.read_config(cwd)
            _, version = layer_for_path(config_layers(refreshed), path)

        screen = SettingsScreen(model, path)
        return screen.run(write, write)
