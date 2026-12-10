"""Small local client for Codex app-server config operations."""

from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import subprocess
from typing import Any


class CodexConfigError(RuntimeError):
    """Raised when Codex cannot read or write configuration."""


class CodexAppServer:
    """A synchronous JSONL client for a short-lived local app-server process."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        codex_home: Path | None = None,
    ):
        self.timeout = timeout
        self.codex_home = codex_home
        self.process: subprocess.Popen[str] | None = None
        self.next_id = 1

    def __enter__(self) -> "CodexAppServer":
        environment = os.environ.copy()
        if self.codex_home is not None:
            environment["CODEX_HOME"] = str(self.codex_home)
        try:
            self.process = subprocess.Popen(
                ["codex", "app-server", "--listen", "stdio://"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                env=environment,
            )
        except FileNotFoundError as exc:
            raise CodexConfigError("Codex CLI is unavailable") from exc
        self._request(
            "initialize",
            {
                "clientInfo": {
                    "name": "cxa",
                    "title": "cxa",
                    "version": "0.2.0",
                },
                "capabilities": {"experimentalApi": True},
            },
            request_id=0,
        )
        self._send({"method": "initialized", "params": {}})
        return self

    def __exit__(self, *_: object) -> None:
        process = self.process
        self.process = None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def _send(self, message: dict[str, Any]) -> None:
        process = self.process
        if process is None or process.stdin is None:
            raise CodexConfigError("Codex app-server is not running")
        try:
            process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise CodexConfigError("Codex app-server closed unexpectedly") from exc

    def _read_message(self) -> dict[str, Any]:
        process = self.process
        if process is None or process.stdout is None:
            raise CodexConfigError("Codex app-server is not running")
        selector = selectors.DefaultSelector()
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            if not selector.select(self.timeout):
                raise CodexConfigError("Codex app-server did not respond in time")
            line = process.stdout.readline()
        finally:
            selector.close()
        if not line:
            raise CodexConfigError("Codex app-server closed unexpectedly")
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CodexConfigError("Codex app-server returned invalid JSON") from exc
        if not isinstance(message, dict):
            raise CodexConfigError("Codex app-server returned an invalid message")
        return message

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        request_id: int | None = None,
    ) -> dict[str, Any]:
        if request_id is None:
            request_id = self.next_id
            self.next_id += 1
        self._send({"method": method, "id": request_id, "params": params})
        while True:
            message = self._read_message()
            if message.get("id") != request_id:
                continue
            error = message.get("error")
            if isinstance(error, dict):
                detail = error.get("message") or json.dumps(error, ensure_ascii=False)
                raise CodexConfigError(f"Codex config request failed: {detail}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise CodexConfigError("Codex app-server returned no result")
            return result

    def read_config(self, cwd: Path) -> dict[str, Any]:
        return self._request(
            "config/read",
            {"cwd": str(cwd), "includeLayers": True},
        )

    def write_config(
        self,
        path: Path,
        edits: list[dict[str, Any]],
        *,
        expected_version: str | None,
    ) -> None:
        if not edits:
            return
        params: dict[str, Any] = {
            "filePath": str(path),
            "edits": edits,
            "reloadUserConfig": True,
        }
        if expected_version is not None:
            params["expectedVersion"] = expected_version
        self._request("config/batchWrite", params)

    def model_options(self) -> dict[str, list[str]]:
        result = self._request(
            "model/list",
            {"limit": 100, "includeHidden": False},
        )
        data = result.get("data")
        if not isinstance(data, list):
            return {"models": [], "efforts": [], "service_tiers": []}
        models: list[str] = []
        efforts: list[str] = []
        service_tiers: list[str] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            model = item.get("model") or item.get("id")
            if isinstance(model, str) and model and model not in models:
                models.append(model)
            supported = item.get("supportedReasoningEfforts")
            if isinstance(supported, list):
                for effort_item in supported:
                    if not isinstance(effort_item, dict):
                        continue
                    effort = effort_item.get("reasoningEffort")
                    if isinstance(effort, str) and effort and effort not in efforts:
                        efforts.append(effort)
            tiers = item.get("serviceTiers")
            if isinstance(tiers, list):
                for tier_item in tiers:
                    if not isinstance(tier_item, dict):
                        continue
                    tier = tier_item.get("id")
                    if isinstance(tier, str) and tier and tier not in service_tiers:
                        service_tiers.append(tier)
        return {
            "models": models,
            "efforts": efforts,
            "service_tiers": service_tiers,
        }

    def list_models(self) -> list[str]:
        return self.model_options()["models"]


def nested_value(config: Any, key: str, missing: Any) -> Any:
    current = config
    for part in key.split("."):
        if not isinstance(current, dict) or part not in current:
            return missing
        current = current[part]
    return current


def merge_config(base: dict[str, Any], overlay: Any) -> dict[str, Any]:
    if not isinstance(overlay, dict):
        return base
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge_config(base[key], value)
        elif isinstance(value, dict):
            base[key] = merge_config({}, value)
        else:
            base[key] = value
    return base


def config_layers(result: dict[str, Any]) -> list[dict[str, Any]]:
    layers = result.get("layers")
    if not isinstance(layers, list):
        return []
    return [layer for layer in layers if isinstance(layer, dict)]


def effective_from_layers(layers: list[dict[str, Any]]) -> dict[str, Any]:
    effective: dict[str, Any] = {}
    for layer in layers:
        merge_config(effective, layer.get("config"))
    return effective


def layer_for_path(
    layers: list[dict[str, Any]],
    path: Path,
) -> tuple[dict[str, Any], str | None]:
    resolved = path.resolve()
    for layer in layers:
        name = layer.get("name")
        if not isinstance(name, dict):
            continue
        source_path: Path | None = None
        if isinstance(name.get("file"), str):
            source_path = Path(name["file"])
        elif isinstance(name.get("dotCodexFolder"), str):
            source_path = Path(name["dotCodexFolder"]) / "config.toml"
        if source_path is not None and source_path.resolve() == resolved:
            config = layer.get("config")
            version = layer.get("version")
            return (
                config if isinstance(config, dict) else {},
                version if isinstance(version, str) else None,
            )
    return {}, None


def project_root(cwd: Path) -> Path:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return cwd.resolve()
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip()).resolve()
    return cwd.resolve()
