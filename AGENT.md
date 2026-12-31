# AGENT.md — Smartex East Africa Systems

WhatsApp-first automated land due-diligence & litigation watchdog for Kenya
(designed for regional expansion: `KE`, `UG`, `TZ`).

This file is the operating manual for any AI agent (or engineer) working in
this repository. **Read §2 before writing any code.**

---

## 1. What the product does

A buyer, conveyancing lawyer or SACCO loan officer sends a **parcel number**
(and optionally a **mother title** and/or **seller/developer name**) on
WhatsApp and gets a ~3-second cross-check across open public legal records:

| # | Signal | Source table | Worker that fills it |
|---|--------|--------------|----------------------|
| 1 | Friday *Kenya Gazette* traps: s.33 lost titles, s.73 caution removals, Nairobi `L.R.` → `Block` conversions, NLC compulsory acquisitions | `gazette_notices` | `app/scrapers/gazette_worker.py` |
| 2 | Court cases not yet registered as cautions: Judiciary cause lists + ELC/superior court judgments | `court_cases` | `app/scrapers/causelist_worker.py`, `app/scrapers/kenyalaw_worker.py` |
| 3 | Mother-title encumbrances (bank charges, auctions, cessions on the parent parcel) | `encumbrances` | imported/curated (see §6) |
| 4 | Fuzzy seller/developer name match | `parties_text` columns | `pg_trgm` (`word_similarity`) |

Optionally the user unlocks a **QR-stamped, tamper-proof PDF certificate**
(`GET /certificate/{report_id}`), paid for by **M-Pesa STK Push**.

---

## 2. CRITICAL architectural rules (never violate)

1. **Webhooks stay fast.** `app/main.py` may only:
   - verify the `X-Hub-Signature-256` HMAC,
   - run SQLAlchemy SELECT/INSERTs against PostgreSQL,
   - call the Meta Graph API / M-Pesa API to reply.
   **Never** import or invoke `playwright`, `pymupdf`/`fitz`, or any HTTP
   scraping from a webhook route. Meta requires an immediate `200 OK`.
   Slow work lives in `app/scrapers/*` and runs as scheduled CLI scripts.
2. **Money is never a float.** Use `decimal.Decimal` in Python and
   `NUMERIC(14,2)` in PostgreSQL (`amount_kes`, `price_kes`). JSON payloads
   are converted with `Decimal(str(value))`, never `float(...)`.
3. **`.env` and `*.pdf` are git-ignored** — already listed in `.gitignore`.
   Never commit credentials or generated certificates (they contain PII).
4. **Normalization is shared.** Anything that reads a parcel number must use
   `app.services.audit_engine.normalize_parcel()` (and `normalize_party()`),
   so scrapers and the audit engine produce identical `*_norm` keys.
5. **`pg_trgm` is mandatory** for name matching — keep the GIN indexes in
   `schema.sql` / `app/models.py` in sync.

---

## 3. Layout

```text
smartex-land-audit/
├── .env                    # secrets (git-ignored) — copy values into your own .env
├── .gitignore              # includes .env and *.pdf
├── schema.sql              # PostgreSQL DDL: source of truth for v1
├── AGENT.md                # this file
├── requirements.txt
└── app/
    ├── config.py           # pydantic-settings (BaseSettings) reading .env
    ├── db.py               # engine, SessionLocal, get_db / session_scope
    ├── models.py           # SQLAlchemy 2.0 ORM (3NF)
    ├── main.py             # FastAPI: /webhook, /twilio/webhook, /verify/{id}, /certificate/{id}, /mpesa/*
    ├── scrapers/
    │   ├── __init__.py     # get_logger() + record_run() (scrape_runs audit trail)
    │   ├── gazette_worker.py    # Friday Kenya Gazette PDF indexer (httpx + PyMuPDF)
    │   ├── causelist_worker.py  # Judiciary cause lists (Playwright Chromium)
    │   └── kenyalaw_worker.py   # ELC/superior judgments (pykenyalaw + httpx fallback)
    └── services/
        ├── audit_engine.py  # parcel normalization + unified SQL cross-check + scoring
        ├── pdf_report.py    # in-memory QR-stamped ReportLab certificate
        ├── whatsapp.py      # Graph API v27.0 sender + HMAC verification
        ├── twilio_whatsapp.py # Twilio REST sender + X-Twilio-Signature verification
        └── mpesa.py         # Daraja STK Push + provider-agnostic callback parsing
```

> `app/services/mpesa.py` is the only file added beyond the spec's structure;
> it keeps payment logic out of `main.py` while the M-Pesa **callback route**
> still lives in `main.py` as specified. `twilio_whatsapp.py` is the
> secondary (sandbox) channel: both channels share `_handle_inbound` /
> `run_audit`, only the signature scheme and outbound API differ.

---

## 4. Setup

```powershell
# 1. Python 3.11+
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium          # only needed for the cause-list worker

# 2. PostgreSQL 14+ with pg_trgm
createdb smartex_land_audit
psql -d smartex_land_audit -f schema.sql

# 3. Configure
copy .env.example .env   # or edit .env directly (already present)
#    DATABASE_URL, WHATSAPP_* and MPESA_* must be filled in for live messaging.

# 4. Run the API
uvicorn app.main:app --reload --port 8000
```

Alembic is in `requirements.txt`. `schema.sql` is authoritative for v1; to
start versioned migrations from it:

```powershell
alembic init alembic
# alembic/env.py -> target_metadata = Base.metadata (from app.db)
#                   render_as_batch = True
alembic revision --autogenerate -m "initial schema"
alembic upgrade head
```

Any schema change must be made in **both** `schema.sql` and `app/models.py`.

---

## 5. API surface

| Method | Route | Purpose |
|--------|-------|---------|
| GET | `/webhook` | Meta subscription verification (`hub.verify_token`) |
| POST | `/webhook` | Inbound WhatsApp messages — HMAC-verified, idempotent by `wamid` |
| POST | `/twilio/webhook` | Inbound WhatsApp via Twilio (form-encoded, `X-Twilio-Signature`, idempotent by `MessageSid`) |
| GET | `/verify/{report_id}` | Public report page (`?format=json`, `?sha256=` digest check) |
| GET | `/certificate/{report_id}` | QR-stamped PDF (HTTP `402` until paid when priced) |
| POST | `/mpesa/stkpush` | Initiate STK Push `{reference, phone_number}` |
| POST | `/mpesa/callback` | Daraja `ResultURL` **and** Pay Hero `callBackUrl` |
| GET | `/health` | liveness + DB ping |

### WhatsApp message grammar

```text
209/1234                                        -> audit a parcel
209/1234 | L.R. 9887 | MUMBUZI DEVELOPERS LTD    -> parcel | mother title | seller
PAY SMA1A2B3C                                   -> M-Pesa STK Push to unlock PDF
HELP                                            -> usage
```

### Audit scoring (in `audit_engine.run_audit`)

| Signal | Severity | Weight |
|--------|----------|--------|
| Gazette s.33 lost title | critical | 60 |
| NLC compulsory acquisition | critical | 55 |
| Bank auction on title/mother title | critical | 50 |
| Active court case | warning | 35 |
| Gazette s.73 caution removal | warning | 30 |
| Charge / extension of charge | warning | 25 |
| L.R. → Block conversion | info | 15 |
| Name-only match (no parcel hit) | warning | 15 |
| Closed/decided case | info | 10 |

Score = sum of weights, capped at 100.
`>= 60 → HIGH_RISK`, `>= 25 → REVIEW`, else `CLEAR`.

---

## 6. Running the scrapers (CLI / cron only)

```powershell
# Friday Kenya Gazette (defaults to the most recent Friday)
python -m app.scrapers.gazette_worker --date 2026-12-18
python -m app.scrapers.gazette_worker --pdf-url https://.../gazette.pdf --dry-run

# Judiciary cause lists (Playwright)
python -m app.scrapers.causelist_worker --court "Environment and Land Court" --max-details 25

# Kenya Law judgments for a specific parcel / party
python -m app.scrapers.kenyalaw_worker --parcel "209/1234"
python -m app.scrapers.kenyalaw_worker --query "Mumbuzi Limited" --limit 20
```

Every run writes a `scrape_runs` row (status, counts, error, JSONB meta with
PDF hashes). Suggested cron (EAT = UTC+3):

```cron
15 17 * * 5   cd /srv/smartex && .venv/bin/python -m app.scrapers.gazette_worker
*/30 * * * *  cd /srv/smartex && .venv/bin/python -m app.scrapers.causelist_worker
30 22 * * *   cd /srv/smartex && .venv/bin/python -m app.scrapers.kenyalaw_worker --query "land" --limit 25
```

`kenyalaw_worker` **requires** one of `--parcel` / `--query` (mutually
exclusive, `required=True`) — there is no `--parcel-all` flag. Per-parcel runs
are ad-hoc: `--parcel 209/1234`. The nightly cron casts a wide net instead.

`--force` re-indexes an already-seen Gazette PDF; `--save-pdf artifacts/`
archives downloaded PDFs (directory is git-ignored).

---

## 7. Payments

* Price comes from `REPORT_PRICE_KES` (default `200.00`, stored as `NUMERIC`).
* `POST /mpesa/callback` parses **both** Daraja (`Body.stkCallback`) and
  Pay Hero (`{status, reference, amount}`) shapes via `mpesa.parse_callback()`.
* On success: `mpesa_transactions.status = paid`, `audits.payment_status = paid`,
  and the buyer gets a WhatsApp message with the certificate link.
* The certificate PDF's SHA-256 is stored in `audits.pdf_sha256`; the QR code
  encodes `{base_url}/verify/{report_id}?sha256=<digest>` so anyone can
  re-verify a printed certificate against the live record.

---

## 8. Testing checklist

```powershell
# unit-ish: normalization + scoring (no DB needed)
python -c "from app.services.audit_engine import normalize_parcel as n; \
print(n('L.R. No. 209/1234'), n('nairobi block 3 / lr 01234'))"

# webhook signature
python -c "from app.services.whatsapp import verify_signature; \
print(verify_signature(b'{}', 'sha256=' + __import__('hmac').new(b'', b'{}', __import__('hashlib').sha256).hexdigest(), app_secret=''))"

# end-to-end (needs PostgreSQL + .env)
uvicorn app.main:app --port 8000
curl http://localhost:8000/health
curl -X POST http://localhost:8000/webhook -H "Content-Type: application/json" -d '{"entry":[]}'
```

When changing the webhook, always verify with Meta's **Graph API Webhook
Test** tool (validates `X-Hub-Signature-256` against `WHATSAPP_APP_SECRET`).

---

## 9. Regional expansion notes (UG, TZ)

* Keep `parcel_number_norm` country-agnostic — it is already a generic
  `LR/BLK` canonicalizer; add country-specific noise words to
  `_PARCEL_NOISE` in `audit_engine.py` rather than new columns.
* Gazette workers are per-country: add `--country KE` style flags and a
  `country` column only when a second gazette source is wired up.
* `verdict`/`severity` vocabulary is fixed by CHECK constraints — extend in
  **both** `schema.sql` and `models.py` if new verdicts are needed.
