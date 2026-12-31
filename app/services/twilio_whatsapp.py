"""Twilio WhatsApp client — secondary channel (sandbox today, production later).

Responsibilities:
* ``X-Twilio-Signature`` verification of every inbound webhook POST;
* tolerant parsing of Twilio's form-encoded payload into inbound messages;
* async outbound REST ``Messages.json`` calls.

CRITICAL (AGENT.md §2): like ``whatsapp.py`` this module performs no scraping
and no PDF work. It is only ever called from a webhook route, and the only
network call it makes is the fire-and-forget reply *after* the fast PostgreSQL
cross-check. Signature verification happens before the DB is touched.

The inbound shape reuses ``InboundMessage`` from ``whatsapp.py`` so the shared
``_handle_inbound`` flow (idempotency, audit, reply, status tracking) works
unchanged for both channels.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Any, Optional

import httpx

from app.config import get_settings
from app.services.whatsapp import InboundMessage

logger = logging.getLogger("smartex.twilio")

TWILIO_REST_BASE = "https://api.twilio.com/2010-04-01"
# WhatsApp free-form messages through Twilio cap at 1600 chars (Meta allows
# 4096) — callers pre-trim, this is a belt-and-braces limit.
BODY_LIMIT = 1600


# --------------------------------------------------------------------------
# Security: X-Twilio-Signature (HMAC-SHA1 over URL + sorted form params)
# --------------------------------------------------------------------------

def compute_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """Twilio's signature: ``base64(HMAC-SHA1(token, url + k1v1k2v2...))``.

    Form keys are appended in sorted order with their raw (unencoded) values,
    exactly as Twilio signs them.
    """
    pairs = "".join(f"{key}{value}" for key, value in sorted(params.items()))
    message = f"{url}{pairs}".encode("utf-8")
    digest = hmac.new(auth_token.encode("utf-8"), message, hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_signature(
    url: str,
    params: dict[str, str],
    signature_header: Optional[str],
    auth_token: Optional[str] = None,
) -> bool:
    """Constant-time verification of Twilio's ``X-Twilio-Signature`` header.

    Returns ``False`` when a token is configured but the header is missing or
    does not match. If no ``TWILIO_AUTH_TOKEN`` is configured (local dev only)
    the check is skipped, mirroring ``whatsapp.verify_signature``.
    """
    token = auth_token if auth_token is not None else get_settings().twilio_auth_token
    if not token:
        logger.warning("TWILIO_AUTH_TOKEN not set — signature check skipped (dev only)")
        return True
    if not signature_header:
        return False
    expected = compute_signature(token, url, params)
    return hmac.compare_digest(expected, signature_header)


# --------------------------------------------------------------------------
# Inbound payload parsing (Twilio posts application/x-www-form-urlencoded)
# --------------------------------------------------------------------------

def parse_form(form: dict[str, Any]) -> Optional[InboundMessage]:
    """Map Twilio's form fields onto the shared ``InboundMessage`` shape."""
    sender = str(form.get("From") or "").strip()
    if not sender:
        return None
    # "whatsapp:+254712345678" -> "254712345678" (Meta stores bare digits).
    phone = sender.split(":", 1)[-1].lstrip("+")
    body = form.get("Body")
    return InboundMessage(
        wamid=str(form.get("MessageSid") or form.get("SmsMessageSid") or ""),
        phone_number=phone,
        message_type="text" if body is not None else "unknown",
        text=str(body) if body is not None else None,
        raw={str(k): str(v) for k, v in form.items()},
    )


def _whatsapp_addr(to: str) -> str:
    """Bare digits (``2547...``) or E.164 (``+2547...``) -> ``whatsapp:+...``."""
    addr = str(to).strip()
    if addr.startswith("whatsapp:"):
        return addr
    if not addr.startswith("+"):
        addr = f"+{addr}"
    return f"whatsapp:{addr}"


# --------------------------------------------------------------------------
# Outbound Twilio REST API
# --------------------------------------------------------------------------

async def send_text(to: str, body: str) -> dict[str, Any]:
    """Send a free-form WhatsApp text via Twilio (max 1600 chars)."""
    settings = get_settings()
    if not settings.twilio_account_sid or not settings.twilio_whatsapp_from:
        logger.warning("Twilio not configured — reply suppressed")
        return {"status_code": 0, "data": {"skipped": True}}
    url = f"{TWILIO_REST_BASE}/Accounts/{settings.twilio_account_sid}/Messages.json"
    # API key/secret when present (least-privilege, revocable); the account
    # SID + auth token is the legacy fallback.
    auth = (
        settings.twilio_api_key_sid or settings.twilio_account_sid,
        settings.twilio_api_key_secret or settings.twilio_auth_token,
    )
    data = {
        "From": settings.twilio_whatsapp_from,
        "To": _whatsapp_addr(to),
        "Body": body[:BODY_LIMIT],
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, data=data, auth=auth)
    try:
        payload = resp.json()
    except ValueError:  # pragma: no cover - non-JSON upstream error
        payload = {"raw": resp.text, "status_code": resp.status_code}
    if resp.status_code >= 400:
        logger.error("Twilio Messages POST -> %s %s", resp.status_code, payload)
    return {"status_code": resp.status_code, "data": payload}
