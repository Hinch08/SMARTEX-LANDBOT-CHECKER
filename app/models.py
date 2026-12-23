"""SQLAlchemy 2.0 ORM models — normalized (3NF) schema.

Key rules enforced here:
* money is always ``NUMERIC``/``decimal.Decimal`` (never FLOAT);
* identifiers are stored twice: ``*_raw`` (as scraped) + ``*_norm``
  (canonical form produced by :func:`app.services.audit_engine.normalize_parcel`);
* fuzzy matching uses ``pg_trgm`` indexes on ``parties_text`` (GIN trgm_ops).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()


# --------------------------------------------------------------------------
# Gazette / court / encumbrance vocabulary (shared CHECK constraints)
# --------------------------------------------------------------------------
GAZETTE_NOTICE_TYPES = (
    "SECTION_33_LOST_TITLE",
    "SECTION_73_CAUTION_REMOVAL",
    "LR_BLOCK_CONVERSION",
    "NLC_COMPULSORY_ACQUISITION",
    "OTHER",
)
SEVERITIES = ("info", "warning", "critical")
VERDICTS = ("CLEAR", "REVIEW", "HIGH_RISK")
PAYMENT_STATUSES = ("pending", "paid", "failed")
CASE_SOURCES = ("causelist", "kenyalaw", "manual")


class Parcel(Base):
    """A parcel of land (daughter plot) and its optional mother title."""

    __tablename__ = "parcels"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    parcel_number_raw: Mapped[str] = mapped_column(String(160))
    parcel_number_norm: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    county: Mapped[Optional[str]] = mapped_column(String(80))
    registry: Mapped[Optional[str]] = mapped_column(String(120))
    area_sqm: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2))
    # Self-reference: subdivided daughter plots point at their mother title.
    mother_parcel_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("parcels.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_from: Mapped[Optional[str]] = mapped_column(String(40))  # whatsapp|scraper|manual
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    mother: Mapped[Optional["Parcel"]] = relationship(
        "Parcel", remote_side=[id], lazy="selectin"
    )
    encumbrances: Mapped[list["Encumbrance"]] = relationship(
        back_populates="parcel", cascade="all, delete-orphan", lazy="selectin"
    )


class Party(Base):
    """Seller / developer / bank / agency — name-based identity."""

    __tablename__ = "parties"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    name_raw: Mapped[str] = mapped_column(String(300))
    name_norm: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(40), default="unknown")  # person|company|bank|agency|unknown
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ParcelParty(Base):
    """Associative table: which party plays which role on which parcel."""

    __tablename__ = "parcel_parties"
    __table_args__ = (
        UniqueConstraint("parcel_id", "party_id", "role", name="uq_parcel_party_role"),
    )

    parcel_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("parcels.id", ondelete="CASCADE"), primary_key=True
    )
    party_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("parties.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(40), primary_key=True)  # seller|developer|chargee|beneficiary
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class GazetteNotice(Base):
    """A notice parsed out of a Friday *Kenya Gazette* PDF."""

    __tablename__ = "gazette_notices"
    __table_args__ = (
        UniqueConstraint(
            "pdf_sha256",
            "page_no",
            "lr_number_norm",
            name="uq_gazette_notice_identity",
        ),
        CheckConstraint(
            f"notice_type IN {GAZETTE_NOTICE_TYPES}",
            name="ck_gazette_notice_type",
        ),
        Index(
            "idx_gazette_parties_trgm",
            "parties_text",
            postgresql_using="gin",
            postgresql_ops={"parties_text": "gin_trgm_ops"},
        ),
        Index(
            "idx_gazette_lr_trgm",
            "lr_number_norm",
            postgresql_using="gin",
            postgresql_ops={"lr_number_norm": "gin_trgm_ops"},
        ),
        Index("idx_gazette_date", "gazette_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    gazette_date: Mapped[Optional[date]] = mapped_column(Date)
    gazette_number: Mapped[Optional[str]] = mapped_column(String(80))
    notice_type: Mapped[str] = mapped_column(String(48), default="OTHER")
    lr_number_raw: Mapped[Optional[str]] = mapped_column(String(160))
    lr_number_norm: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    parties_text: Mapped[Optional[str]] = mapped_column(Text)  # pg_trgm fuzzy matching target
    body_excerpt: Mapped[Optional[str]] = mapped_column(Text)
    source_url: Mapped[Optional[str]] = mapped_column(Text)
    pdf_url: Mapped[Optional[str]] = mapped_column(Text)
    pdf_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    page_no: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class CourtCase(Base):
    """Judiciary cause-list entry or a ``new.kenyalaw.org`` judgment."""

    __tablename__ = "court_cases"
    __table_args__ = (
        # Named so ``ON CONFLICT (constraint="uq_court_case_fingerprint")`` in
        # the workers resolves against both schema.sql and metadata.create_all().
        UniqueConstraint("fingerprint", name="uq_court_case_fingerprint"),
        CheckConstraint(
            f"source IN {CASE_SOURCES}",
            name="ck_court_case_source",
        ),
        Index(
            "idx_court_parties_trgm",
            "parties_text",
            postgresql_using="gin",
            postgresql_ops={"parties_text": "gin_trgm_ops"},
        ),
        Index(
            "idx_court_subject_lr_trgm",
            "subject_lr_norm",
            postgresql_using="gin",
            postgresql_ops={"subject_lr_norm": "gin_trgm_ops"},
        ),
        Index("idx_court_case_number", "case_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)  # sha1(source|case|date|url)
    source: Mapped[str] = mapped_column(String(24), default="causelist", nullable=False)
    court: Mapped[Optional[str]] = mapped_column(String(120))
    case_number: Mapped[str] = mapped_column(String(80), nullable=False)
    case_type: Mapped[Optional[str]] = mapped_column(String(120))
    case_status: Mapped[Optional[str]] = mapped_column(String(80))  # pending|hearing|judgment|disposed
    filing_date: Mapped[Optional[date]] = mapped_column(Date)
    doc_date: Mapped[Optional[date]] = mapped_column(Date)  # cause-list date / judgment date
    parties_text: Mapped[Optional[str]] = mapped_column(Text)  # pg_trgm target
    subject_lr_raw: Mapped[Optional[str]] = mapped_column(String(160))
    subject_lr_norm: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    summary: Mapped[Optional[str]] = mapped_column(Text)
    source_url: Mapped[Optional[str]] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Encumbrance(Base):
    """Charge / auction / compulsory acquisition attaching to a parcel or its
    mother title (bank loans and auctions that follow subdivided daughter plots).
    """

    __tablename__ = "encumbrances"
    __table_args__ = (
        CheckConstraint(
            "encumbrance_type IN "
            "('charge','extension_of_charge','auction','cession','"
            "compulsory_acquisition','caution','other')",
            name="ck_encumbrance_type",
        ),
        Index("idx_encumbrance_lr_trgm", "lr_number_norm",
              postgresql_using="gin", postgresql_ops={"lr_number_norm": "gin_trgm_ops"}),
        Index("idx_encumbrance_mother_trgm", "mother_lr_norm",
              postgresql_using="gin", postgresql_ops={"mother_lr_norm": "gin_trgm_ops"}),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    parcel_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("parcels.id", ondelete="SET NULL"), nullable=True
    )
    lr_number_raw: Mapped[Optional[str]] = mapped_column(String(160))
    lr_number_norm: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    mother_lr_norm: Mapped[Optional[str]] = mapped_column(String(160))
    encumbrance_type: Mapped[str] = mapped_column(String(32), default="charge", nullable=False)
    lender_name: Mapped[Optional[str]] = mapped_column(String(300))
    parties_text: Mapped[Optional[str]] = mapped_column(Text)
    # NUMERIC only — never FLOAT.
    amount_kes: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2))
    instrument_date: Mapped[Optional[date]] = mapped_column(Date)
    auction_date: Mapped[Optional[date]] = mapped_column(Date)
    source: Mapped[Optional[str]] = mapped_column(String(40))
    source_url: Mapped[Optional[str]] = mapped_column(Text)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    parcel: Mapped[Optional[Parcel]] = relationship(back_populates="encumbrances")


class Audit(Base):
    """One paid/unpaid WhatsApp audit request — the tamper-proof certificate."""

    __tablename__ = "audits"
    __table_args__ = (
        CheckConstraint(
            f"verdict IN {VERDICTS}", name="ck_audit_verdict"
        ),
        CheckConstraint(
            f"payment_status IN {PAYMENT_STATUSES}", name="ck_audit_payment_status"
        ),
        Index("idx_audit_parcel_norm", "parcel_number_norm"),
        Index("idx_audit_phone", "phone_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    reference: Mapped[str] = mapped_column(String(16), unique=True, index=True)  # M-Pesa account ref
    phone_number: Mapped[Optional[str]] = mapped_column(String(24))
    parcel_number_raw: Mapped[str] = mapped_column(String(160))
    parcel_number_norm: Mapped[str] = mapped_column(String(160), nullable=False)
    mother_title: Mapped[Optional[str]] = mapped_column(String(160))
    mother_title_norm: Mapped[Optional[str]] = mapped_column(String(160))
    seller_name: Mapped[Optional[str]] = mapped_column(String(300))
    verdict: Mapped[str] = mapped_column(String(16), default="CLEAR", nullable=False)
    risk_score: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    findings_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    critical_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    warning_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # NUMERIC only — never FLOAT.
    price_kes: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    payment_status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    pdf_sha256: Mapped[Optional[str]] = mapped_column(String(64))  # tamper-proof digest
    pdf_issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    findings: Mapped[list["AuditFinding"]] = relationship(
        back_populates="audit",
        cascade="all, delete-orphan",
        order_by="AuditFinding.severity_rank",
        lazy="selectin",
    )


class AuditFinding(Base):
    """A single signal surfaced by the unified cross-check."""

    __tablename__ = "audit_findings"
    __table_args__ = (
        CheckConstraint(
            f"severity IN {SEVERITIES}", name="ck_finding_severity"
        ),
        Index("idx_finding_report", "report_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audits.id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)  # gazette|court_case|encumbrance|party_match
    severity: Mapped[str] = mapped_column(String(16), default="info", nullable=False)
    # Higher = worse; used to order Audit.findings (critical first).
    severity_rank: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    detail: Mapped[Optional[str]] = mapped_column(Text)
    source_ref: Mapped[Optional[str]] = mapped_column(Text)
    matched_on: Mapped[Optional[str]] = mapped_column(String(64))  # parcel|party|parcel+party
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    audit: Mapped[Audit] = relationship(back_populates="findings")


class MpesaTransaction(Base):
    """STK Push lifecycle — amounts are NUMERIC/Decimal, never float."""

    __tablename__ = "mpesa_transactions"
    __table_args__ = (
        CheckConstraint(
            f"status IN {PAYMENT_STATUSES}", name="ck_mpesa_status"
        ),
        Index("idx_mpesa_reference", "account_reference"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    checkout_request_id: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    merchant_request_id: Mapped[Optional[str]] = mapped_column(String(120))
    account_reference: Mapped[Optional[str]] = mapped_column(String(32))
    report_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audits.id", ondelete="SET NULL"), nullable=True
    )
    phone_number: Mapped[Optional[str]] = mapped_column(String(24))
    amount_kes: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    result_code: Mapped[Optional[int]] = mapped_column(Integer)
    result_desc: Mapped[Optional[str]] = mapped_column(String(300))
    raw_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WhatsAppMessage(Base):
    """Inbound WhatsApp idempotency ledger (Meta may redeliver events)."""

    __tablename__ = "whatsapp_messages"
    __table_args__ = (
        CheckConstraint(
            "status IN ('received','processed','failed')",
            name="ck_whatsapp_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    wamid: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    phone_number: Mapped[Optional[str]] = mapped_column(String(24))
    message_type: Mapped[Optional[str]] = mapped_column(String(32))
    text_body: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="received", nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text)
    report_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audits.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class ScrapeRun(Base):
    """Audit trail for every background worker execution."""

    __tablename__ = "scrape_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running','ok','partial','failed')",
            name="ck_scrape_run_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=new_uuid
    )
    worker: Mapped[str] = mapped_column(String(48), nullable=False)  # gazette|causelist|kenyalaw
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    items_found: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_updated: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[Optional[str]] = mapped_column(Text)
    meta: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB)  # pdf hashes, urls, CLI args
