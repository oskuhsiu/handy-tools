"""Parse the file-based ChatGPT authentication format used by Codex."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import stat
from typing import Any


MAX_AUTH_BYTES = 10 * 1024 * 1024
AUTH_CLAIM = "https://api.openai.com/auth"


class AuthError(ValueError):
    """Raised when an auth snapshot is missing, unsupported, or malformed."""


@dataclass(frozen=True)
class AuthInfo:
    email: str
    account_id: str
    user_id: str
    plan: str | None
    access_token: str = field(repr=False)

    @property
    def account_key(self) -> str:
        return f"{self.user_id}::{self.account_id}"

    @property
    def storage_id(self) -> str:
        return hashlib.sha256(self.account_key.encode("utf-8")).hexdigest()[:32]


def _nonempty_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        raise AuthError("id_token is not a JWT")
    encoded = parts[1]
    encoded += "=" * (-len(encoded) % 4)
    try:
        payload = base64.urlsafe_b64decode(encoded.encode("ascii"))
        decoded = json.loads(payload)
    except (UnicodeEncodeError, ValueError, json.JSONDecodeError) as exc:
        raise AuthError("id_token payload is invalid") from exc
    if not isinstance(decoded, dict):
        raise AuthError("id_token payload must be an object")
    return decoded


def _organization_account_id(auth_claim: dict[str, Any]) -> str | None:
    organizations = auth_claim.get("organizations")
    if not isinstance(organizations, list):
        return None
    first: str | None = None
    for item in organizations:
        if not isinstance(item, dict):
            continue
        organization_id = _nonempty_string(item.get("id"))
        if not organization_id:
            continue
        first = first or organization_id
        if item.get("is_default") is True:
            return organization_id
    return first


def _normalize_plan(value: Any) -> str | None:
    raw = _nonempty_string(value)
    if raw is None:
        return None
    labels = {
        "free": "Free",
        "go": "Go",
        "plus": "Plus",
        "prolite": "Pro Lite",
        "pro_lite": "Pro Lite",
        "pro": "Pro",
        "team": "Business",
        "business": "Business",
        "enterprise": "Enterprise",
        "edu": "Edu",
    }
    return labels.get(raw.lower(), raw)


def parse_auth_bytes(data: bytes) -> AuthInfo:
    if len(data) > MAX_AUTH_BYTES:
        raise AuthError("auth file is too large")
    try:
        root = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthError("auth file is not valid JSON") from exc
    if not isinstance(root, dict):
        raise AuthError("auth file must contain a JSON object")

    if _nonempty_string(root.get("OPENAI_API_KEY")):
        raise AuthError("API-key authentication is not supported")

    tokens = root.get("tokens")
    if not isinstance(tokens, dict):
        raise AuthError("auth file has no ChatGPT tokens")
    id_token = _nonempty_string(tokens.get("id_token"))
    access_token = _nonempty_string(tokens.get("access_token"))
    if id_token is None or access_token is None:
        raise AuthError("auth file is missing id_token or access_token")

    claims = _decode_jwt_payload(id_token)
    email = _nonempty_string(claims.get("email"))
    if email is None:
        raise AuthError("id_token is missing email")
    email = email.lower()

    auth_claim = claims.get(AUTH_CLAIM)
    if not isinstance(auth_claim, dict):
        raise AuthError("id_token is missing OpenAI account claims")

    user_id = (
        _nonempty_string(auth_claim.get("chatgpt_user_id"))
        or _nonempty_string(auth_claim.get("user_id"))
    )
    if user_id is None:
        raise AuthError("id_token is missing ChatGPT user id")

    token_account_id = _nonempty_string(tokens.get("account_id"))
    claim_account_id = (
        _nonempty_string(auth_claim.get("chatgpt_account_id"))
        or _organization_account_id(auth_claim)
    )
    if token_account_id and claim_account_id and token_account_id != claim_account_id:
        raise AuthError("token and JWT account ids do not match")
    account_id = token_account_id or claim_account_id
    if account_id is None:
        raise AuthError("auth file is missing ChatGPT account id")

    return AuthInfo(
        email=email,
        account_id=account_id,
        user_id=user_id,
        plan=_normalize_plan(auth_claim.get("chatgpt_plan_type")),
        access_token=access_token,
    )


def read_auth(path: Path) -> tuple[AuthInfo, bytes]:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise AuthError(f"auth file not found: {path}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise AuthError(f"refusing symlinked auth file: {path}")
    if not stat.S_ISREG(metadata.st_mode):
        raise AuthError(f"auth path is not a regular file: {path}")
    if metadata.st_size > MAX_AUTH_BYTES:
        raise AuthError("auth file is too large")
    data = path.read_bytes()
    return parse_auth_bytes(data), data
