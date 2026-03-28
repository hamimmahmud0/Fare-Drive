from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    salt, _, _digest = stored.partition("$")
    return hmac.compare_digest(hash_password(password, salt), stored)


def issue_bearer_token(username: str) -> str:
    return f"fd_{username}_{secrets.token_urlsafe(24)}"


def sign_payload(payload: dict[str, Any], secret: str) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
    return (
        base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")
        + "."
        + base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")
    )


def verify_signed_payload(token: str, secret: str) -> dict[str, Any]:
    raw_part, _, sig_part = token.partition(".")
    if not raw_part or not sig_part:
        raise ValueError("Invalid token format")
    raw = base64.urlsafe_b64decode(raw_part + "=" * (-len(raw_part) % 4))
    sig = base64.urlsafe_b64decode(sig_part + "=" * (-len(sig_part) % 4))
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("Invalid token signature")
    payload = json.loads(raw.decode("utf-8"))
    exp = payload.get("exp")
    if exp is not None and time.time() > exp:
        raise ValueError("Token expired")
    return payload
