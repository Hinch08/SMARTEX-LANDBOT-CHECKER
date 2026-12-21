"""Meta WhatsApp Cloud API client — pinned to ``GRAPH_VERSION = v27.0``.

Responsibilities:
* HMAC ``X-Hub-Signature-256`` verification of every inbound webhook POST;
* tolerant parsing of Meta's webhook payload into inbound messages;
* async outbound ``messages``/``messages/read`` Graph calls.

CRITICAL: this module performs no scraping and no PDF work — it is the only
network call a webhook route may make (and it is fire-and-forget after the
fast PostgreSQL cross-check).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from app.config import get_settings

logger = logging.getLogger("smartex.whatsapp")

GRAPH_BASE = "https://graph.facebook.com"


# --------------------------------------------------------------------------
# Security: X-Hub-Signature-256
# --------------------------------------------------------------------------

def compute_signature(app_secret: str, raw_body: bytes) -> str:
    digest = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_signature(
    raw_body: bytes, signature_header: Optional[str], app_secret: Optional[str] = None
) -> bool:
    """Constant-time verification of Meta's ``X-Hub-Signature-256`` header.

    Returns ``False`` when a secret is configured but the header is missing,
    malformed or does not match. If no ``WHATSAPP_APP_SECRET`` is configured
    (local dev only) the check is skipped.
    """
    secret = app_secret if app_secret is not None else get_settings().whatsapp_app_secret
    if not secret:
        logger.warning("WHATSAPP_APP_SECRET not set — signature check skipped (dev only)")
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = compute_signature(secret, raw_body)
    return hmac.compare_digest(expected, signature_header)


# --------------------------------------------------------------------------
# Inbound payload parsing
# --------------------------------------------------------------------------

@dataclass
class InboundMessage:
    wamid: str
    phone_number: str
    message_type: str
    text: Optional[str] = None
    raw: Optional[dict[str, Any]] = None


def _extract_text(body: dict[str, Any]) -> Optional[str]:
    msg_type = body.get("type")
    if msg_type == "text":
        return (body.get("text") or {}).get("body")
    if msg_type == "button":
        return (body.get("button") or {}).get("text")
    if msg_type == "interactive":
        interactive = body.get("interactive") or {}
        return (interactive.get("button_reply") or interactive.get("list_reply") or {}).get("title")
    if msg_type == "button_reply":
        return (body.get("button_reply") or {}).get("title")
    if msg_type == "list_reply":
        return (body.get("list_reply") or {}).get("title")
    return None


def parse_webhook_payload(payload: dict[str, Any]) -> list[InboundMessage]:
    """Flatten a Meta webhook payload into the inbound text messages it carries."""
    messages: list[InboundMessage] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for msg in value.get("messages") or []:
                if msg.get("from") is None:
                    continue
                messages.append(
                    InboundMessage(
                        wamid=msg.get("id") or "",
                        phone_number=str(msg["from"]),
                        message_type=msg.get("type") or "unknown",
                        text=_extract_text(msg),
                        raw=msg,
                    )
                )
    return messages


# --------------------------------------------------------------------------
# Outbound Graph API
# --------------------------------------------------------------------------

async def graph_request(
    method: str,
    path: str,
    *,
    json_body: Optional[dict[str, Any]] = None,
    access_token: Optional[str] = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    settings = get_settings()
    token = access_token or settings.whatsapp_access_token
    url = f"{GRAPH_BASE}/{settings.graph_version}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.request(method, url, json=json_body, headers=headers)
    try:
        data = resp.json()
    except ValueError:  # pragma: no cover - non-JSON upstream error
        data = {"raw": resp.text, "status_code": resp.status_code}
    if resp.status_code >= 400:
        logger.error("Graph API %s %s -> %s %s", method, path, resp.status_code, data)
    return {"status_code": resp.status_code, "data": data}


async def send_text(to: str, body: str, *, access_token: Optional[str] = None) -> dict[str, Any]:
    """Send a free-form text message (max 4096 chars — callers should pre-trim)."""
    settings = get_settings()
    if not settings.whatsapp_phone_number_id:
        logger.warning("WHATSAPP_PHONE_NUMBER_ID not configured — reply suppressed")
        return {"status_code": 0, "data": {"skipped": True}}
    payload = {
        "messaging_product": "whatsapp",
        "to": str(to),
        "type": "text",
        "text": {"body": body[:4096], "preview_url": True},
    }
    return await graph_request(
        "POST",
        f"{settings.whatsapp_phone_number_id}/messages",
        json_body=payload,
        access_token=access_token,
    )


async def mark_seen(to: str, message_id: Optional[str] = None) -> dict[str, Any] | None:
    """Best-effort read receipt (silences the 'seen' spinner for the user)."""
    settings = get_settings()
    if not settings.whatsapp_phone_number_id or not message_id:
        return None
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
    }
    return await graph_request(
        "POST",
        f"{settings.whatsapp_phone_number_id}/messages",
        json_body=payload,
    )
