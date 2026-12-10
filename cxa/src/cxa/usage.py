"""Read cached Codex rate limits and optionally refresh them from ChatGPT."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import mmap
from pathlib import Path
import stat
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, Request

from .auth import read_auth


USAGE_ENDPOINT = "https://chatgpt.com/backend-api/wham/usage"
MAX_ROLLOUT_LINE_BYTES = 10 * 1024 * 1024
FIVE_HOUR_WINDOW_MINUTES = 5 * 60
WEEKLY_WINDOW_MINUTES = 7 * 24 * 60


class UsageError(RuntimeError):
    """Raised when usage cannot be refreshed."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        request: Request,
        file_pointer: Any,
        code: int,
        message: str,
        headers: Any,
        new_url: str,
    ) -> None:
        return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _window(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    used = value.get("used_percent")
    if not isinstance(used, (int, float)):
        return None
    window_minutes = value.get("window_minutes")
    if not isinstance(window_minutes, int):
        window_seconds = value.get("limit_window_seconds")
        window_minutes = (
            (window_seconds + 59) // 60
            if isinstance(window_seconds, int) and window_seconds > 0
            else None
        )
    return {
        "used_percent": float(used),
        "window_minutes": window_minutes,
        "resets_at": value.get("resets_at") or value.get("reset_at"),
    }


def normalize_usage(rate_limits: Any, *, source: str, observed_at: str | None = None) -> dict[str, Any] | None:
    if not isinstance(rate_limits, dict):
        return None
    primary = _window(rate_limits.get("primary") or rate_limits.get("primary_window"))
    secondary = _window(rate_limits.get("secondary") or rate_limits.get("secondary_window"))
    reset_credits = rate_limits.get("rate_limit_reset_credits")
    if isinstance(reset_credits, dict):
        reset_credits = reset_credits.get("available_count")
    if primary is None and secondary is None and not isinstance(reset_credits, int):
        return None
    timestamp = observed_at or _now()
    for window in (primary, secondary):
        if window is not None:
            window["source"] = source
            window["observed_at"] = timestamp
    return {
        "primary": primary,
        "secondary": secondary,
        "reset_credits": reset_credits if isinstance(reset_credits, int) else None,
        "plan_type": rate_limits.get("plan_type"),
        "source": source,
        "observed_at": timestamp,
    }


def _observed_time(
    usage: dict[str, Any],
    fallback: datetime | None = None,
) -> datetime:
    value = usage.get("observed_at")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return fallback or datetime.min.replace(tzinfo=timezone.utc)


def merge_usage(previous: Any, incoming: Any) -> dict[str, Any] | None:
    """Merge rate-limit windows, keeping the newest value for each duration."""
    if not isinstance(previous, dict):
        return dict(incoming) if isinstance(incoming, dict) else None
    if not isinstance(incoming, dict):
        return dict(previous)

    previous_time = _observed_time(previous)
    incoming_time = _observed_time(incoming)
    newer, older = (
        (incoming, previous)
        if incoming_time >= previous_time
        else (previous, incoming)
    )
    result = dict(older)
    result.update(newer)
    for name in ("plan_type", "reset_credits"):
        if result.get(name) is None and older.get(name) is not None:
            result[name] = older[name]

    windows: dict[tuple[str, int | str], tuple[dict[str, Any], datetime, str | None]] = {}
    for usage in (previous, incoming):
        usage_observed = _observed_time(usage)
        for slot in ("primary", "secondary"):
            window = usage.get(slot)
            if not isinstance(window, dict):
                continue
            observed = _observed_time(window, usage_observed)
            source = window.get("source")
            if not isinstance(source, str):
                source = usage.get("source") if isinstance(usage.get("source"), str) else None
            minutes = window.get("window_minutes")
            key = (
                ("minutes", minutes)
                if isinstance(minutes, int)
                else ("slot", slot)
            )
            existing = windows.get(key)
            if existing is None or observed >= existing[1]:
                saved = dict(window)
                if "observed_at" not in saved and isinstance(usage.get("observed_at"), str):
                    saved["observed_at"] = usage["observed_at"]
                if "source" not in saved and source is not None:
                    saved["source"] = source
                windows[key] = (saved, observed, source)

    ordered = sorted(
        windows.values(),
        key=lambda item: (
            not isinstance(item[0].get("window_minutes"), int),
            item[0].get("window_minutes") if isinstance(item[0].get("window_minutes"), int) else 0,
        ),
    )
    result["primary"] = ordered[0][0] if ordered else None
    result["secondary"] = ordered[1][0] if len(ordered) > 1 else None
    sources = {item[2] for item in ordered if item[2]}
    if sources:
        result["source"] = "+".join(sorted(sources))
    return result


def _parse_rollout_line(line: bytes) -> dict[str, Any] | None:
    if len(line) > MAX_ROLLOUT_LINE_BYTES:
        return None
    try:
        event = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(event, dict) or event.get("type") != "event_msg":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    return normalize_usage(
        payload.get("rate_limits"),
        source="local",
        observed_at=event.get("timestamp") if isinstance(event.get("timestamp"), str) else None,
    )


def _latest_rollout(sessions_dir: Path) -> Path | None:
    if not sessions_dir.is_dir():
        return None
    latest: tuple[int, Path] | None = None
    for path in sessions_dir.rglob("rollout-*.jsonl"):
        try:
            metadata = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(metadata.st_mode):
            continue
        candidate = (metadata.st_mtime_ns, path)
        if latest is None or candidate[0] > latest[0]:
            latest = candidate
    return latest[1] if latest else None


def scan_local_usage(codex_home: Path) -> dict[str, Any] | None:
    path = _latest_rollout(codex_home / "sessions")
    if path is None or path.stat().st_size == 0:
        return None
    with path.open("rb") as handle:
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            end = len(mapped)
            while end > 0:
                while end > 0 and mapped[end - 1] in (10, 13):
                    end -= 1
                if end == 0:
                    break
                start = mapped.rfind(b"\n", 0, end) + 1
                line = mapped[start:end].strip()
                usage = _parse_rollout_line(line)
                if usage is not None:
                    usage["rollout"] = str(path.relative_to(codex_home))
                    return usage
                end = start - 1 if start else 0
    return None


def fetch_remote_usage(auth_path: Path, endpoint: str = USAGE_ENDPOINT) -> dict[str, Any]:
    info, _ = read_auth(auth_path)
    request = Request(
        endpoint,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {info.access_token}",
            "ChatGPT-Account-Id": info.account_id,
            "User-Agent": "cxa/0.1",
        },
    )
    try:
        with build_opener(_NoRedirect).open(request, timeout=10) as response:
            data = response.read(4 * 1024 * 1024)
    except HTTPError as exc:
        raise UsageError(f"HTTP {exc.code}") from exc
    except URLError as exc:
        raise UsageError(f"network error: {exc.reason}") from exc
    try:
        body = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UsageError("usage response is invalid JSON") from exc
    if not isinstance(body, dict):
        raise UsageError("usage response must be an object")
    normalized = normalize_usage(body.get("rate_limit"), source="remote")
    if normalized is None:
        normalized = normalize_usage(body, source="remote")
    if normalized is None:
        raise UsageError("usage response contains no rate limits")
    normalized["plan_type"] = body.get("plan_type") or normalized.get("plan_type")
    reset_credits = body.get("rate_limit_reset_credits")
    if isinstance(reset_credits, dict):
        count = reset_credits.get("available_count")
        if isinstance(count, int):
            normalized["reset_credits"] = count
    return normalized
