"""Codex config setting definitions and catalog updates."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from typing import Any, Iterable
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .store import atomic_write


CONFIG_SCHEMA_URL = "https://learn.chatgpt.com/docs/config-schema.json"
CATALOG_SCHEMA_VERSION = 1
MAX_SCHEMA_BYTES = 4 * 1024 * 1024

_BUNDLED_CATALOG = Path(__file__).with_name("settings_catalog.json")
_DYNAMIC_KEY_MARKERS = ("<", ">", "[", "]")
_PROJECT_IGNORED_ROOTS = {
    "apps_mcp_product_sku",
    "chatgpt_base_url",
    "experimental_realtime_ws_base_url",
    "model_provider",
    "model_providers",
    "notify",
    "openai_base_url",
    "otel",
    "profile",
    "profiles",
}


class CatalogError(RuntimeError):
    """Raised when the settings catalog cannot be loaded or refreshed."""


@dataclass(frozen=True)
class SettingDefinition:
    key: str
    value_type: str
    description: str
    kind: str
    choices: tuple[str, ...] = ()
    stage: str | None = None

    @property
    def is_dynamic(self) -> bool:
        return any(marker in self.key for marker in _DYNAMIC_KEY_MARKERS)

    @property
    def project_allowed(self) -> bool:
        return self.key.split(".", 1)[0] not in _PROJECT_IGNORED_ROOTS

    def editable(self, *, local: bool) -> bool:
        return (
            self.kind in {"boolean", "enum"}
            and not self.is_dynamic
            and self.stage != "removed"
            and (not local or self.project_allowed)
        )

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "SettingDefinition":
        key = value.get("key")
        value_type = value.get("value_type")
        description = value.get("description")
        kind = value.get("kind")
        choices = value.get("choices", [])
        stage = value.get("stage")
        if not all(isinstance(item, str) for item in (key, value_type, description, kind)):
            raise CatalogError("settings catalog contains an invalid definition")
        if not isinstance(choices, list) or not all(isinstance(item, str) for item in choices):
            raise CatalogError("settings catalog contains invalid choices")
        if stage is not None and not isinstance(stage, str):
            raise CatalogError("settings catalog contains an invalid feature stage")
        return cls(key, value_type, description, kind, tuple(choices), stage)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["choices"] = list(self.choices)
        return value


def _json_pointer(schema: dict[str, Any], reference: str) -> dict[str, Any]:
    if not reference.startswith("#/"):
        return {}
    value: Any = schema
    for encoded in reference[2:].split("/"):
        part = encoded.replace("~1", "/").replace("~0", "~")
        if not isinstance(value, dict) or part not in value:
            return {}
        value = value[part]
    return value if isinstance(value, dict) else {}


def _resolved_node(
    schema: dict[str, Any],
    node: Any,
    references: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    result: dict[str, Any] = {}
    reference = node.get("$ref")
    if isinstance(reference, str) and reference not in references:
        result.update(
            _resolved_node(
                schema,
                _json_pointer(schema, reference),
                references | {reference},
            )
        )
    all_of = node.get("allOf")
    if isinstance(all_of, list):
        for item in all_of:
            result.update(_resolved_node(schema, item, references))
    result.update(
        {
            key: value
            for key, value in node.items()
            if key not in {"$ref", "allOf"}
        }
    )
    return result


def _variants(schema: dict[str, Any], node: dict[str, Any]) -> list[dict[str, Any]]:
    resolved = _resolved_node(schema, node)
    options = resolved.get("anyOf") or resolved.get("oneOf")
    if not isinstance(options, list):
        return [resolved]
    return [_resolved_node(schema, option) for option in options]


def _single_type(schema: dict[str, Any], node: dict[str, Any]) -> str:
    resolved = _resolved_node(schema, node)
    enum = resolved.get("enum")
    if isinstance(enum, list) and enum:
        return " | ".join(str(value) for value in enum if value is not None)
    value_type = resolved.get("type")
    if isinstance(value_type, list):
        types = [str(value) for value in value_type if value != "null"]
        return " | ".join(types)
    if value_type == "array":
        item_type = _schema_type(schema, resolved.get("items"))
        return f"array<{item_type or 'value'}>"
    if value_type == "object" or isinstance(resolved.get("properties"), dict):
        return "table"
    return str(value_type) if isinstance(value_type, str) else "value"


def _schema_type(schema: dict[str, Any], node: Any) -> str:
    if not isinstance(node, dict):
        return "value"
    types: list[str] = []
    for variant in _variants(schema, node):
        value_type = _single_type(schema, variant)
        if value_type and value_type != "null" and value_type not in types:
            types.append(value_type)
    return " | ".join(types) or "value"


def _schema_kind(
    schema: dict[str, Any],
    node: dict[str, Any],
) -> tuple[str, tuple[str, ...]]:
    variants = _variants(schema, node)
    non_null = [
        variant
        for variant in variants
        if variant.get("type") != "null"
        and not (
            isinstance(variant.get("type"), list)
            and set(variant["type"]) == {"null"}
        )
    ]
    if non_null and all(
        _resolved_node(schema, variant).get("type") == "boolean"
        for variant in non_null
    ):
        return "boolean", ()

    choices: list[str] = []
    for variant in non_null:
        enum = _resolved_node(schema, variant).get("enum")
        if not isinstance(enum, list) or not enum:
            return "readonly", ()
        for value in enum:
            if value is None or not isinstance(value, (str, int, float)):
                continue
            rendered = str(value)
            if rendered not in choices:
                choices.append(rendered)
    if choices:
        return "enum", tuple(choices)
    return "readonly", ()


def parse_config_schema(document: str) -> list[SettingDefinition]:
    """Flatten the official config.toml JSON Schema into table rows."""

    try:
        schema = json.loads(document)
    except json.JSONDecodeError as exc:
        raise CatalogError("official config schema is invalid JSON") from exc
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        raise CatalogError("official config schema has no properties")

    definitions: list[SettingDefinition] = []
    seen: set[str] = set()

    def visit(key: str, node: Any, depth: int) -> None:
        if depth > 8 or key in seen or not isinstance(node, dict):
            return
        resolved = _resolved_node(schema, node)
        value_type = _schema_type(schema, resolved)
        kind, choices = _schema_kind(schema, resolved)
        description = resolved.get("description")
        definitions.append(
            SettingDefinition(
                key=key,
                value_type=value_type,
                description=description if isinstance(description, str) else "",
                kind=kind,
                choices=choices,
            )
        )
        seen.add(key)

        # Profiles layer the same config shape from separate files. Expanding that
        # recursive schema would duplicate the entire table for a placeholder name.
        if key == "profiles.<name>":
            return

        object_variants = [
            variant
            for variant in _variants(schema, resolved)
            if variant.get("type") == "object"
            or isinstance(variant.get("properties"), dict)
        ]
        for variant in object_variants:
            properties = variant.get("properties")
            if isinstance(properties, dict):
                for name, child in properties.items():
                    visit(f"{key}.{name}", child, depth + 1)
            additional = variant.get("additionalProperties")
            if isinstance(additional, dict):
                visit(f"{key}.<name>", additional, depth + 1)

        if resolved.get("type") == "array" and isinstance(resolved.get("items"), dict):
            item = _resolved_node(schema, resolved["items"])
            if item.get("type") == "object" or isinstance(item.get("properties"), dict):
                visit(f"{key}[]", item, depth + 1)

    for name, node in schema["properties"].items():
        visit(name, node, 0)

    if len(definitions) < 50:
        raise CatalogError(
            f"official config schema yielded only {len(definitions)} settings"
        )
    return definitions


def parse_feature_list(output: str) -> list[SettingDefinition]:
    """Turn `codex features list` output into editable feature definitions."""

    stages = "under development|stable|experimental|deprecated|removed"
    pattern = re.compile(
        rf"^(?P<name>[A-Za-z0-9_]+)\s+(?P<stage>{stages})\s+(?:true|false)$"
    )
    result: list[SettingDefinition] = []
    for line in output.splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        stage = match.group("stage")
        name = match.group("name")
        result.append(
            SettingDefinition(
                key=f"features.{name}",
                value_type="boolean",
                description=f"Codex feature flag ({stage}).",
                kind="boolean",
                stage=stage,
            )
        )
    return result


def merge_definitions(
    documented: Iterable[SettingDefinition],
    features: Iterable[SettingDefinition],
) -> list[SettingDefinition]:
    result = list(documented)
    positions = {definition.key: index for index, definition in enumerate(result)}
    for feature in features:
        index = positions.get(feature.key)
        if index is None:
            positions[feature.key] = len(result)
            result.append(feature)
            continue
        existing = result[index]
        result[index] = SettingDefinition(
            key=existing.key,
            value_type=existing.value_type,
            description=existing.description or feature.description,
            kind=existing.kind,
            choices=existing.choices,
            stage=feature.stage,
        )
    return result


def _codex_output(arguments: list[str]) -> str:
    try:
        result = subprocess.run(
            ["codex", *arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise CatalogError("Codex CLI is unavailable") from exc
    if result.returncode != 0:
        message = result.stderr.strip() or f"exit status {result.returncode}"
        raise CatalogError(f"`codex {' '.join(arguments)}` failed: {message}")
    return result.stdout


def _download_schema() -> str:
    request = Request(
        CONFIG_SCHEMA_URL,
        headers={"Accept": "application/json", "User-Agent": "cxa/0.2"},
    )
    try:
        with urlopen(request, timeout=20) as response:
            host = urlparse(response.geturl()).hostname
            if host not in {"learn.chatgpt.com", "developers.openai.com"}:
                raise CatalogError(f"config schema redirected to unexpected host: {host}")
            data = response.read(MAX_SCHEMA_BYTES + 1)
    except CatalogError:
        raise
    except OSError as exc:
        raise CatalogError(f"cannot download official config schema: {exc}") from exc
    if len(data) > MAX_SCHEMA_BYTES:
        raise CatalogError("official config schema is unexpectedly large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogError("official config schema is not UTF-8") from exc


def build_catalog(document: str, feature_output: str, codex_version: str) -> dict[str, Any]:
    definitions = merge_definitions(
        parse_config_schema(document),
        parse_feature_list(feature_output),
    )
    return {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "source": CONFIG_SCHEMA_URL,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "codex_version": codex_version.strip(),
        "settings": [definition.to_dict() for definition in definitions],
    }


def refresh_catalog(path: Path) -> dict[str, Any]:
    catalog = build_catalog(
        _download_schema(),
        _codex_output(["features", "list"]),
        _codex_output(["--version"]),
    )
    encoded = json.dumps(
        catalog,
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8") + b"\n"
    atomic_write(path, encoded)
    return catalog


def _read_catalog(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError) as exc:
        raise CatalogError(f"settings catalog is unreadable: {path}") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != CATALOG_SCHEMA_VERSION
        or not isinstance(value.get("settings"), list)
    ):
        raise CatalogError(f"settings catalog has an unsupported format: {path}")
    return value


def load_catalog(cache_path: Path) -> tuple[list[SettingDefinition], dict[str, Any]]:
    candidates = [cache_path, _BUNDLED_CATALOG]
    errors: list[CatalogError] = []
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            catalog = _read_catalog(path)
            settings = [
                SettingDefinition.from_dict(item)
                for item in catalog["settings"]
                if isinstance(item, dict)
            ]
            if settings:
                return settings, catalog
        except CatalogError as exc:
            errors.append(exc)
    if errors:
        raise errors[-1]
    raise CatalogError("no settings catalog is available; run `cxa settings --update`")
