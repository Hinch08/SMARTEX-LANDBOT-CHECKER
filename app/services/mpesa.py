"""M-Pesa STK Push client (Daraja) + webhook callback parsing.

Money is always ``decimal.Decimal`` / ``NUMERIC`` — never float.

The callback route (``POST /mpesa/callback``) accepts both:
* Daraja ``stkCallback`` payloads (``Body.stkCallback``), and
* Pay Hero style ``{"status": ..., "reference": ..., "amount": ...}`` payloads,
so either provider can be pointed at the same endpoint.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger("smartex.mpesa")


# --------------------------------------------------------------------------
# STK Push (Daraja)
# --------------------------------------------------------------------------

def _basic_auth(key: str, secret: str) -> str:
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()
    return f"Basic {token}"


async def get_access_token(settings: Optional[Settings] = None) -> str:
    settings = settings or get_settings()
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(
            settings.mpesa_oauth_url,
            headers={
                "Authorization": _basic_auth(
                    settings.mpesa_consumer_key, settings.mpesa_consumer_secret
                )
            },
        )
        resp.raise_for_status()
        return str(resp.json()["access_token"])


async def stk_push(
    *,
    phone_number: str,
    amount_kes: Decimal,
    account_reference: str,
    description: str,
    settings: Optional[Settings] = None,
) -> dict[str, Any]:
    """Initiate an STK Push. Returns the provider response (CheckoutRequestID etc.)."""
    settings = settings or get_settings()
    phone = str(phone_number).strip()
    if phone.startswith("0"):
        phone = "254" + phone[1:]
    elif phone.startswith("+"):
        phone = phone[1:]
    elif not phone.startswith("254"):
        phone = "254" + phone.lstrip("0")

    # Never float: quantize to whole shillings for Daraja.
    amount = int(Decimal(amount_kes).quantize(Decimal("1")))

    token = await get_access_token(settings)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{settings.mpesa_shortcode}{settings.mpesa_passkey}{timestamp}".encode()
    ).decode()

    payload = {
        "BusinessShortCode": settings.mpesa_shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": amount,
        "PartyA": phone,
        "PartyB": settings.mpesa_shortcode,
        "PhoneNumber": phone,
        "CallBackURL": settings.mpesa_result_url,
        "AccountReference": account_reference[:12],  # Daraja limit
        "TransactionDesc": description[:13],
    }
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(
            settings.mpesa_stkpush_url,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text}
    logger.info("STK push %s -> %s %s", account_reference, resp.status_code, data)
    return {"status_code": resp.status_code, "data": data}


# --------------------------------------------------------------------------
# Callback parsing (provider-agnostic)
# --------------------------------------------------------------------------

def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        # str() first: JSON numbers must never become floats on the way to NUMERIC
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def parse_callback(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalise a Daraja or Pay Hero payment callback.

    Returns::

        {
          "checkout_request_id": str | None,
          "merchant_request_id": str | None,
          "account_reference": str | None,
          "phone_number": str | None,
          "amount_kes": Decimal | None,
          "status": "paid" | "failed" | "pending",
          "result_code": int | None,
          "result_desc": str | None,
        }
    """
    # --- Daraja STK callback ------------------------------------------
    stk = ((payload.get("Body") or {}).get("stkCallback")) or None
    if stk:
        code = stk.get("ResultCode")
        items = {
            item.get("Name"): item.get("Value")
            for item in ((stk.get("CallbackMetadata") or {}).get("Item") or [])
        }
        return {
            "checkout_request_id": stk.get("CheckoutRequestID"),
            "merchant_request_id": stk.get("MerchantRequestID"),
            "account_reference": items.get("AccountReference"),
            "phone_number": str(items.get("PhoneNumber")) if items.get("PhoneNumber") else None,
            "amount_kes": _decimal(items.get("Amount")),
            "status": "paid" if code == 0 else "failed",
            "result_code": code,
            "result_desc": stk.get("ResultDesc"),
        }

    # --- Pay Hero / generic JSON callback ------------------------------
    status_raw = str(payload.get("status") or payload.get("Status") or "").lower()
    status = "paid" if status_raw in ("success", "paid", "completed", "processed") else (
        "failed" if status_raw in ("failed", "cancelled", "canceled", "error") else "pending"
    )
    result_code = payload.get("result_code")
    if isinstance(result_code, str) and result_code.isdigit():
        result_code = int(result_code)
    if status == "paid" and result_code is None:
        result_code = 0
    if status == "failed" and result_code is None:
        result_code = 1

    return {
        "checkout_request_id": payload.get("checkout_request_id")
        or payload.get("CheckoutRequestID")
        or payload.get("transaction_id")
        or payload.get("id"),
        "merchant_request_id": payload.get("merchant_request_id")
        or payload.get("MerchantRequestID"),
        "account_reference": payload.get("reference")
        or payload.get("account_reference")
        or payload.get("AccountReference"),
        "phone_number": str(payload.get("phone") or payload.get("phone_number") or "") or None,
        "amount_kes": _decimal(payload.get("amount") or payload.get("amount_kes")),
        "status": status,
        "result_code": result_code,
        "result_desc": payload.get("description")
        or payload.get("result_desc")
        or payload.get("ResultDesc"),
    }
