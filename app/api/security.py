"""Webhook HMAC verification and demo session helpers."""

import hashlib
import hmac
from secrets import token_urlsafe

DEMO_SESSION_COOKIE = "tdra_demo_session"
DEMO_SESSION_HEADER = "x-demo-session"
WEBHOOK_SIGNATURE_HEADER = "x-webhook-signature"


def compute_hmac_signature(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hmac_signature(body: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not secret:
        return False
    expected = compute_hmac_signature(body, secret)
    return hmac.compare_digest(expected, signature_header.strip())


def new_session_id() -> str:
    return f"sess_{token_urlsafe(24)}"
