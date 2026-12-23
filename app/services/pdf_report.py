"""In-memory QR-stamped PDF audit certificate (ReportLab + qrcode).

The certificate is:
* generated entirely in RAM (``io.BytesIO``) — no temp files, no ``*.pdf``
  written to the repo (``*.pdf`` is git-ignored anyway);
* tamper-proof: the SHA-256 digest of the PDF is stored on the ``audits`` row
  and the QR code re-encodes ``{base_url}/verify/{report_id}`` plus the digest,
  so a reader can always re-verify the certificate against the live record.
"""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from datetime import datetime, timezone
from typing import Iterable, Optional

import qrcode
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.config import get_settings
from app.models import Audit

_SEVERITY_COLORS = {
    "critical": colors.HexColor("#c62828"),
    "warning": colors.HexColor("#ef6c00"),
    "info": colors.HexColor("#2e7d32"),
}
_VERDICT_COLORS = {
    "CLEAR": colors.HexColor("#2e7d32"),
    "REVIEW": colors.HexColor("#ef6c00"),
    "HIGH_RISK": colors.HexColor("#c62828"),
}


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "CertTitle",
            parent=base["Title"],
            fontName="Helvetica-Bold",
            fontSize=17,
            leading=21,
            textColor=colors.HexColor("#0d3b66"),
            alignment=TA_CENTER,
        ),
        "sub": ParagraphStyle(
            "CertSub",
            parent=base["Normal"],
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#555555"),
            alignment=TA_CENTER,
        ),
        "h2": ParagraphStyle(
            "CertH2",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=14,
            textColor=colors.HexColor("#0d3b66"),
            spaceBefore=10,
            spaceAfter=4,
        ),
        "body": ParagraphStyle(
            "CertBody",
            parent=base["Normal"],
            fontSize=9,
            leading=12,
            alignment=TA_LEFT,
        ),
        "small": ParagraphStyle(
            "CertSmall",
            parent=base["Normal"],
            fontSize=7.5,
            leading=9.5,
            textColor=colors.HexColor("#444444"),
        ),
        "verdict": ParagraphStyle(
            "CertVerdict",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=16,
            alignment=TA_CENTER,
            textColor=colors.white,
        ),
    }


def qr_image_bytes(payload: str, box_size: int = 8, border: int = 2) -> io.BytesIO:
    """Render ``payload`` as a QR PNG held in memory."""
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=border,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0d3b66", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def content_digest(audit: Audit, findings: Iterable = ()) -> str:
    """Deterministic digest of the *report facts* (not of the PDF bytes).

    A file cannot contain its own SHA-256, so the QR code and the ``?sha256=``
    verification parameter both carry this content digest, which anyone can
    recompute from the published report. The PDF's own byte hash is stored
    separately in ``audits.pdf_sha256`` (returned as ``X-Content-SHA256``).
    """
    rows = sorted(
        f"{getattr(f, 'category', '')}|{getattr(f, 'severity', '')}|"
        f"{getattr(f, 'title', '')}|{getattr(f, 'source_ref', None) or ''}"
        for f in findings
    )
    payload = {
        "report_id": str(audit.id),
        "reference": audit.reference,
        "verdict": audit.verdict,
        "risk_score": audit.risk_score,
        "findings_count": audit.findings_count,
        "findings": rows,
        "created_at": audit.created_at.isoformat() if audit.created_at else "",
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def verify_payload(audit: Audit, digest: str) -> str:
    """What the QR code encodes: live verification URL + content digest."""
    base = get_settings().base_url.rstrip("/")
    return f"{base}/verify/{audit.id}?sha256={digest}"


def build_certificate(audit: Audit, findings: Iterable, *, generated_at: Optional[datetime] = None) -> bytes:
    """Build the QR-stamped certificate PDF and return its raw bytes."""
    settings = get_settings()
    styles = _styles()
    findings = list(findings)
    now = generated_at or datetime.now(timezone.utc)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"SMARTEX Land Audit Certificate {audit.reference}",
        author="Smartex East Africa Systems",
    )

    # Digest of the report facts — embedded in the QR code and the footer so a
    # printed certificate can always be re-verified against the live record.
    digest = content_digest(audit, findings)
    qr_buf = qr_image_bytes(verify_payload(audit, digest))
    qr = Image(qr_buf, width=30 * mm, height=30 * mm)

    story: list = []
    story.append(Paragraph("SMARTEX EAST AFRICA SYSTEMS", styles["sub"]))
    story.append(Paragraph("Land Due-Diligence Audit Certificate", styles["title"]))
    story.append(
        Paragraph(
            "WhatsApp-first cross-check of open Kenyan public legal records",
            styles["sub"],
        )
    )
    story.append(Spacer(1, 6))

    verdict_color = _VERDICT_COLORS.get(audit.verdict, colors.HexColor("#555555"))
    verdict_tbl = Table(
        [[Paragraph(f"{audit.verdict}  \u2014  risk score {audit.risk_score}/100", styles["verdict"])]],
        colWidths=[doc.width],
    )
    verdict_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), verdict_color),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(verdict_tbl)
    story.append(Spacer(1, 8))

    # --- report metadata + QR side by side -----------------------------
    meta_rows = [
        ["Report reference", audit.reference],
        ["Report ID", str(audit.id)],
        ["Parcel number", audit.parcel_number_raw],
        ["Mother title", audit.mother_title or "\u2014"],
        ["Name searched", audit.seller_name or "\u2014"],
        ["Findings", f"{audit.findings_count} ({audit.critical_count} critical, {audit.warning_count} warning)"],
        ["Price paid", f"KES {audit.price_kes:,.2f} ({audit.payment_status})"],
        ["Generated (UTC)", now.strftime("%Y-%m-%d %H:%M:%S")],
        ["Recorded for", audit.phone_number or "\u2014"],
    ]
    meta_tbl = Table(
        [[Paragraph(f"<b>{k}</b>", styles["body"]), Paragraph(str(v), styles["body"])] for k, v in meta_rows],
        colWidths=[42 * mm, doc.width - 42 * mm - 36 * mm],
    )
    meta_tbl.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, -2), 0.25, colors.HexColor("#dddddd")),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    qr_cell = Table(
        [
            [qr],
            [Paragraph("Scan to verify", styles["small"])],
            [Paragraph(f"Content SHA-256<br/>{digest[:32]}\u2026", styles["small"])],
        ],
        colWidths=[34 * mm],
    )
    qr_cell.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    header = Table([[meta_tbl, qr_cell]], colWidths=[doc.width - 36 * mm, 36 * mm])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(header)

    # --- findings ------------------------------------------------------
    story.append(Paragraph("Findings (cross-checked signals)", styles["h2"]))
    if not findings:
        story.append(
            Paragraph(
                "\u2705 No gazette trap, court case or encumbrance was found for this "
                "parcel in the Smartex public-records index at the time of this audit.",
                styles["body"],
            )
        )
    else:
        rows = [[
            Paragraph("<b>Severity</b>", styles["small"]),
            Paragraph("<b>Category</b>", styles["small"]),
            Paragraph("<b>Signal</b>", styles["small"]),
            Paragraph("<b>Detail</b>", styles["small"]),
        ]]
        styles_tbl = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0d3b66")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        for idx, f in enumerate(findings, start=1):
            rows.append(
                [
                    Paragraph(f.severity.upper(), styles["small"]),
                    Paragraph(f.category.replace("_", " "), styles["small"]),
                    Paragraph(f.title, styles["small"]),
                    Paragraph((f.detail or "") + (f"<br/><font color='#666666'>{f.source_ref}</font>" if f.source_ref else ""), styles["small"]),
                ]
            )
            styles_tbl.append(
                ("TEXTCOLOR", (0, idx), (0, idx), _SEVERITY_COLORS.get(f.severity, colors.black))
            )
        tbl = Table(rows, colWidths=[18 * mm, 24 * mm, 46 * mm, doc.width - 88 * mm], repeatRows=1)
        tbl.setStyle(TableStyle(styles_tbl))
        story.append(tbl)

    # --- verification / disclaimer -------------------------------------
    story.append(Paragraph("Verification", styles["h2"]))
    story.append(
        Paragraph(
            f"Scan the QR code or open <b>{settings.base_url}/verify/{audit.id}</b> to "
            f"re-confirm this certificate against the Smartex record. Its content digest "
            f"is <b>{digest[:40]}\u2026</b> (the SHA-256 of the downloaded PDF file is "
            f"published in the <code>X-Content-SHA256</code> header).",
            styles["body"],
        )
    )
    story.append(Spacer(1, 6))
    story.append(
        Paragraph(
            "<b>Disclaimer:</b> This certificate is an automated cross-check of open public "
            "records (Kenya Gazette, Judiciary cause lists, published court judgments and "
            "registered encumbrances). It is NOT an official Ardhisasa / Lands Registry "
            "search and does not replace conveyancing due diligence by a licensed advocate. "
            "Coverage is limited to records indexed by Smartex at the time of the audit.",
            styles["small"],
        )
    )
    story.append(Spacer(1, 4))
    story.append(
        Paragraph(
            f"Smartex East Africa Systems \u00b7 {settings.base_url} \u00b7 "
            f"Certificate issued {now.strftime('%Y-%m-%d %H:%M UTC')}",
            styles["small"],
        )
    )

    doc.build(story)
    return buf.getvalue()


def pdf_digest(pdf_bytes: bytes) -> str:
    """SHA-256 of the issued PDF bytes (file-integrity hash)."""
    return hashlib.sha256(pdf_bytes).hexdigest()


def report_digest(audit: Audit, findings: Optional[Iterable] = None) -> str:
    """Digest a verifier should compare against (see :func:`content_digest`)."""
    return content_digest(audit, findings if findings is not None else audit.findings)


def report_id(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None
