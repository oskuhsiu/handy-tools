"""Private, atomic storage for Codex auth snapshots."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Iterator

from .auth import AuthInfo, read_auth


SCHEMA_VERSION = 1


class StoreError(RuntimeError):
    """Raised when cxa state cannot be read or safely changed."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        try:
            os.fsync(descriptor)
        except OSError:
            pass
    finally:
        os.close(descriptor)


def atomic_write(path: Path, data: bytes, mode: int = 0o600, preserve_mode: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise StoreError(f"refusing to replace symlink: {path}")
    if preserve_mode and path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)

    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, mode)
        _fsync_directory(path.parent)
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
        temp_path.unlink(missing_ok=True)
        raise


class Store:
    def __init__(self, codex_home: Path):
        self.codex_home = codex_home
        self.live_auth = codex_home / "auth.json"
        self.state_dir = codex_home / ".cxa"
        self.accounts_dir = self.state_dir / "accounts"
        self.registry_path = self.state_dir / "registry.json"
        self.lock_path = self.state_dir / "lock"

    def ensure_private_dirs(self) -> None:
        if self.state_dir.is_symlink():
            raise StoreError(f"refusing symlinked state directory: {self.state_dir}")
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.accounts_dir.is_symlink():
            raise StoreError(f"refusing symlinked accounts directory: {self.accounts_dir}")
        self.accounts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.state_dir, 0o700)
        os.chmod(self.accounts_dir, 0o700)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.ensure_private_dirs()
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.lock_path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    @staticmethod
    def empty_registry() -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "active_account_key": None,
            "active_since": None,
            "accounts": {},
        }

    def load_registry(self) -> dict[str, Any]:
        if not self.registry_path.exists():
            return self.empty_registry()
        if self.registry_path.is_symlink():
            raise StoreError(f"refusing symlinked registry: {self.registry_path}")
        try:
            registry = json.loads(self.registry_path.read_bytes())
        except (OSError, json.JSONDecodeError) as exc:
            raise StoreError("registry.json is unreadable or invalid") from exc
        if not isinstance(registry, dict):
            raise StoreError("registry.json must contain an object")
        if registry.get("schema_version") != SCHEMA_VERSION:
            raise StoreError("unsupported registry schema version")
        if not isinstance(registry.get("accounts"), dict):
            raise StoreError("registry accounts must be an object")
        return registry

    def save_registry(self, registry: dict[str, Any]) -> None:
        registry["schema_version"] = SCHEMA_VERSION
        encoded = json.dumps(
            registry,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        atomic_write(self.registry_path, encoded)

    def snapshot_path(self, storage_id: str) -> Path:
        if not storage_id or any(character not in "0123456789abcdef" for character in storage_id):
            raise StoreError("invalid account storage id")
        return self.accounts_dir / f"{storage_id}.auth.json"

    def write_snapshot(self, info: AuthInfo, data: bytes) -> Path:
        self.ensure_private_dirs()
        path = self.snapshot_path(info.storage_id)
        atomic_write(path, data)
        return path

    def read_snapshot(self, record: dict[str, Any]) -> tuple[AuthInfo, bytes]:
        storage_id = record.get("storage_id")
        if not isinstance(storage_id, str):
            raise StoreError("account record is missing storage id")
        path = self.snapshot_path(storage_id)
        info, data = read_auth(path)
        if info.account_key != record.get("account_key"):
            raise StoreError("account snapshot identity does not match registry")
        return info, data

    def upsert_record(
        self,
        registry: dict[str, Any],
        info: AuthInfo,
        *,
        alias: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        accounts = registry["accounts"]
        existing = accounts.get(info.account_key)
        now = utc_now()
        record: dict[str, Any] = {
            "account_key": info.account_key,
            "storage_id": info.storage_id,
            "email": info.email,
            "account_id": info.account_id,
            "user_id": info.user_id,
            "plan": info.plan,
            "alias": "",
            "created_at": now,
            "updated_at": now,
            "last_used_at": None,
            "usage": None,
            "last_usage_at": None,
        }
        if isinstance(existing, dict):
            record.update(existing)
            record.update(
                {
                    "account_key": info.account_key,
                    "storage_id": info.storage_id,
                    "email": info.email,
                    "account_id": info.account_id,
                    "user_id": info.user_id,
                    "plan": info.plan or existing.get("plan"),
                    "updated_at": now,
                }
            )
        if alias is not None:
            record["alias"] = alias
        if usage is not None:
            record["usage"] = usage
            record["last_usage_at"] = usage.get("observed_at") or now
        accounts[info.account_key] = record
        return record
