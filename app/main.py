"""FastAPI entrypoint — webhooks, verification page and M-Pesa callback.

ARCHITECTURE RULE (spec §2): this module only ever talks to PostgreSQL and to
the outbound APIs (Meta Graph, Twilio, M-Pesa). No Playwright, no PyMuPDF, no
scraping — those live in ``app/scrapers`` and run as scheduled CLI workers.
Every webhook answers its caller with a fast ``200 OK``.
"""

from __future__ import annotations

import html
import json
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import __version__
from app.config import Settings, get_settings
from app.db import get_db
from app.models import Audit, MpesaTransaction, WhatsAppMessage
from app.services import mpesa, twilio_whatsapp
from app.services.audit_engine import (
    extract_parcel_query,
    format_help,
    format_whatsapp_report,
    load_report,
    run_audit,
)
from app.services.pdf_report import build_certificate, pdf_digest, report_digest
from app.services.whatsapp import (
    mark_seen,
    parse_webhook_payload,
    send_text,
    verify_signature,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s", level=logging.INFO
)
logger = logging.getLogger("smartex.api")

settings: Settings = get_settings()

app = FastAPI(
    title="Smartex East Africa Systems",
    description="WhatsApp-first automated land due-diligence & litigation watchdog for Kenya.",
    version=__version__,
)

_SEVERITY_EMOJI = {"critical": "\U0001f534", "warning": "\U0001f7e1", "info": "\U0001f7e2"}
_VERDICT_EMOJI = {"CLEAR": "\u2705", "REVIEW": "\u26a0\ufe0f", "HIGH_RISK": "\U0001f6ab"}
# Em dash, hoisted out of f-string expressions: Python < 3.12 raises
# "f-string expression part cannot include a backslash" for "\u2014" inside {...}.
_DASH = "\u2014"


# ==========================================================================
# Meta WhatsApp webhook
# ==========================================================================

@app.get("/webhook")
async def webhook_verify(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """Meta's subscription verification handshake."""
    if hub_mode == "subscribe" and hub_verify_token == settings.whatsapp_verify_token:
        logger.info("Webhook verified by Meta")
        return Response(content=hub_challenge or "", media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verification token mismatch")


@app.post("/webhook")
async def webhook_receive(request: Request, db: Session = Depends(get_db)):
    """Inbound WhatsApp events.

    1. HMAC ``X-Hub-Signature-256`` verification (reject before touching the DB);
    2. idempotent ingest by ``wamid`` (Meta redelivers);
    3. unified SQL cross-check (fast — PostgreSQL only);
    4. reply on WhatsApp.

    Scraping/PDF work is explicitly *not* done here.
    """
    raw = await request.body()
    if not verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        logger.warning("Rejected webhook with invalid X-Hub-Signature-256")
        return JSONResponse({"error": "invalid signature"}, status_code=403)

    try:
        payload = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        return JSONResponse({"error": "malformed json"}, status_code=400)

    messages = parse_webhook_payload(payload)
    for msg in messages:
        try:
            await _handle_inbound(db, msg)
        except Exception:  # never let one message break the batch
            logger.exception("Failed handling wamid=%s", msg.wamid)
    # Meta requires a fast 200 OK — no heavy work happens after this point.
    return {"status": "ok"}


async def _handle_inbound(
    db: Session,
    msg,
    *,
    send=send_text,
    seen=mark_seen,
) -> None:
    """Idempotent ingest + audit + reply. Channel-agnostic: the Meta route
    uses the default Graph sender/read-receipt; the Twilio route injects its
    REST sender and a no-op receipt."""
    if not msg.wamid:
        return
    existing = db.scalar(
        select(WhatsAppMessage).where(WhatsAppMessage.wamid == msg.wamid).limit(1)
    )
    if existing is not None:
        return  # redelivery — already processed

    row = WhatsAppMessage(
        wamid=msg.wamid,
        phone_number=msg.phone_number,
        message_type=msg.message_type,
        text_body=msg.text,
        status="received",
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # Two deliveries of the same event raced — the other one owns it.
        db.rollback()
        return

    report_id: Optional[uuid.UUID] = None
    try:
        await seen(msg.phone_number, msg.wamid)
        text = (msg.text or "").strip()

        if not text:
            reply = (
                "\U0001f4cb Send a *parcel number* to audit, e.g. `209/1234`, "
                "or `HELP` for usage."
            )
        elif text.upper() in {"HELP", "HI", "START", "MENU"}:
            reply = format_help()
        elif text.upper().startswith("PAY"):
            reply, report_id = await _handle_pay(db, text, msg.phone_number)
        else:
            reply, report_id = _handle_audit(db, text, msg.phone_number)

        await send(msg.phone_number, reply)

        db.rollback()
        fresh = db.scalar(
            select(WhatsAppMessage).where(WhatsAppMessage.wamid == msg.wamid).limit(1)
        )
        if fresh is not None:
            fresh.status = "processed"
            fresh.report_id = report_id
            fresh.processed_at = datetime.now(timezone.utc)
            db.commit()
    except Exception as exc:
        logger.exception("wamid=%s failed", msg.wamid)
        db.rollback()
        fresh = db.scalar(
            select(WhatsAppMessage).where(WhatsAppMessage.wamid == msg.wamid).limit(1)
        )
        if fresh is not None:
            fresh.status = "failed"
            fresh.error = str(exc)[:2000]
            db.commit()
        try:
            await send(
                msg.phone_number,
                "\u26a0\ufe0f Sorry — something went wrong running your audit. "
                "Please reply with the parcel number again.",
            )
        except Exception:  # pragma: no cover
            logger.exception("fallback reply failed")


def _handle_audit(db: Session, text: str, phone: str) -> tuple[str, Optional[uuid.UUID]]:
    parcel, mother, seller = extract_parcel_query(text)
    if not parcel:
        return format_help(), None
    # SQL-only cross-check: safe inside the webhook (spec §2).
    result = run_audit(
        db,
        parcel_number=parcel,
        mother_title=mother,
        seller_name=seller,
        phone_number=phone,
    )
    reply = format_whatsapp_report(result.audit, result.findings, base_url=settings.base_url)
    return reply[:4096], result.audit.id


async def _handle_pay(
    db: Session, text: str, phone: str
) -> tuple[str, Optional[uuid.UUID]]:
    parts = text.split()
    reference = parts[1].strip().upper() if len(parts) > 1 else ""
    audit = db.scalar(select(Audit).where(Audit.reference == reference).limit(1))
    if audit is None:
        return (
            f"\u274c Unknown reference `{reference or ''}`. Your reference is in the "
            "audit reply, e.g. `PAY SMA1A2B3C`.",
            None,
        )
    if audit.payment_status == "paid":
        base = settings.base_url.rstrip("/")
        return (
            f"\u2705 Already paid. Certificate: {base}/certificate/{audit.id}",
            audit.id,
        )
    try:
        result = await mpesa.stk_push(
            phone_number=phone,
            amount_kes=Decimal(audit.price_kes),
            account_reference=audit.reference,
            description="Land audit cert",
        )
    except Exception as exc:
        logger.exception("STK push failed for %s", audit.reference)
        return (f"\u26a0\ufe0f Could not initiate M-Pesa payment: {exc}", audit.id)

    data = result.get("data") or {}
    checkout_id = data.get("CheckoutRequestID") or ""
    if not checkout_id:
        desc = data.get("errorMessage") or data.get("ResponseDescription") or "unknown error"
        return (f"\u274c M-Pesa rejected the request: {desc}", audit.id)

    db.add(
        MpesaTransaction(
            checkout_request_id=checkout_id,
            merchant_request_id=data.get("MerchantRequestID"),
            account_reference=audit.reference,
            report_id=audit.id,
            phone_number=phone,
            amount_kes=Decimal(audit.price_kes),
            status="pending",
            raw_payload=data,
        )
    )
    db.commit()
    return (
        f"\U0001f4b3 STK push sent to {phone} for *KES {Decimal(audit.price_kes):,.2f}* "
        f"({audit.reference}). Enter your M-Pesa PIN to unlock the QR-stamped PDF "
        f"certificate.",
        audit.id,
    )


# ==========================================================================
# Twilio WhatsApp webhook (secondary channel — sandbox/demo)
# ==========================================================================

async def _noop(*_args: Any, **_kwargs: Any) -> None:
    """Twilio has no read-receipt API — replaces mark_seen."""


def _external_url(request: Request) -> str:
    """Reconstruct the public URL Twilio signed.

    nginx terminates TLS and proxies over plain HTTP, so the scheme comes
    from ``X-Forwarded-Proto`` (set in nginx-smartex.conf) — the signature
    must be computed over exactly ``https://bot.../twilio/webhook``.
    """
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("host") or request.url.netloc
    url = f"{proto}://{host}{request.url.path}"
    query = request.url.query
    if query:
        url = f"{url}?{query}"
    return url


@app.post("/twilio/webhook")
async def twilio_webhook(request: Request, db: Session = Depends(get_db)):
    """Inbound WhatsApp events via Twilio (form-encoded, unlike Meta's JSON).

    1. ``X-Twilio-Signature`` verification (reject before touching the DB);
    2. idempotent ingest by ``MessageSid`` (Twilio redelivers);
    3. the same fast SQL cross-check + reply flow as the Meta channel.
    """
    form = {str(k): str(v) for k, v in (await request.form()).items()}
    if not twilio_whatsapp.verify_signature(
        _external_url(request), form, request.headers.get("X-Twilio-Signature")
    ):
        logger.warning("Rejected Twilio webhook with invalid X-Twilio-Signature")
        return JSONResponse({"error": "invalid signature"}, status_code=403)

    msg = twilio_whatsapp.parse_form(form)
    if msg is not None:
        try:
            await _handle_inbound(
                db, msg, send=twilio_whatsapp.send_text, seen=_noop
            )
        except Exception:  # never let one message break the batch
            logger.exception("Failed handling twilio sid=%s", msg.wamid)
    return {"status": "ok"}


# ==========================================================================
# Public verification + certificate
# ==========================================================================

@app.get("/", response_class=JSONResponse)
def index():
    return {
        "service": settings.app_name,
        "version": __version__,
        "countries": ["KE", "UG", "TZ"],
        "endpoints": {
            "webhook": "/webhook",
            "verify": "/verify/{report_id}",
            "certificate": "/certificate/{report_id}",
            "mpesa_callback": "/mpesa/callback",
            "mpesa_stkpush": "/mpesa/stkpush",
        },
    }


@app.get("/health", response_class=JSONResponse)
def health(db: Session = Depends(get_db)):
    from sqlalchemy import text

    db.execute(text("SELECT 1"))
    return {"status": "ok", "db": "up", "version": __version__}


@app.get("/verify/{report_id}", response_class=HTMLResponse)
def verify_report(
    report_id: str,
    request: Request,
    format: str = Query("html"),
    sha256: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Tamper-proof report viewer (WhatsApp link-preview friendly)."""
    rid = _parse_uuid(report_id)
    audit = load_report(db, rid) if rid else None
    if audit is None:
        raise HTTPException(status_code=404, detail="Report not found")

    digest = report_digest(audit)
    digest_ok = (sha256 is None) or (sha256.lower() == digest.lower())

    if format == "json":
        return JSONResponse(
            {
                "report_id": str(audit.id),
                "reference": audit.reference,
                "parcel_number": audit.parcel_number_raw,
                "mother_title": audit.mother_title,
                "seller_name": audit.seller_name,
                "verdict": audit.verdict,
                "risk_score": audit.risk_score,
                "payment_status": audit.payment_status,
                "findings_count": audit.findings_count,
                "pdf_sha256": audit.pdf_sha256,
                "computed_sha256": digest,
                "digest_matches": digest_ok,
                "created_at": audit.created_at.isoformat() if audit.created_at else None,
                "findings": [
                    {
                        "category": f.category,
                        "severity": f.severity,
                        "title": f.title,
                        "detail": f.detail,
                        "source_ref": f.source_ref,
                        "matched_on": f.matched_on,
                    }
                    for f in audit.findings
                ],
            }
        )

    return HTMLResponse(_verify_html(audit, digest, digest_ok, str(request.url)))


def _parse_uuid(value: str) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _verify_html(audit: Audit, digest: str, digest_ok: bool, url: str) -> str:
    verdict_color = {"CLEAR": "#2e7d32", "REVIEW": "#ef6c00", "HIGH_RISK": "#c62828"}.get(
        audit.verdict, "#555555"
    )
    rows = []
    for f in audit.findings:
        color = {"critical": "#c62828", "warning": "#ef6c00", "info": "#2e7d32"}.get(
            f.severity, "#333333"
        )
        emoji = _SEVERITY_EMOJI.get(f.severity, "")
        src = (
            f'<div class="src"><a href="{html.escape(f.source_ref)}" target="_blank" '
            f'rel="noopener">source</a></div>'
            if f.source_ref
            else ""
        )
        rows.append(
            f'<li class="finding"><span class="sev" style="color:{color}">{emoji} '
            f"{html.escape(f.severity.upper())}</span>"
            f'<b>{html.escape(f.title)}</b><div class="detail">{html.escape(f.detail or "")}'
            f"</div>{src}</li>"
        )
    findings_html = (
        "".join(rows)
        if rows
        else '<li class="finding ok">\u2705 No gazette trap, court case or encumbrance '
        "found in the Smartex index for this parcel.</li>"
    )
    pay_html = ""
    if audit.payment_status != "paid" and Decimal(audit.price_kes) > 0:
        pay_html = (
            f'<p class="pay">\U0001f4b3 Unlock the QR-stamped PDF certificate for '
            f'<b>KES {Decimal(audit.price_kes):,.2f}</b> — WhatsApp <code>PAY '
            f"{html.escape(audit.reference)}</code> to the Smartex bot.</p>"
        )
    else:
        pay_html = (
            f'<p class="pay"><a class="btn" href="/certificate/{audit.id}">'
            "\U0001f4c4 Download QR-stamped PDF certificate</a></p>"
        )
    digest_class = "ok" if digest_ok else "bad"
    digest_note = (
        "Digest matches the URL you opened."
        if digest_ok
        else "\u26a0 Digest in the URL does NOT match this report — possible tampering."
    )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SMARTEX Audit {html.escape(audit.reference)}</title>
<style>
 body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;
      background:#f4f6f8;color:#1c1c1c}}
 .wrap{{max-width:760px;margin:0 auto;padding:20px 16px 48px}}
 header{{background:#0d3b66;color:#fff;border-radius:12px;padding:18px 20px}}
 header h1{{margin:0;font-size:19px;letter-spacing:.4px}}
 header .sub{{opacity:.85;font-size:13px;margin-top:4px}}
 .verdict{{margin-top:14px;background:{verdict_color};color:#fff;border-radius:10px;
      padding:12px;text-align:center;font-weight:700;font-size:18px}}
 .meta{{background:#fff;border:1px solid #e3e7ec;border-radius:12px;padding:14px 18px;
      margin-top:14px;display:grid;grid-template-columns:150px 1fr;gap:6px 12px;font-size:14px}}
 .meta b{{color:#5b6672;font-weight:600}}
 ul{{list-style:none;padding:0;margin:14px 0 0}}
 .finding{{background:#fff;border:1px solid #e3e7ec;border-left:4px solid #0d3b66;
      border-radius:10px;padding:12px 14px;margin-bottom:10px;font-size:14px}}
 .finding .sev{{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.6px;
      margin-right:8px}}
 .finding .detail{{color:#3d4650;margin-top:5px;line-height:1.45}}
 .finding .src{{margin-top:6px;font-size:12px}}
 .finding.ok{{border-left-color:#2e7d32}}
 .pay{{background:#fff;border:1px dashed #0d3b66;border-radius:10px;padding:12px 14px;
      margin-top:16px;font-size:14px;text-align:center}}
 .btn{{display:inline-block;background:#0d3b66;color:#fff;text-decoration:none;
      padding:10px 16px;border-radius:8px;font-weight:600}}
 .digest{{margin-top:16px;font-size:12px;color:#5b6672;word-break:break-all}}
 .digest.ok::before{{content:"\u2705 "}} .digest.bad::before{{content:"\u26a0 "}}
 footer{{margin-top:22px;font-size:12px;color:#6b7680;line-height:1.5}}
 code{{background:#eef1f4;padding:2px 6px;border-radius:5px}}
</style></head><body><div class="wrap">
<header>
  <h1>SMARTEX EAST AFRICA \u2014 Land Due-Diligence Audit</h1>
  <div class="sub">Reference {html.escape(audit.reference)} \u00b7 report {html.escape(str(audit.id))}</div>
  <div class="verdict">{html.escape(audit.verdict)} \u00b7 risk {audit.risk_score}/100</div>
</header>
<div class="meta">
  <b>Parcel number</b><span>{html.escape(audit.parcel_number_raw)}</span>
  <b>Mother title</b><span>{html.escape(audit.mother_title or _DASH)}</span>
  <b>Name searched</b><span>{html.escape(audit.seller_name or _DASH)}</span>
  <b>Signals found</b><span>{audit.findings_count} ({audit.critical_count} critical, {audit.warning_count} warning)</span>
  <b>Generated</b><span>{html.escape(audit.created_at.strftime("%Y-%m-%d %H:%M UTC") if audit.created_at else _DASH)}</span>
  <b>Phone</b><span>{html.escape(audit.phone_number or _DASH)}</span>
</div>
<ul>{findings_html}</ul>
{pay_html}
<div class="digest {digest_class}">{html.escape(digest_note)}<br>SHA-256: {html.escape(digest)}</div>
<footer>
  Automated cross-check of open public records: Friday Kenya Gazette (s.33 lost titles,
  s.73 caution removals, L.R.\u2192Block conversions, NLC acquisitions), Judiciary cause lists,
  ELC/superior court judgments, and mother-title charges &amp; auctions.
  <b>Not</b> an official Ardhisasa / Lands Registry search.
  <br>Verify this page: <code>{html.escape(url)}</code>
</footer>
</div></body></html>"""


@app.get("/certificate/{report_id}")
async def download_certificate(report_id: str, db: Session = Depends(get_db)):
    """Issue the QR-stamped PDF certificate (requires payment when priced)."""
    rid = _parse_uuid(report_id)
    audit = load_report(db, rid) if rid else None
    if audit is None:
        raise HTTPException(status_code=404, detail="Report not found")
    if audit.payment_status != "paid" and Decimal(audit.price_kes) > 0:
        raise HTTPException(
            status_code=402,
            detail={
                "error": "payment_required",
                "amount_kes": str(audit.price_kes),
                "reference": audit.reference,
                "pay_by": f"WhatsApp: PAY {audit.reference}",
            },
        )

    # In-memory PDF generation — no temp files, no scraping.
    pdf_bytes = build_certificate(audit, audit.findings)
    audit.pdf_sha256 = pdf_digest(pdf_bytes)
    audit.pdf_issued_at = datetime.now(timezone.utc)
    db.commit()

    filename = f"smartex-audit-{audit.reference}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-SHA256": audit.pdf_sha256,
            "Cache-Control": "no-store",
        },
    )


# ==========================================================================
# M-Pesa
# ==========================================================================

class StkPushRequest(BaseModel):
    reference: str = Field(..., min_length=3, max_length=16, description="Audit reference, e.g. SMA1A2B3C")
    phone_number: str = Field(..., min_length=9, max_length=15)


@app.post("/mpesa/stkpush")
async def mpesa_stkpush(body: StkPushRequest, db: Session = Depends(get_db)):
    """Manual STK Push (used by support agents / the PAY WhatsApp command)."""
    audit = db.scalar(
        select(Audit).where(Audit.reference == body.reference.strip().upper()).limit(1)
    )
    if audit is None:
        raise HTTPException(status_code=404, detail="Unknown reference")
    if audit.payment_status == "paid":
        return {"status": "already_paid", "reference": audit.reference}

    result = await mpesa.stk_push(
        phone_number=body.phone_number,
        amount_kes=Decimal(audit.price_kes),
        account_reference=audit.reference,
        description="Land audit cert",
    )
    data = result.get("data") or {}
    checkout_id = data.get("CheckoutRequestID")
    if checkout_id:
        db.add(
            MpesaTransaction(
                checkout_request_id=checkout_id,
                merchant_request_id=data.get("MerchantRequestID"),
                account_reference=audit.reference,
                report_id=audit.id,
                phone_number=body.phone_number,
                amount_kes=Decimal(audit.price_kes),
                status="pending",
                raw_payload=data,
            )
        )
        db.commit()
    return {"status": "initiated", "checkout_request_id": checkout_id, "data": data}


@app.post("/mpesa/callback")
async def mpesa_callback(request: Request, db: Session = Depends(get_db)):
    """Daraja ResultURL **and** Pay Hero callBackUrl land here.

    Updates ``mpesa_transactions`` (NUMERIC amounts), flips the report to paid
    and notifies the buyer on WhatsApp. Always answers 200 so the provider
    stops retrying.
    """
    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"result_code": 1, "result_desc": "invalid payload"}, status_code=200)

    parsed = mpesa.parse_callback(payload)
    logger.info("M-Pesa callback: %s", parsed)

    tx = None
    if parsed["checkout_request_id"]:
        tx = db.scalar(
            select(MpesaTransaction)
            .where(MpesaTransaction.checkout_request_id == parsed["checkout_request_id"])
            .limit(1)
        )
    if tx is None and parsed["account_reference"]:
        tx = db.scalar(
            select(MpesaTransaction)
            .where(MpesaTransaction.account_reference == parsed["account_reference"])
            .order_by(MpesaTransaction.created_at.desc())
            .limit(1)
        )

    if tx is None:
        logger.warning("M-Pesa callback for unknown transaction: %s", parsed)
        return {"result_code": 0, "result_desc": "accepted"}

    if parsed["amount_kes"] is not None:
        tx.amount_kes = parsed["amount_kes"]  # Decimal -> NUMERIC
    if parsed["phone_number"]:
        tx.phone_number = parsed["phone_number"]
    tx.result_code = parsed["result_code"]
    tx.result_desc = parsed["result_desc"]
    tx.raw_payload = payload
    tx.status = "paid" if parsed["status"] == "paid" else (
        "failed" if parsed["status"] == "failed" else tx.status
    )
    db.commit()

    if tx.status == "paid":
        audit = load_report(db, tx.report_id) if tx.report_id else None
        if audit is None and tx.account_reference:
            audit = db.scalar(
                select(Audit).where(Audit.reference == tx.account_reference).limit(1)
            )
        if audit is not None and audit.payment_status != "paid":
            required = Decimal(audit.price_kes)
            paid_amount = tx.amount_kes if tx.amount_kes is not None else Decimal("0")
            if required > 0 and paid_amount < required:
                # Under-payment must never unlock a certificate.
                logger.warning(
                    "Under-payment for %s: received KES %s < required KES %s — stays locked",
                    audit.reference, paid_amount, required,
                )
            else:
                audit.payment_status = "paid"
                audit.paid_at = datetime.now(timezone.utc)
                db.commit()
                base = settings.base_url.rstrip("/")
                try:
                    await send_text(
                        tx.phone_number or audit.phone_number or "",
                        f"\u2705 Payment received (KES {tx.amount_kes or audit.price_kes}) \u2014 "
                        f"thank you!\n\U0001f4c4 QR-stamped certificate: "
                        f"{base}/certificate/{audit.id}\n"
                        f"\U0001f4c4 View report: {base}/verify/{audit.id}",
                    )
                except Exception:  # pragma: no cover
                    logger.exception("payment confirmation WhatsApp send failed")

    return {"result_code": 0, "result_desc": "accepted"}
