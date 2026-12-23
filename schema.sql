-- =====================================================================
-- Smartex East Africa Systems — PostgreSQL schema (3NF)
-- Source of truth for v1; mirror of app/models.py (SQLAlchemy 2.0).
--
--   psql "$DATABASE_URL" -f schema.sql
--
-- Requirements: PostgreSQL 14+ (gen_random_uuid()), pg_trgm extension.
-- Rules: money is NUMERIC(14,2) — never FLOAT; every searchable identifier
--        exists twice (*_raw scraped value, *_norm canonical value).
-- =====================================================================

BEGIN;

CREATE EXTENSION IF NOT EXISTS pg_trgm;   -- fuzzy parties_text / L.R. matching
CREATE EXTENSION IF NOT EXISTS pgcrypto;  -- gen_random_uuid()

-- ---------------------------------------------------------------------
-- 1. Parcels & parties
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS parcels (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    parcel_number_raw  VARCHAR(160)  NOT NULL,
    parcel_number_norm VARCHAR(160)  NOT NULL,
    county             VARCHAR(80),
    registry           VARCHAR(120),
    area_sqm           NUMERIC(14,2),                 -- never FLOAT
    mother_parcel_id   UUID,                          -- FK added below (self ref)
    created_from       VARCHAR(40),                   -- whatsapp|scraper|manual
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_parcel_number_norm ON parcels (parcel_number_norm);
CREATE INDEX IF NOT EXISTS idx_parcel_number_trgm
    ON parcels USING gin (parcel_number_norm gin_trgm_ops);

CREATE TABLE IF NOT EXISTS parties (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_raw   VARCHAR(300) NOT NULL,
    name_norm  VARCHAR(300) NOT NULL UNIQUE,
    kind       VARCHAR(40)  NOT NULL DEFAULT 'unknown',  -- person|company|bank|agency|unknown
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_party_name_trgm ON parties USING gin (name_norm gin_trgm_ops);

CREATE TABLE IF NOT EXISTS parcel_parties (
    parcel_id  UUID NOT NULL REFERENCES parcels(id)  ON DELETE CASCADE,
    party_id   UUID NOT NULL REFERENCES parties(id)  ON DELETE CASCADE,
    role       VARCHAR(40) NOT NULL,                   -- seller|developer|chargee|beneficiary
    linked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (parcel_id, party_id, role)
);
CREATE INDEX IF NOT EXISTS idx_parcel_parties_party ON parcel_parties (party_id);

ALTER TABLE parcels
    DROP CONSTRAINT IF EXISTS fk_parcel_mother;
ALTER TABLE parcels
    ADD CONSTRAINT fk_parcel_mother
    FOREIGN KEY (mother_parcel_id) REFERENCES parcels(id) ON DELETE SET NULL;

-- ---------------------------------------------------------------------
-- 2. Friday Kenya Gazette traps (s.33 / s.73 / L.R.->Block / NLC)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gazette_notices (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    gazette_date    DATE,
    gazette_number  VARCHAR(80),
    notice_type     VARCHAR(48) NOT NULL DEFAULT 'OTHER'
                    CHECK (notice_type IN ('SECTION_33_LOST_TITLE',
                                           'SECTION_73_CAUTION_REMOVAL',
                                           'LR_BLOCK_CONVERSION',
                                           'NLC_COMPULSORY_ACQUISITION',
                                           'OTHER')),
    lr_number_raw   VARCHAR(160),
    lr_number_norm  VARCHAR(160) NOT NULL DEFAULT '',
    parties_text    TEXT,                              -- pg_trgm fuzzy target
    body_excerpt    TEXT,
    source_url      TEXT,
    pdf_url         TEXT,
    pdf_sha256      VARCHAR(64) NOT NULL,
    page_no         INTEGER NOT NULL DEFAULT 1,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_gazette_notice_identity
        UNIQUE (pdf_sha256, page_no, lr_number_norm)
);
CREATE INDEX IF NOT EXISTS idx_gazette_parties_trgm
    ON gazette_notices USING gin (parties_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_gazette_lr_trgm
    ON gazette_notices USING gin (lr_number_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_gazette_date ON gazette_notices (gazette_date DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_gazette_type  ON gazette_notices (notice_type);

-- ---------------------------------------------------------------------
-- 3. Court cases: cause lists + published judgments
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS court_cases (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    fingerprint      VARCHAR(64) NOT NULL,             -- sha1(source|case|date|url)
    CONSTRAINT uq_court_case_fingerprint UNIQUE (fingerprint),
    source           VARCHAR(24) NOT NULL DEFAULT 'causelist'
                     CHECK (source IN ('causelist','kenyalaw','manual')),
    court            VARCHAR(120),
    case_number      VARCHAR(80) NOT NULL,
    case_type        VARCHAR(120),
    case_status      VARCHAR(80),                      -- pending|hearing|judgment|disposed
    filing_date      DATE,
    doc_date         DATE,                             -- cause-list date / judgment date
    parties_text     TEXT,                             -- pg_trgm fuzzy target
    subject_lr_raw   VARCHAR(160),
    subject_lr_norm  VARCHAR(160) NOT NULL DEFAULT '',
    summary          TEXT,
    source_url       TEXT,
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_court_parties_trgm
    ON court_cases USING gin (parties_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_court_subject_lr_trgm
    ON court_cases USING gin (subject_lr_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_court_case_number ON court_cases (case_number);
CREATE INDEX IF NOT EXISTS idx_court_doc_date    ON court_cases (doc_date DESC NULLS LAST);

-- ---------------------------------------------------------------------
-- 4. Encumbrances — bank loans, auctions, NLC acquisitions.
--    Attached either to the parcel itself or to its MOTHER TITLE, so a
--    charge on the parent follows every subdivided daughter plot.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS encumbrances (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    parcel_id         UUID REFERENCES parcels(id) ON DELETE SET NULL,
    lr_number_raw     VARCHAR(160),
    lr_number_norm    VARCHAR(160) NOT NULL DEFAULT '',
    mother_lr_norm    VARCHAR(160),
    encumbrance_type  VARCHAR(32) NOT NULL DEFAULT 'charge'
                      CHECK (encumbrance_type IN ('charge','extension_of_charge','auction',
                                                  'cession','compulsory_acquisition',
                                                  'caution','other')),
    lender_name       VARCHAR(300),
    parties_text      TEXT,
    amount_kes        NUMERIC(14,2),                   -- MONEY: NUMERIC, never FLOAT
    instrument_date   DATE,
    auction_date      DATE,
    source            VARCHAR(40),
    source_url        TEXT,
    notes             TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_encumbrance_lr_trgm
    ON encumbrances USING gin (lr_number_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_encumbrance_mother_trgm
    ON encumbrances USING gin (mother_lr_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_encumbrance_parties_trgm
    ON encumbrances USING gin (parties_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_encumbrance_parcel ON encumbrances (parcel_id);

-- ---------------------------------------------------------------------
-- 5. Audits (reports) + findings
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audits (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    reference           VARCHAR(16) NOT NULL UNIQUE,   -- e.g. SMA1A2B3C (M-Pesa account ref)
    phone_number        VARCHAR(24),
    parcel_number_raw   VARCHAR(160) NOT NULL,
    parcel_number_norm  VARCHAR(160) NOT NULL,
    mother_title        VARCHAR(160),
    mother_title_norm   VARCHAR(160),
    seller_name         VARCHAR(300),
    verdict             VARCHAR(16) NOT NULL DEFAULT 'CLEAR'
                        CHECK (verdict IN ('CLEAR','REVIEW','HIGH_RISK')),
    risk_score          INTEGER NOT NULL DEFAULT 0,
    findings_count      INTEGER NOT NULL DEFAULT 0,
    critical_count      INTEGER NOT NULL DEFAULT 0,
    warning_count       INTEGER NOT NULL DEFAULT 0,
    price_kes           NUMERIC(14,2) NOT NULL DEFAULT 0.00,   -- MONEY: NUMERIC
    payment_status      VARCHAR(16) NOT NULL DEFAULT 'pending'
                        CHECK (payment_status IN ('pending','paid','failed')),
    paid_at             TIMESTAMPTZ,
    pdf_sha256          VARCHAR(64),                   -- tamper-proof digest
    pdf_issued_at       TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_audit_parcel_norm ON audits (parcel_number_norm);
CREATE INDEX IF NOT EXISTS idx_audit_phone       ON audits (phone_number);
CREATE INDEX IF NOT EXISTS idx_audit_reference   ON audits (reference);

CREATE TABLE IF NOT EXISTS audit_findings (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    report_id     UUID NOT NULL REFERENCES audits(id) ON DELETE CASCADE,
    category      VARCHAR(32) NOT NULL,                -- gazette|court_case|encumbrance|party_match
    severity      VARCHAR(16) NOT NULL DEFAULT 'info'
                  CHECK (severity IN ('info','warning','critical')),
    severity_rank INTEGER NOT NULL DEFAULT 0,
    title         VARCHAR(300) NOT NULL,
    detail        TEXT,
    source_ref    TEXT,
    matched_on    VARCHAR(64),                         -- parcel|party|parcel+party
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_finding_report ON audit_findings (report_id);
CREATE INDEX IF NOT EXISTS idx_finding_severity
    ON audit_findings (report_id, severity_rank DESC);

-- ---------------------------------------------------------------------
-- 6. M-Pesa (amounts NUMERIC) + WhatsApp idempotency ledger
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS mpesa_transactions (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    checkout_request_id  VARCHAR(120) NOT NULL UNIQUE,
    merchant_request_id  VARCHAR(120),
    account_reference    VARCHAR(32),
    report_id            UUID REFERENCES audits(id) ON DELETE SET NULL,
    phone_number         VARCHAR(24),
    amount_kes           NUMERIC(14,2),                -- MONEY: NUMERIC, never FLOAT
    status               VARCHAR(16) NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending','paid','failed')),
    result_code          INTEGER,
    result_desc          VARCHAR(300),
    raw_payload          JSONB,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_mpesa_reference ON mpesa_transactions (account_reference);
CREATE INDEX IF NOT EXISTS idx_mpesa_payload   ON mpesa_transactions USING gin (raw_payload);

CREATE TABLE IF NOT EXISTS whatsapp_messages (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    wamid         VARCHAR(80) NOT NULL UNIQUE,         -- Meta idempotency key
    phone_number  VARCHAR(24),
    message_type  VARCHAR(32),
    text_body     TEXT,
    status        VARCHAR(16) NOT NULL DEFAULT 'received'
                  CHECK (status IN ('received','processed','failed')),
    error         TEXT,
    report_id     UUID REFERENCES audits(id) ON DELETE SET NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_whatsapp_phone ON whatsapp_messages (phone_number);

-- ---------------------------------------------------------------------
-- 7. Scraper run log (one row per cron execution)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS scrape_runs (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    worker        VARCHAR(48) NOT NULL,                -- gazette|causelist|kenyalaw
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    status        VARCHAR(16) NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running','ok','partial','failed')),
    items_found   INTEGER NOT NULL DEFAULT 0,
    items_new     INTEGER NOT NULL DEFAULT 0,
    items_updated INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    meta          JSONB
);
CREATE INDEX IF NOT EXISTS idx_scrape_runs_worker ON scrape_runs (worker, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_scrape_runs_meta   ON scrape_runs USING gin (meta);

-- ---------------------------------------------------------------------
-- 8. Dashboard view: every open signal joined to the parcel it affects
-- ---------------------------------------------------------------------
CREATE OR REPLACE VIEW v_audit_signals AS
SELECT 'gazette'::TEXT          AS signal_kind,
       g.id                     AS signal_id,
       g.notice_type            AS signal_type,
       g.lr_number_norm         AS parcel_norm,
       g.parties_text           AS parties_text,
       g.gazette_date           AS signal_date,
       g.source_url             AS source_url,
       g.body_excerpt           AS detail
FROM gazette_notices g
UNION ALL
SELECT 'court_case', c.id, c.case_status, c.subject_lr_norm, c.parties_text,
       c.doc_date, c.source_url, c.summary
FROM court_cases c
UNION ALL
SELECT 'encumbrance', e.id, e.encumbrance_type, e.lr_number_norm, e.parties_text,
       COALESCE(e.auction_date, e.instrument_date, e.created_at::DATE), e.source_url, e.notes
FROM encumbrances e;

COMMIT;

-- =====================================================================
-- Suggested cron (UTC) — scrapers only; FastAPI never scrapes:
--
--   # Friday Kenya Gazette, 20:15 EAT (17:15 UTC)
--   15 17 * * 5  cd /srv/smartex && .venv/bin/python -m app.scrapers.gazette_worker
--   # Judiciary cause lists every hour
--   *  *  *  *  cd /srv/smartex && .venv/bin/python -m app.scrapers.causelist_worker
--   # Kenya Law judgments nightly
--   30 22 * * *  cd /srv/smartex && .venv/bin/python -m app.scrapers.kenyalaw_worker --parcel-all
-- =====================================================================
