"""Unified land due-diligence cross-check engine.

Everything here is **pure PostgreSQL work** (SQLAlchemy 2.0 SELECTs) so it is
safe to run inside a WhatsApp webhook route: no Playwright, no PDF parsing, no
network I/O — the heavy lifting already happened in the scheduled scrapers
(``app.scrapers.*``).

Signals cross-checked in one pass:
1. Friday *Kenya Gazette* traps  -> ``gazette_notices``
2. Court cases / cause lists     -> ``court_cases``
3. Mother-title encumbrances     -> ``encumbrances`` (bank loans & auctions)
4. Fuzzy seller/developer match  -> ``pg_trgm`` ``word_similarity`` on
   ``parties_text``.
"""

from __future__ import annotations

import re
import secrets
import string
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import String, func, literal, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    Audit,
    AuditFinding,
    CourtCase,
    Encumbrance,
    GazetteNotice,
    Party,
    Parcel,
    ParcelParty,
)

# --------------------------------------------------------------------------
# Normalization helpers (shared with the scrapers)
# --------------------------------------------------------------------------

# Words that carry no identity for a parcel reference.
_PARCEL_NOISE = re.compile(
    r"\b(L\.?\s?R\.?\s*(?:NO\.?|NUMBER)?|PLOT|PARCEL|TITLE|DEED|SUIT|PROPERTY|"
    r"NUMBER|NOS?|REGISTRY|REGISTERED|AS)\b",
    re.IGNORECASE,
)
_NON_ALNUM_SLASH = re.compile(r"[^A-Z0-9/]+")
_SPACE = re.compile(r"\s+")
_SLASH_SPACES = re.compile(r"\s*/\s*")
_LEADING_ZERO = re.compile(r"^0+(?=\d)")

PARTY_NOISE = re.compile(r"[^A-Z0-9 ]+")


def normalize_parcel(raw: Optional[str]) -> str:
    """Canonical parcel key: uppercase, punctuation stripped, spaces removed.

    ``"L.R. No. 209/1234"`` -> ``"LR209/1234"``
    ``"nairobi block 3 / lr 1234"`` -> ``"NAIROBIBLOCK3/LR1234"``
    Numeric segments lose leading zeros so ``01234`` matches ``1234``.
    """
    if not raw:
        return ""
    text = str(raw).upper().replace("\u2019", "'")
    text = _PARCEL_NOISE.sub(" ", text)
    text = re.sub(r"\bBLOCK\b", "BLK", text)
    text = text.replace("&", " ")
    text = _NON_ALNUM_SLASH.sub(" ", text)
    text = _SLASH_SPACES.sub("/", text)
    text = _SPACE.sub("", text)  # canonical form has no spaces at all
    segments = [_LEADING_ZERO.sub("", seg) for seg in text.split("/")]
    return "/".join(seg for seg in segments if seg)


def parcel_variants(raw: Optional[str]) -> list[str]:
    """Match variants used by the SQL cross-check (containment both ways)."""
    norm = normalize_parcel(raw)
    if not norm:
        return []
    variants = [norm]
    bare = re.sub(r"^(LR|BLK)", "", norm)
    if bare and bare not in variants:
        variants.append(bare)
    if norm.startswith("LR") and norm[2:] not in variants:
        variants.append(norm[2:])
    return variants


def normalize_party(raw: Optional[str]) -> str:
    """Canonical party key: uppercase, punctuation stripped, single spaces."""
    if not raw:
        return ""
    text = PARTY_NOISE.sub(" ", str(raw).upper())
    return _SPACE.sub(" ", text).strip()


def _like(value: str) -> str:
    """Escape LIKE metacharacters for an ESCAPE '\\' pattern."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _contains(haystack: Optional[str], needle: str) -> bool:
    if not haystack or not needle:
        return False
    return needle.lower() in haystack.lower()


def _party_matches(name: str, text: Optional[str]) -> bool:
    """Python-side mirror of the SQL party predicate (for ``matched_on``)."""
    if not name or not text:
        return False
    if _contains(text, name):
        return True
    tokens = [t for t in re.findall(r"[A-Z]{3,}", normalize_party(name))]
    if not tokens:
        return False
    hits = sum(1 for t in tokens if t in text.upper())
    return hits >= max(1, int(0.6 * len(tokens)))


# --------------------------------------------------------------------------
# Findings + scoring
# --------------------------------------------------------------------------

@dataclass
class Finding:
    category: str            # gazette | court_case | encumbrance | party_match
    severity: str            # info | warning | critical
    title: str
    detail: str
    weight: int              # contribution to risk_score
    source_ref: Optional[str] = None
    matched_on: Optional[str] = None  # parcel | party | parcel+party

    @property
    def severity_rank(self) -> int:
        return {"critical": 3, "warning": 2, "info": 1}.get(self.severity, 0)


@dataclass
class AuditResult:
    audit: Audit
    findings: list[Finding] = field(default_factory=list)


# severity/weight per signal class
_GAZETTE_WEIGHTS = {
    "SECTION_33_LOST_TITLE": ("critical", 60),
    "NLC_COMPULSORY_ACQUISITION": ("critical", 55),
    "SECTION_73_CAUTION_REMOVAL": ("warning", 30),
    "LR_BLOCK_CONVERSION": ("info", 15),
    "OTHER": ("info", 10),
}
_GAZETTE_LABELS = {
    "SECTION_33_LOST_TITLE": "Gazette s.33 lost-title notice",
    "NLC_COMPULSORY_ACQUISITION": "NLC compulsory acquisition notice",
    "SECTION_73_CAUTION_REMOVAL": "Gazette s.73 caution-removal notice",
    "LR_BLOCK_CONVERSION": "L.R. -> Block conversion notice",
    "OTHER": "Kenya Gazette notice",
}


def verdict_for(score: int) -> str:
    if score >= 60:
        return "HIGH_RISK"
    if score >= 25:
        return "REVIEW"
    return "CLEAR"


def _case_weight(status: Optional[str]) -> tuple[str, int]:
    s = (status or "").lower()
    if any(k in s for k in ("judgment", "disposed", "dismissed", "closed", "settled")):
        return "info", 10
    if any(k in s for k in ("pending", "hearing", "mention", "directions", "pending")):
        return "warning", 35
    return "warning", 30  # unknown status: assume still alive


def _encumbrance_weight(kind: str) -> tuple[str, int]:
    k = (kind or "").lower()
    if k == "auction":
        return "critical", 50
    if k == "compulsory_acquisition":
        return "critical", 45
    if k in ("charge", "extension_of_charge"):
        return "warning", 25
    if k == "caution":
        return "warning", 20
    if k == "cession":
        return "warning", 20
    return "info", 10


# --------------------------------------------------------------------------
# SQL predicates
# --------------------------------------------------------------------------

def _lr_conditions(column, norms: list[str]) -> list:
    conds = []
    for n in norms:
        conds.append(column == n)
        conds.append(column.like(f"%{_like(n)}%", escape="\\"))
        conds.append(func.similarity(column, n) >= get_settings().audit_lr_similarity)
    return conds


def _party_conditions(column, seller_norm: Optional[str]) -> list:
    if not seller_norm:
        return []
    needle = literal(seller_norm, String)  # explicit type: no ambiguous PG bind
    return [
        # pg_trgm: greatest extent the needle is contained in a word-window of the text
        func.word_similarity(needle, column) >= get_settings().audit_party_similarity,
        column.ilike(f"%{_like(seller_norm)}%", escape="\\"),
    ]


# --------------------------------------------------------------------------
# Record resolution (3NF writes)
# --------------------------------------------------------------------------

def get_or_create_parcel(
    db: Session, raw: str, *, mother_raw: Optional[str] = None, source: str = "whatsapp"
) -> Parcel:
    norm = normalize_parcel(raw)
    parcel = db.scalar(select(Parcel).where(Parcel.parcel_number_norm == norm).limit(1))
    if parcel is None:
        parcel = Parcel(
            parcel_number_raw=raw,
            parcel_number_norm=norm,
            created_from=source,
        )
        db.add(parcel)
        db.flush()
    if mother_raw:
        mother = get_or_create_parcel(db, mother_raw, source=source)
        if parcel.mother_parcel_id != mother.id and mother.id != parcel.id:
            parcel.mother_parcel_id = mother.id
    return parcel


def get_or_create_party(db: Session, name_raw: str) -> Party:
    norm = normalize_party(name_raw)
    party = db.scalar(select(Party).where(Party.name_norm == norm).limit(1))
    if party is None:
        kind = "bank" if any(
            k in norm for k in ("BANK", "SAVINGS", "SACCO", "CREDIT", "FINANCE")
        ) else "unknown"
        party = Party(name_raw=name_raw, name_norm=norm, kind=kind)
        db.add(party)
        db.flush()
    return party


def link_parcel_party(db: Session, parcel: Parcel, party: Party, role: str) -> None:
    exists = db.scalar(
        select(ParcelParty).where(
            ParcelParty.parcel_id == parcel.id,
            ParcelParty.party_id == party.id,
            ParcelParty.role == role,
        )
    )
    if exists is None:
        db.add(ParcelParty(parcel_id=parcel.id, party_id=party.id, role=role))


def _new_reference(db: Session) -> str:
    """Short, human-typable reference — also the M-Pesa account reference."""
    alphabet = string.ascii_uppercase + string.digits
    for _ in range(25):
        ref = "SMA" + "".join(secrets.choice(alphabet) for _ in range(6))
        if db.scalar(select(Audit.id).where(Audit.reference == ref).limit(1)) is None:
            return ref
    return "SMA" + uuid.uuid4().hex[:7].upper()


# --------------------------------------------------------------------------
# Signal collectors
# --------------------------------------------------------------------------

def _collect_gazette(db: Session, norms: list[str], seller: str) -> list[Finding]:
    settings = get_settings()
    conds = _lr_conditions(GazetteNotice.lr_number_norm, norms)
    conds += _party_conditions(GazetteNotice.parties_text, seller)
    if not conds:
        return []
    rows = db.scalars(
        select(GazetteNotice)
        .where(or_(*conds))
        .order_by(GazetteNotice.gazette_date.desc().nullslast())
        .limit(25)
    ).all()

    findings: list[Finding] = []
    for row in rows:
        parcel_hit = any(
            _contains(row.lr_number_norm, n) or _contains(n, row.lr_number_norm)
            for n in norms
        )
        party_hit = _party_matches(seller, row.parties_text)
        if not parcel_hit and not party_hit:
            continue
        severity, weight = _GAZETTE_WEIGHTS.get(row.notice_type, ("info", 10))
        matched = "parcel+party" if parcel_hit and party_hit else ("parcel" if parcel_hit else "party")
        if not parcel_hit:
            # name-only hit: keep it, but it is a weaker signal
            severity, weight = "warning", 15
        when = row.gazette_date.isoformat() if row.gazette_date else "date n/a"
        detail = (
            f"{_GAZETTE_LABELS.get(row.notice_type, 'Kenya Gazette notice')} "
            f"({when}, p.{row.page_no}) affecting {row.lr_number_raw or row.lr_number_norm or 'the parcel'}."
        )
        if row.body_excerpt:
            detail += " " + _clip(row.body_excerpt, 240)
        findings.append(
            Finding(
                category="gazette",
                severity=severity,
                title=_GAZETTE_LABELS.get(row.notice_type, "Kenya Gazette notice"),
                detail=detail.strip(),
                weight=weight,
                source_ref=row.source_url or row.pdf_url,
                matched_on=matched,
            )
        )
    return findings


def _collect_court_cases(db: Session, norms: list[str], seller: str) -> list[Finding]:
    conds = _lr_conditions(CourtCase.subject_lr_norm, norms)
    conds += _party_conditions(CourtCase.parties_text, seller)
    if not conds:
        return []
    rows = db.scalars(
        select(CourtCase)
        .where(or_(*conds))
        .order_by(CourtCase.doc_date.desc().nullslast())
        .limit(25)
    ).all()

    findings: list[Finding] = []
    for row in rows:
        parcel_hit = any(
            _contains(row.subject_lr_norm, n) or _contains(n, row.subject_lr_norm)
            for n in norms
        )
        party_hit = _party_matches(seller, row.parties_text)
        if not parcel_hit and not party_hit:
            continue
        severity, weight = _case_weight(row.case_status)
        if not parcel_hit:
            severity, weight = "warning", 15
        matched = "parcel+party" if parcel_hit and party_hit else ("parcel" if parcel_hit else "party")
        court = row.court or "Court"
        detail = (
            f"{court} {row.case_number}"
            + (f" — {row.case_status}" if row.case_status else "")
            + (f" ({row.doc_date.isoformat()})" if row.doc_date else "")
        )
        if row.summary:
            detail += ". " + _clip(row.summary, 260)
        findings.append(
            Finding(
                category="court_case",
                severity=severity,
                title=f"Active court case: {row.case_number}",
                detail=detail.strip(),
                weight=weight,
                source_ref=row.source_url,
                matched_on=matched,
            )
        )
    return findings


def _collect_encumbrances(
    db: Session, norms: list[str], mother_norms: list[str], seller: str
) -> list[Finding]:
    all_norms = list(dict.fromkeys(norms + mother_norms))
    conds: list = []
    for n in all_norms:
        conds += _lr_conditions(Encumbrance.lr_number_norm, [n])
        conds += _lr_conditions(Encumbrance.mother_lr_norm, [n])
    conds += _party_conditions(Encumbrance.parties_text, seller)
    if not conds:
        return []
    rows = db.scalars(
        select(Encumbrance).where(or_(*conds)).order_by(Encumbrance.created_at.desc()).limit(25)
    ).all()

    findings: list[Finding] = []
    for row in rows:
        parcel_hit = any(
            _contains(row.lr_number_norm, n)
            or _contains(n, row.lr_number_norm)
            or _contains(row.mother_lr_norm or "", n)
            or _contains(n, row.mother_lr_norm or "")
            for n in all_norms
        )
        party_hit = _party_matches(seller, row.parties_text or row.lender_name)
        if not parcel_hit and not party_hit:
            continue
        severity, weight = _encumbrance_weight(row.encumbrance_type)
        if not parcel_hit:
            severity, weight = "warning", 15
        matched = "parcel+party" if parcel_hit and party_hit else ("parcel" if parcel_hit else "party")

        # Mother-title propagation: an encumbrance on the mother title hits every
        # subdivided daughter plot — flag that explicitly.
        on_mother = bool(mother_norms) and any(
            _contains(row.mother_lr_norm or "", n) or _contains(n, row.mother_lr_norm or "")
            for n in mother_norms
        )
        amount = f" KES {row.amount_kes:,.2f}" if row.amount_kes is not None else ""
        label = {
            "auction": "Bank auction / sale notice",
            "charge": "Charge (bank loan) on title",
            "extension_of_charge": "Extension of charge on title",
            "cession": "Debt cession on title",
            "compulsory_acquisition": "Compulsory acquisition interest",
            "caution": "Caution registered against title",
        }.get(row.encumbrance_type, "Encumbrance on title")
        detail = (
            f"{label}{amount}"
            + (f" — {row.lender_name}" if row.lender_name else "")
            + (f" (instrument {row.instrument_date.isoformat()})" if row.instrument_date else "")
            + (f" (auction {row.auction_date.isoformat()})" if row.auction_date else "")
        )
        if on_mother:
            detail += " Registered on the MOTHER TITLE — affects subdivided daughter plots."
        if row.notes:
            detail += " " + _clip(row.notes, 200)
        findings.append(
            Finding(
                category="encumbrance",
                severity=severity,
                title=label + (" (mother title)" if on_mother else ""),
                detail=detail.strip(),
                weight=weight,
                source_ref=row.source_url,
                matched_on=matched,
            )
        )
    return findings


def _clip(text: str, limit: int) -> str:
    clean = _SPACE.sub(" ", text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "\u2026"


# --------------------------------------------------------------------------
# Unified cross-check
# --------------------------------------------------------------------------

def run_audit(
    db: Session,
    *,
    parcel_number: str,
    mother_title: Optional[str] = None,
    seller_name: Optional[str] = None,
    phone_number: Optional[str] = None,
    persist: bool = True,
) -> AuditResult:
    """One parcel, one unified SQL cross-check, one persisted ``Audit``.

    Only fast SELECTs + INSERTs — safe inside a Meta webhook route.
    """
    norms = parcel_variants(parcel_number)
    mother_norms = parcel_variants(mother_title) if mother_title else []
    seller = normalize_party(seller_name)

    findings: list[Finding] = []
    findings += _collect_gazette(db, norms, seller)
    findings += _collect_court_cases(db, norms, seller)
    findings += _collect_encumbrances(db, norms, mother_norms, seller)

    # De-duplicate identical signals (same category+title+source).
    unique: dict[tuple, Finding] = {}
    for f in findings:
        key = (f.category, f.title, f.source_ref or "", _clip(f.detail, 80))
        if key not in unique or f.weight > unique[key].weight:
            unique[key] = f
    findings = sorted(
        unique.values(), key=lambda f: (-f.severity_rank, -f.weight, f.category)
    )

    score = min(100, sum(f.weight for f in findings))
    verdict = verdict_for(score)
    critical = sum(1 for f in findings if f.severity == "critical")
    warning = sum(1 for f in findings if f.severity == "warning")

    price = get_settings().report_price_kes
    now = datetime.now(timezone.utc)

    audit = Audit(
        reference=_new_reference(db),
        phone_number=phone_number,
        parcel_number_raw=parcel_number,
        parcel_number_norm=norms[0] if norms else "",
        mother_title=mother_title,
        mother_title_norm=mother_norms[0] if mother_norms else None,
        seller_name=seller_name,
        verdict=verdict,
        risk_score=score,
        findings_count=len(findings),
        critical_count=critical,
        warning_count=warning,
        price_kes=price,
        payment_status="paid" if price == 0 else "pending",
        created_at=now,
        completed_at=now,
    )

    if persist:
        db.add(audit)
        db.flush()
        for f in findings:
            db.add(
                AuditFinding(
                    report_id=audit.id,
                    category=f.category,
                    severity=f.severity,
                    severity_rank=f.severity_rank,
                    title=f.title,
                    detail=f.detail,
                    source_ref=f.source_ref,
                    matched_on=f.matched_on,
                )
            )
        # Keep 3NF lookups warm: parcel + seller party rows for future audits.
        parcel = get_or_create_parcel(db, parcel_number, mother_raw=mother_title)
        if seller_name:
            party = get_or_create_party(db, seller_name)
            link_parcel_party(db, parcel, party, role="seller")
        db.commit()
        # reload relationships (findings) for callers that render immediately
        db.refresh(audit)
    else:
        audit.id = uuid.uuid4()

    return AuditResult(audit=audit, findings=findings)


def load_report(db: Session, report_id: uuid.UUID) -> Optional[Audit]:
    return db.scalar(select(Audit).where(Audit.id == report_id).limit(1))


# --------------------------------------------------------------------------
# WhatsApp rendering
# --------------------------------------------------------------------------

_SEVERITY_EMOJI = {"critical": "\U0001f534", "warning": "\U0001f7e1", "info": "\U0001f7e2"}
_VERDICT_EMOJI = {"CLEAR": "\u2705", "REVIEW": "\u26a0\ufe0f", "HIGH_RISK": "\U0001f6ab"}


def format_whatsapp_report(
    audit: Audit, findings: list[Finding], *, base_url: Optional[str] = None
) -> str:
    """Short, scannable WhatsApp reply (stays well under the 4096 limit)."""
    lines: list[str] = [
        f"{_VERDICT_EMOJI.get(audit.verdict, '')} *SMARTEX Land Audit* \u2014 {audit.reference}",
        f"Parcel: {audit.parcel_number_raw}",
    ]
    if audit.mother_title:
        lines.append(f"Mother title: {audit.mother_title}")
    if audit.seller_name:
        lines.append(f"Name searched: {audit.seller_name}")
    lines.append(
        f"Verdict: *{audit.verdict}* (risk {audit.risk_score}/100) \u2014 "
        f"{audit.critical_count} critical, {audit.warning_count} warning"
    )
    lines.append("")

    if not findings:
        lines.append(
            "\u2705 No gazette trap, court case or encumbrance found in our public-records index."
        )
        lines.append(
            "_Signals covered: Kenya Gazette (s.33/s.73/NLC), cause lists, "
            "ELC judgments, mother-title charges & auctions._"
        )
    else:
        for f in findings[:5]:
            lines.append(f"{_SEVERITY_EMOJI.get(f.severity, '')} *{f.title}*")
            lines.append(f"   {_clip(f.detail, 260)}")
        if len(findings) > 5:
            lines.append(f"\u2026 and {len(findings) - 5} more finding(s) online.")

    base = (base_url or get_settings().base_url).rstrip("/")
    lines.append("")
    if audit.payment_status == "paid":
        lines.append(f"\U0001f4c4 Full report: {base}/verify/{audit.id}")
        lines.append(f"\U0001f50e PDF certificate: {base}/certificate/{audit.id}")
    else:
        lines.append(f"\U0001f4c4 Preview: {base}/verify/{audit.id}")
        lines.append(
            f"\U0001f4b3 Reply *PAY {audit.reference}* to unlock the QR-stamped "
            f"PDF certificate (KES {audit.price_kes:,.2f})."
        )
    lines.append("_Cross-checked against open public records \u2014 not a substitute "
                 "for an official Ardhisasa search._")
    return "\n".join(lines)


def format_help() -> str:
    return (
        "*SMARTEX Land Audit* \U0001f3e2\U0001f3f7\ufe0f\n"
        "WhatsApp a parcel number for a 3-second cross-check.\n\n"
        "*How to use*\n"
        "\u2022 `209/1234` \u2014 audit a parcel\n"
        "\u2022 `209/1234 | L.R. 9887 | MUMBUZI LTD` \u2014 parcel | mother title | seller/developer\n"
        "\u2022 `PAY SMA123ABC` \u2014 unlock your QR-stamped PDF certificate (M-Pesa)\n"
        "\u2022 `HELP` \u2014 this message\n\n"
        "*What we cross-check*\n"
        "\U0001f4dc Friday Kenya Gazette (s.33 lost titles, s.73 caution removals, "
        "L.R.\u2192Block conversions, NLC acquisitions)\n"
        "\u2696\ufe0f Judiciary cause lists + ELC/superior court judgments\n"
        "\U0001f3e6 Mother-title charges, auctions & encumbrances\n"
        "\U0001f50d Fuzzy seller/developer name matching (pg_trgm)"
    )


def extract_parcel_query(text: str) -> tuple[str, Optional[str], Optional[str]]:
    """Parse ``"<parcel> | <mother title> | <seller>"`` from a WhatsApp message.

    Returns ``(parcel_number, mother_title, seller_name)`` — parcel may be ``""``
    when the message is not a parcel query.
    """
    parts = [p.strip() for p in text.split("|")]
    first = parts[0] if parts else ""
    mother = parts[1] if len(parts) > 1 and parts[1] else None
    seller = parts[2] if len(parts) > 2 and parts[2] else None

    # Sniff a parcel number out of the first segment
    # ("audit LR 209/1234 please" -> "209/1234"); the pipe grammar
    # ("<parcel> | <mother title> | <seller>") is parsed positionally above.
    m = re.search(
        r"(?:L\.?\s?R\.?\s*(?:NO\.?)?\s*)?"
        r"(\d{2,6}\s*/\s*\d{2,8}(?:\s*/\s*\d{1,4})?)",
        first,
        re.IGNORECASE,
    )
    parcel = m.group(1) if m else ""
    return parcel, mother, seller
