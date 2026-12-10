"""Command-line interface for cxa."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

from . import __version__
from .auth import AuthError, AuthInfo, read_auth
from .codex_config import CodexConfigError, project_root
from .processes import ProcessManagerError, close_codex_processes, list_codex_processes
from .settings_catalog import CatalogError, load_catalog, refresh_catalog
from .settings_tui import SettingsUiError, run_settings_editor
from .store import Store, StoreError, atomic_write, utc_now
from .usage import (
    FIVE_HOUR_WINDOW_MINUTES,
    WEEKLY_WINDOW_MINUTES,
    UsageError,
    fetch_remote_usage,
    merge_usage,
    scan_local_usage,
)


class CliError(RuntimeError):
    """A safe, user-facing command error."""


def resolve_codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    path = Path(configured).expanduser() if configured else Path.home() / ".codex"
    path = path.resolve()
    if not path.is_dir():
        raise CliError(f"CODEX_HOME does not exist: {path}")
    return path


def _records(registry: dict[str, Any]) -> list[dict[str, Any]]:
    records = [record for record in registry["accounts"].values() if isinstance(record, dict)]
    return sorted(
        records,
        key=lambda record: (
            str(record.get("alias") or "").lower(),
            str(record.get("email") or "").lower(),
            str(record.get("account_id") or ""),
        ),
    )


def _identity(record: dict[str, Any]) -> str:
    alias = record.get("alias")
    email = record.get("email") or "unknown"
    if alias:
        return f"{alias} ({email})"
    return str(email)


def resolve_selector(registry: dict[str, Any], selector: str) -> dict[str, Any]:
    records = _records(registry)
    if selector.isdigit():
        index = int(selector)
        if 1 <= index <= len(records):
            return records[index - 1]
        raise CliError(f"account row does not exist: {selector}")

    folded = selector.casefold()
    alias_matches = [
        record for record in records
        if str(record.get("alias") or "").casefold() == folded
    ]
    if len(alias_matches) == 1:
        return alias_matches[0]
    if len(alias_matches) > 1:
        raise CliError(f"alias is ambiguous: {selector}")

    email_matches = [
        record for record in records
        if str(record.get("email") or "").casefold() == folded
    ]
    if len(email_matches) == 1:
        return email_matches[0]
    if len(email_matches) > 1:
        candidates = ", ".join(str(record.get("storage_id"))[:8] for record in email_matches)
        raise CliError(f"email matches multiple workspaces; use an alias or id: {candidates}")

    id_matches = [
        record for record in records
        if str(record.get("storage_id") or "").startswith(selector)
        or str(record.get("account_key") or "").startswith(selector)
    ]
    if len(id_matches) == 1:
        return id_matches[0]
    if len(id_matches) > 1:
        raise CliError(f"account id prefix is ambiguous: {selector}")
    raise CliError(f"account not found: {selector}")


def validate_alias(registry: dict[str, Any], alias: str, account_key: str | None = None) -> str:
    alias = alias.strip()
    if not alias:
        raise CliError("alias cannot be empty")
    if alias.isdigit():
        raise CliError("alias cannot contain only digits")
    if len(alias) > 64:
        raise CliError("alias cannot exceed 64 characters")
    folded = alias.casefold()
    for record in _records(registry):
        if record.get("account_key") == account_key:
            continue
        if str(record.get("alias") or "").casefold() == folded:
            raise CliError(f"alias is already used by {_identity(record)}")
    return alias


def _cache_current_usage(store: Store, registry: dict[str, Any], info: AuthInfo) -> dict[str, Any] | None:
    usage = scan_local_usage(store.codex_home)
    if usage is not None and _usage_belongs_to_active_account(registry, info.account_key, usage):
        existing = registry["accounts"].get(info.account_key)
        cached = existing.get("usage") if isinstance(existing, dict) else None
        merged = merge_usage(cached, usage)
        store.upsert_record(registry, info, usage=merged)
        return merged
    return None


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _usage_belongs_to_active_account(
    registry: dict[str, Any],
    account_key: str,
    usage: dict[str, Any],
) -> bool:
    if registry.get("active_account_key") != account_key:
        return False
    active_since = _parse_time(registry.get("active_since"))
    observed_at = _parse_time(usage.get("observed_at"))
    return active_since is not None and observed_at is not None and observed_at >= active_since


def _can_seed_pre_activation_usage(registry: dict[str, Any], account_key: str) -> bool:
    accounts = registry["accounts"]
    if not accounts:
        return True
    if len(accounts) != 1 or registry.get("active_account_key") != account_key:
        return False
    record = accounts.get(account_key)
    return isinstance(record, dict) and record.get("usage") is None


def _merge_live_local_usage(
    store: Store,
    registry: dict[str, Any],
    live: AuthInfo | None,
) -> bool:
    if live is None or live.account_key not in registry["accounts"]:
        return False
    local_usage = scan_local_usage(store.codex_home)
    if local_usage is None or not (
        _can_seed_pre_activation_usage(registry, live.account_key)
        or _usage_belongs_to_active_account(registry, live.account_key, local_usage)
    ):
        return False
    record = registry["accounts"][live.account_key]
    merged = merge_usage(record.get("usage"), local_usage) or local_usage
    if merged == record.get("usage"):
        return False
    record["usage"] = merged
    record["last_usage_at"] = merged.get("observed_at") or utc_now()
    return True


def command_add(args: argparse.Namespace, store: Store) -> int:
    with store.locked():
        info, data = read_auth(store.live_auth)
        registry = store.load_registry()
        alias = validate_alias(registry, args.alias, info.account_key) if args.alias else None
        usage = scan_local_usage(store.codex_home)
        if (
            usage is not None
            and not _can_seed_pre_activation_usage(registry, info.account_key)
            and not _usage_belongs_to_active_account(registry, info.account_key, usage)
        ):
            usage = None
        existing = registry["accounts"].get(info.account_key)
        if usage is not None and isinstance(existing, dict):
            usage = merge_usage(existing.get("usage"), usage)
        store.write_snapshot(info, data)
        record = store.upsert_record(registry, info, alias=alias, usage=usage)
        if registry.get("active_account_key") != info.account_key:
            registry["active_since"] = utc_now()
        registry["active_account_key"] = info.account_key
        record["last_used_at"] = utc_now()
        store.save_registry(registry)
    action = "Updated" if args._existed else "Added"
    print(f"{action} {_identity(record)} [{info.storage_id[:8]}]")
    return 0


def _live_identity(store: Store) -> AuthInfo | None:
    try:
        info, _ = read_auth(store.live_auth)
        return info
    except AuthError:
        return None


def _remaining(window: Any) -> str:
    if not isinstance(window, dict):
        return "unknown"
    used = window.get("used_percent")
    if not isinstance(used, (int, float)):
        return "unknown"
    return f"{max(0.0, 100.0 - float(used)):.0f}%"


def _usage_window(usage: Any, window_minutes: int) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    for name in ("primary", "secondary"):
        window = usage.get(name)
        if isinstance(window, dict) and window.get("window_minutes") == window_minutes:
            return window
    return None


def _reset_time(window: Any) -> str:
    if not isinstance(window, dict):
        return "unknown"
    resets_at = window.get("resets_at")
    if not isinstance(resets_at, (int, float)):
        return "unknown"
    return datetime.fromtimestamp(resets_at, timezone.utc).astimezone().strftime("%m-%d %H:%M")


def _usage_time(usage: Any, fallback: Any) -> str:
    if isinstance(usage, dict):
        observed = usage.get("observed_at")
        if isinstance(observed, str):
            return observed[:16].replace("T", " ")
    if isinstance(fallback, str):
        return fallback[:16].replace("T", " ")
    return "-"


def _print_table(
    registry: dict[str, Any],
    active_key: str | None,
    overlays: dict[str, dict[str, Any]] | None = None,
    errors: dict[str, str] | None = None,
) -> None:
    overlays = overlays or {}
    errors = errors or {}
    rows: list[list[str]] = []
    for index, record in enumerate(_records(registry), 1):
        key = str(record.get("account_key") or "")
        usage = overlays.get(key, record.get("usage"))
        plan = record.get("plan") or "-"
        if isinstance(usage, dict) and usage.get("plan_type"):
            plan = str(usage["plan_type"]).replace("_", " ").title()
        status = errors.get(key)
        five_hour = _usage_window(usage, FIVE_HOUR_WINDOW_MINUTES)
        weekly = _usage_window(usage, WEEKLY_WINDOW_MINUTES)
        rows.append(
            [
                str(index),
                "*" if key == active_key else "",
                str(record.get("alias") or "-"),
                str(record.get("email") or "-"),
                str(plan),
                _remaining(five_hour),
                status or _remaining(weekly),
                _reset_time(weekly),
                _usage_time(usage, record.get("last_usage_at")),
                str(record.get("storage_id") or "")[:8],
            ]
        )
    if not rows:
        print("No cached accounts. Run `cxa add` after `codex login`.")
        return
    headers = ["#", "", "ALIAS", "EMAIL", "PLAN", "5H", "WEEK", "RESET", "USAGE AT", "ID"]
    widths = [
        max(len(headers[column]), *(len(row[column]) for row in rows))
        for column in range(len(headers))
    ]
    print("  ".join(headers[column].ljust(widths[column]) for column in range(len(headers))))
    for row in rows:
        print("  ".join(row[column].ljust(widths[column]) for column in range(len(headers))))


def command_list(args: argparse.Namespace, store: Store) -> int:
    errors: dict[str, str] = {}
    if not args.refresh:
        registry = store.load_registry()
        live = _live_identity(store)
        changed = _merge_live_local_usage(store, registry, live)
        if changed:
            try:
                with store.locked():
                    writable_registry = store.load_registry()
                    if _merge_live_local_usage(store, writable_registry, live):
                        store.save_registry(writable_registry)
                    registry = writable_registry
            except PermissionError:
                pass
        active_key = live.account_key if live else registry.get("active_account_key")
        _print_table(registry, active_key)
        return 0

    print(
        "Refreshing through the undocumented ChatGPT usage endpoint...",
        file=sys.stderr,
    )
    with store.locked():
        registry = store.load_registry()
        live = _live_identity(store)
        changed = _merge_live_local_usage(store, registry, live)
        for record in _records(registry):
            key = str(record.get("account_key") or "")
            try:
                info, _ = store.read_snapshot(record)
                usage = fetch_remote_usage(store.snapshot_path(info.storage_id))
                merged = merge_usage(record.get("usage"), usage)
                record["usage"] = merged
                record["last_usage_at"] = (
                    merged.get("observed_at") if merged is not None else None
                ) or utc_now()
                changed = True
            except (AuthError, StoreError, UsageError) as exc:
                errors[key] = str(exc)
        if changed:
            store.save_registry(registry)
        active_key = live.account_key if live else registry.get("active_account_key")

    _print_table(registry, active_key, errors=errors)
    return 0


def command_switch(args: argparse.Namespace, store: Store) -> int:
    preview_registry = store.load_registry()
    preview_target = resolve_selector(preview_registry, args.selector)
    current_info, _ = read_auth(store.live_auth)
    if current_info.account_key not in preview_registry["accounts"]:
        raise CliError(
            f"current account {current_info.email} is not cached; run `cxa add` before switching"
        )
    clients_closed = _close_running_codex_clients(_identity(preview_target))

    with store.locked():
        registry = store.load_registry()
        target = resolve_selector(registry, args.selector)
        current_info, current_data = read_auth(store.live_auth)
        current = registry["accounts"].get(current_info.account_key)
        if not isinstance(current, dict):
            raise CliError(
                f"current account {current_info.email} is not cached; run `cxa add` before switching"
            )

        store.write_snapshot(current_info, current_data)
        _cache_current_usage(store, registry, current_info)
        target_info, target_data = store.read_snapshot(target)
        if target_info.account_key == current_info.account_key:
            store.save_registry(registry)
            print(f"Already using {_identity(target)}")
            _print_restart_guidance(clients_closed)
            return 0

        atomic_write(store.live_auth, target_data, preserve_mode=True)
        registry["active_account_key"] = target_info.account_key
        registry["active_since"] = utc_now()
        target["last_used_at"] = utc_now()
        store.save_registry(registry)
    print(f"Switched to {_identity(target)}")
    _print_restart_guidance(clients_closed)
    return 0


def _close_running_codex_clients(target: str) -> bool:
    try:
        processes = list_codex_processes()
    except ProcessManagerError as exc:
        raise CliError(f"cannot check for running Codex clients: {exc}") from exc
    if not processes:
        return False

    print(
        "Running Codex clients may still use or refresh the current credentials. "
        "Closing a Codex CLI process may interrupt active work:",
        file=sys.stderr,
    )
    for process in processes:
        print(
            f"  {process.display_name}: {process.name} (PID {process.pid})",
            file=sys.stderr,
        )
    if not sys.stdin.isatty():
        raise CliError(
            "close the listed Codex clients manually, then rerun `cxa switch` "
            "from an interactive terminal"
        )

    try:
        answer = input(f"Close them and switch to {target}? [y/N] ")
    except EOFError as exc:
        raise CliError("switch cancelled because confirmation input ended") from exc
    if answer.strip().lower() not in {"y", "yes"}:
        raise CliError("switch cancelled; no Codex clients were closed")

    try:
        closed_count = close_codex_processes(processes)
    except ProcessManagerError as exc:
        raise CliError(f"could not close Codex clients: {exc}") from exc
    if closed_count:
        print(f"Closed {closed_count} running Codex process(es).")
    else:
        print("The detected Codex processes had already exited.")
    return closed_count > 0


def _print_restart_guidance(clients_closed: bool) -> None:
    if clients_closed:
        print("Reopen Codex clients to load this account.")
        return
    print(
        "Restart all Codex clients (CLI, desktop app, and IDE extension) before "
        "using this account; running clients may keep or refresh old credentials."
    )


def _remove_keys(
    store: Store,
    registry: dict[str, Any],
    keys: list[str],
) -> list[dict[str, Any]]:
    removed: list[dict[str, Any]] = []
    for key in keys:
        record = registry["accounts"].pop(key, None)
        if isinstance(record, dict):
            removed.append(record)
    snapshot_paths: list[Path] = []
    for record in removed:
        storage_id = record.get("storage_id")
        if not isinstance(storage_id, str):
            continue
        path = store.snapshot_path(storage_id)
        if path.is_symlink():
            raise StoreError(f"refusing symlinked snapshot: {path}")
        snapshot_paths.append(path)
    if registry.get("active_account_key") in keys:
        registry["active_account_key"] = None
        registry["active_since"] = None
    store.save_registry(registry)
    for path in snapshot_paths:
        path.unlink(missing_ok=True)
    return removed


def _confirm_clear(args: argparse.Namespace) -> None:
    if args.yes:
        return
    if not sys.stdin.isatty():
        raise CliError("refusing to clear accounts without --yes in a non-interactive shell")
    answer = input("Remove every cached cxa account? Live auth and sessions stay untouched. [y/N] ")
    if answer.strip().lower() not in {"y", "yes"}:
        raise CliError("clear cancelled")


def command_remove(args: argparse.Namespace, store: Store) -> int:
    with store.locked():
        registry = store.load_registry()
        if args.all:
            if args.selector:
                raise CliError("remove cannot combine a selector with --all")
            _confirm_clear(args)
            keys = list(registry["accounts"])
        else:
            if not args.selector:
                raise CliError("remove requires a selector or --all")
            keys = [str(resolve_selector(registry, args.selector)["account_key"])]
        removed = _remove_keys(store, registry, keys)
    if not removed:
        print("No cached accounts were removed.")
    else:
        print("Removed " + ", ".join(_identity(record) for record in removed))
    return 0


def command_alias(args: argparse.Namespace, store: Store) -> int:
    with store.locked():
        registry = store.load_registry()
        record = resolve_selector(registry, args.selector)
        if args.clear:
            if args.name is not None:
                raise CliError("alias cannot combine a name with --clear")
            record["alias"] = ""
        else:
            if args.name is None:
                raise CliError("alias requires a name or --clear")
            record["alias"] = validate_alias(
                registry,
                args.name,
                str(record.get("account_key")),
            )
        record["updated_at"] = utc_now()
        store.save_registry(registry)
    print(f"Alias updated: {_identity(record)}")
    return 0


def _manifest_aliases(source: Path) -> dict[str, str]:
    manifest_path = source / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return {}
    try:
        manifest = json.loads(manifest_path.read_bytes())
    except (OSError, json.JSONDecodeError):
        return {}
    accounts = manifest.get("accounts") if isinstance(manifest, dict) else None
    if not isinstance(accounts, list):
        return {}
    aliases: dict[str, str] = {}
    for item in accounts:
        if not isinstance(item, dict):
            continue
        filename = item.get("file")
        alias = item.get("alias")
        if isinstance(filename, str) and isinstance(alias, str):
            aliases[filename] = alias
    return aliases


def command_import(args: argparse.Namespace, store: Store) -> int:
    source = Path(args.source).expanduser()
    if not source.is_absolute():
        source = Path.cwd() / source
    if source.is_symlink():
        raise CliError(f"refusing symlinked import source: {source}")
    if source.is_dir():
        paths = sorted(source.glob("*.json"))
        paths = [path for path in paths if path.name != "manifest.json"]
        aliases = _manifest_aliases(source)
        if args.alias:
            raise CliError("--alias can only be used when importing one file")
    elif source.is_file():
        paths = [source]
        aliases = {source.name: args.alias} if args.alias else {}
    else:
        raise CliError(f"import source does not exist: {source}")
    if not paths:
        raise CliError("no JSON auth files found")

    parsed: list[tuple[Path, AuthInfo, bytes, str | None]] = []
    for path in paths:
        info, data = read_auth(path)
        parsed.append((path, info, data, aliases.get(path.name)))

    with store.locked():
        registry = store.load_registry()
        for _, info, data, alias in parsed:
            normalized_alias = validate_alias(registry, alias, info.account_key) if alias else None
            store.write_snapshot(info, data)
            store.upsert_record(registry, info, alias=normalized_alias)
        store.save_registry(registry)
    print(f"Imported {len(parsed)} account(s).")
    return 0


def _ensure_export_dir(path: Path) -> None:
    if path.is_symlink():
        raise CliError(f"refusing symlinked export directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    if (path / "manifest.json").exists() or any(path.glob("*.auth.json")):
        raise CliError("export directory already contains a cxa export")


def command_export(args: argparse.Namespace, store: Store) -> int:
    destination = Path(args.destination).expanduser()
    if not destination.is_absolute():
        destination = Path.cwd() / destination
    _ensure_export_dir(destination)
    registry = store.load_registry()
    records = [resolve_selector(registry, args.selector)] if args.selector else _records(registry)
    if not records:
        raise CliError("no cached accounts to export")

    manifest_accounts: list[dict[str, str]] = []
    for record in records:
        info, data = store.read_snapshot(record)
        filename = f"{info.storage_id}.auth.json"
        atomic_write(destination / filename, data)
        manifest_accounts.append(
            {
                "file": filename,
                "alias": str(record.get("alias") or ""),
                "email": info.email,
            }
        )
    manifest = {
        "schema_version": 1,
        "exported_at": utc_now(),
        "accounts": manifest_accounts,
    }
    atomic_write(
        destination / "manifest.json",
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n",
    )
    print(f"Exported {len(records)} account(s) to {destination}")
    return 0


def command_settings(args: argparse.Namespace, store: Store) -> int:
    catalog_path = store.state_dir / "settings-catalog.json"
    if args.update:
        store.ensure_private_dirs()
        catalog = refresh_catalog(catalog_path)
        settings = catalog["settings"]
        print(
            f"Updated {len(settings)} Codex setting definitions "
            f"for {catalog['codex_version']}."
        )
        return 0

    definitions, _ = load_catalog(catalog_path)
    cwd = Path.cwd().resolve()
    if args.local:
        root = project_root(cwd)
        config_path = root / ".codex" / "config.toml"
    else:
        config_path = store.codex_home / "config.toml"
    outcome = run_settings_editor(
        definitions,
        config_path,
        cwd,
        local=args.local,
    )
    if outcome == "saved":
        print(f"Codex settings saved: {config_path}")
    else:
        print("Codex settings unchanged.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cxa",
        description="Manage local Codex CLI accounts and settings.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa add --alias personal
  codex login
  cxa add --alias work
  cxa list
  cxa switch personal
  cxa settings
  cxa export ~/cxa-backup""",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    add = commands.add_parser(
        "add",
        help="cache the current CODEX_HOME/auth.json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa add
  cxa add --alias personal""",
    )
    add.add_argument("--alias")
    add.set_defaults(handler=command_add, _existed=False)

    list_command = commands.add_parser(
        "list",
        help="list cached accounts and usage",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa list
  cxa list --refresh""",
    )
    list_command.add_argument(
        "--refresh",
        action="store_true",
        help="refresh all accounts through the undocumented ChatGPT usage endpoint",
    )
    list_command.set_defaults(handler=command_list)

    switch = commands.add_parser(
        "switch",
        help="activate a cached account",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa switch personal
  cxa switch work@example.com
  cxa switch 2""",
    )
    switch.add_argument("selector", help="row, exact alias/email, or id prefix")
    switch.set_defaults(handler=command_switch)

    remove = commands.add_parser(
        "remove",
        help="remove cached accounts without logging out",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa remove personal
  cxa remove 2
  cxa remove --all --yes""",
    )
    remove.add_argument("selector", nargs="?")
    remove.add_argument("--all", action="store_true")
    remove.add_argument("--yes", action="store_true")
    remove.set_defaults(handler=command_remove)

    alias = commands.add_parser(
        "alias",
        help="set or clear an account alias",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa alias work@example.com work
  cxa alias work --clear""",
    )
    alias.add_argument("selector")
    alias.add_argument("name", nargs="?")
    alias.add_argument("--clear", action="store_true")
    alias.set_defaults(handler=command_alias)

    import_command = commands.add_parser(
        "import",
        help="import an auth file or directory",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa import ~/backup/account.auth.json --alias personal
  cxa import ~/cxa-backup""",
    )
    import_command.add_argument("source")
    import_command.add_argument("--alias")
    import_command.set_defaults(handler=command_import)

    export = commands.add_parser(
        "export",
        help="export raw auth snapshots to a private directory",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa export ~/cxa-backup
  cxa export ~/cxa-backup personal""",
    )
    export.add_argument("destination")
    export.add_argument("selector", nargs="?")
    export.set_defaults(handler=command_export)

    clear = commands.add_parser(
        "clear",
        help="remove every cached account",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa clear
  cxa clear --yes""",
    )
    clear.add_argument("--yes", action="store_true")
    clear.set_defaults(handler=command_remove, all=True, selector=None)

    settings = commands.add_parser(
        "settings",
        help="interactively edit Codex CLI settings",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  cxa settings
  cxa settings --local
  cxa settings --update""",
    )
    settings_scope = settings.add_mutually_exclusive_group()
    settings_scope.add_argument(
        "--local",
        action="store_true",
        help="edit the current repository's .codex/config.toml",
    )
    settings_scope.add_argument(
        "--update",
        action="store_true",
        help="refresh the settings table from the official Codex schema",
    )
    settings.set_defaults(handler=command_settings)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        store = Store(resolve_codex_home())
        if args.command == "add":
            try:
                current, _ = read_auth(store.live_auth)
                registry = store.load_registry()
                args._existed = current.account_key in registry["accounts"]
            except (AuthError, StoreError):
                args._existed = False
        return int(args.handler(args, store))
    except (
        AuthError,
        CatalogError,
        CliError,
        CodexConfigError,
        SettingsUiError,
        StoreError,
        UsageError,
        OSError,
    ) as exc:
        print(f"cxa: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("cxa: interrupted", file=sys.stderr)
        return 130
