"""Judiciary Cause List scraper (causelist.court.go.ke).

SCHEDULED CLI WORKER — Playwright lives here only; FastAPI never imports it
(spec §2: Meta requires a fast ``200 OK``).

Pipeline:
1. launch headless Chromium via Playwright (sync API);
2. load the cause-list page (optionally narrowed by court/date);
3. read every ``table`` row: case number, parties, court, hearing date;
4. optionally open each case detail page for the full parties block and any
   land reference (L.R. number) mentioned in the subject;
5. upsert into ``court_cases`` (identity = SHA-1 fingerprint) and record a
   ``scrape_runs`` row.

Usage::

    python -m app.scrapers.causelist_worker
    python -m app.scrapers.causelist_worker --court "Environment and Land Court"
    python -m app.scrapers.causelist_worker --date 2026-12-21 --max-details 25
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from datetime import date, datetime, timezone
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import CourtCase
from app.scrapers import get_logger, record_run
from app.services.audit_engine import normalize_parcel, normalize_party

log = get_logger("smartex.causelist")

# --- text patterns -------------------------------------------------------
LR_RE = re.compile(
    r"\bL\.?\s?R\.?\s*(?:NO\.?|NUMBER)?\s*[:\-]?\s*(\d{1,6}(?:\s*/\s*\d{1,8}){0,2})",
    re.IGNORECASE,
)
PARCEL_RE = re.compile(r"\b(\d{2,6}\s*/\s*\d{2,8}(?:\s*/\s*\d{1,4})?)\b")
# Case numbers: "ELC 123 of 2021", "HCC 447/2019", "E123/2024", "123/2021"
CASE_PATTERNS = [
    re.compile(r"\b([A-Z]{1,6}(?:[\s-][A-Z]{1,6})?\s*\d{1,4}\s*/\s*\d{4})\b"),
    re.compile(r"\b([A-Z]{1,6}\s*\d{1,4}\s+(?:of|OF)\s+\d{4})\b"),
    re.compile(r"\b(\d{1,4}\s*/\s*\d{4})\b"),
]
DATE_FORMATS = ["%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d/%m/%y"]
_VS_RE = re.compile(r"\b(v\.?|versus|vs)\b", re.IGNORECASE)


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _parse_date(text: str) -> Optional[date]:
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


def extract_case_number(row_text: str) -> Optional[str]:
    for pattern in CASE_PATTERNS:
        m = pattern.search(row_text.upper())
        if m:
            return _collapse(m.group(1))
    return None


def extract_subject_lr(*texts: str) -> tuple[Optional[str], str]:
    for text in texts:
        if not text:
            continue
        m = LR_RE.search(text) or PARCEL_RE.search(text)
        if m:
            raw = _collapse(m.group(1))
            return raw, normalize_parcel(raw)
    return None, ""


def fingerprint(source: str, case_number: str, doc_date: Optional[date], url: str) -> str:
    key = f"{source}|{case_number}|{doc_date.isoformat() if doc_date else ''}|{url}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Scraping
# --------------------------------------------------------------------------

def _row_to_record(cells: list[str], *, court_default: str, doc_date_default: Optional[date], source_url: str) -> Optional[dict[str, Any]]:
    row_text = " | ".join(cells)
    if not row_text.strip():
        return None
    case_number = extract_case_number(row_text)
    if not case_number:
        return None

    parties = next((c for c in cells if _VS_RE.search(c) and len(c) > 10), None)
    if parties is None:
        parties = max(cells, key=len, default="")

    court = court_default
    case_status = None
    hearing: Optional[date] = None
    for cell in cells:
        low = cell.lower()
        if any(k in low for k in ("court", "tribunal")) and len(cell) < 90:
            court = cell.strip()
        if any(k in low for k in ("pending", "hearing", "mention", "judgment", "disposed", "directions")):
            case_status = cell.strip()
        parsed = _parse_date(cell)
        if parsed and hearing is None:
            hearing = parsed

    subject_raw, subject_norm = extract_subject_lr(row_text)
    return {
        "case_number": case_number,
        "court": court,
        "parties_text": normalize_party(parties) or parties,
        "case_status": case_status,
        "doc_date": hearing or doc_date_default,
        "subject_lr_raw": subject_raw,
        "subject_lr_norm": subject_norm,
        "source_url": source_url,
        "fingerprint": fingerprint("causelist", case_number, hearing or doc_date_default, source_url),
    }


def scrape_causelist(
    *,
    court: Optional[str] = None,
    for_date: Optional[date] = None,
    headless: bool = True,
    max_details: int = 0,
) -> list[dict[str, Any]]:
    """Render the cause list with Chromium and harvest case rows."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    settings = get_settings()
    base = settings.causelist_base_url
    records: list[dict[str, Any]] = []
    seen_fps: set[str] = set()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent=settings.user_agent,
            viewport={"width": 1440, "height": 2200},
            locale="en-KE",
        )
        page = context.new_page()
        log.info("Opening %s", base)
        page.goto(base, wait_until="domcontentloaded", timeout=60_000)

        # Best-effort filtering: try a date picker / court select if present.
        if for_date:
            try:
                page.fill("input[type='date']", for_date.isoformat(), timeout=3000)
            except PlaywrightTimeout:
                try:
                    page.fill("input[name*='date']", for_date.strftime("%d/%m/%Y"), timeout=2000)
                except PlaywrightTimeout:
                    log.info("No date filter input found — scraping the default list")
        if court:
            try:
                page.select_option("select", label=re.compile(re.escape(court), re.I), timeout=3000)
            except PlaywrightTimeout:
                log.info("No court select matched '%s' — continuing", court)
        for selector in ("button[type='submit']", "input[type='submit']", "text=Search"):
            try:
                page.click(selector, timeout=1500)
                page.wait_for_load_state("domcontentloaded")
                break
            except PlaywrightTimeout:
                continue

        page.wait_for_selector("table", timeout=30_000)
        page.wait_for_timeout(1500)  # let XHR rows render

        doc_date_default = for_date
        court_default = court or _collapse(page.title()) or "Court"
        rows = page.query_selector_all("table tr")
        log.info("Found %s table rows", len(rows))

        detail_budget = max_details
        for row in rows:
            cells = [_collapse(c.inner_text()) for c in row.query_selector_all("td")]
            if not cells:
                continue  # header row
            link = row.query_selector("a[href]")
            source_url = base if link is None else link.get_attribute("href") or base
            if source_url.startswith("/"):
                source_url = base.rstrip("/") + source_url

            record = _row_to_record(
                cells,
                court_default=court_default,
                doc_date_default=doc_date_default,
                source_url=source_url,
            )
            if record is None or record["fingerprint"] in seen_fps:
                continue

            # Optional deep dive: fetch the case detail page for parties/L.R.
            if detail_budget > 0 and link is not None:
                detail_budget -= 1
                try:
                    page2 = context.new_page()
                    page2.goto(source_url, wait_until="domcontentloaded", timeout=30_000)
                    body = _collapse(page2.inner_text("body"))
                    page2.close()
                    raw_lr, norm_lr = extract_subject_lr(body)
                    if raw_lr:
                        record["subject_lr_raw"], record["subject_lr_norm"] = raw_lr, norm_lr
                    m_party = re.search(
                        r"(?:BETWEEN|PARTIES|PLAINTIFFS?)\s*[:\-]?\s*(.{20,300}?)(?:\bAND\b|DEFENDANT)",
                        body,
                        re.IGNORECASE,
                    )
                    if m_party:
                        record["parties_text"] = normalize_party(m_party.group(1)) or record["parties_text"]
                    record["summary"] = body[:4000]
                except Exception as exc:  # detail page is optional
                    log.warning("detail fetch failed for %s: %s", source_url, exc)

            seen_fps.add(record["fingerprint"])
            records.append(record)

        browser.close()
    return records


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def run(
    *,
    court: Optional[str] = None,
    for_date: Optional[date] = None,
    headless: bool = True,
    max_details: int = 0,
    dry_run: bool = False,
) -> int:
    started = datetime.now(timezone.utc)
    meta = {
        "court": court,
        "date": for_date.isoformat() if for_date else None,
        "max_details": max_details,
        "dry_run": dry_run,
    }
    try:
        records = scrape_causelist(
            court=court, for_date=for_date, headless=headless, max_details=max_details
        )
    except Exception as exc:
        log.exception("cause-list scrape failed")
        with session_scope() as db:
            record_run(db, "causelist", started_at=started, status="failed",
                       error=str(exc)[:2000], meta=meta)
        return 1

    if dry_run:
        for rec in records[:30]:
            log.info("[dry-run] %s | %s | %s | %s",
                     rec["case_number"], rec["court"], rec["parties_text"][:70], rec["subject_lr_norm"])
        with session_scope() as db:
            record_run(db, "causelist", started_at=started, status="ok",
                       items_found=len(records), meta=meta)
        return 0

    with session_scope() as db:
        found, new = _upsert(db, records)
        record_run(db, "causelist", started_at=started, status="ok",
                   items_found=found, items_new=new, meta=meta)
    log.info("cause list: %s rows, %s new", found, new)
    return 0


def _upsert(db: Session, records: list[dict[str, Any]]) -> tuple[int, int]:
    """Insert-or-update using the SHA-1 fingerprint unique constraint."""
    found = new = 0
    for rec in records:
        found += 1
        values = {
            "source": "causelist",
            "fingerprint": rec["fingerprint"],
            "case_number": rec["case_number"],
            "court": rec["court"],
            "case_status": rec.get("case_status"),
            "parties_text": rec.get("parties_text"),
            "subject_lr_raw": rec.get("subject_lr_raw"),
            "subject_lr_norm": rec.get("subject_lr_norm") or "",
            "doc_date": rec.get("doc_date"),
            "filing_date": rec.get("doc_date"),
            "source_url": rec.get("source_url"),
            "summary": rec.get("summary"),
        }
        ins = pg_insert(CourtCase).values(**values)
        stmt = (
            ins.on_conflict_do_update(
                constraint="uq_court_case_fingerprint",
                set_={
                    # SQLAlchemy 2.0: `excluded` is an attribute of the insert
                    # statement (the row we tried to insert).
                    "parties_text": ins.excluded.parties_text,
                    "case_status": ins.excluded.case_status,
                    "court": ins.excluded.court,
                    "subject_lr_raw": ins.excluded.subject_lr_raw,
                    "subject_lr_norm": ins.excluded.subject_lr_norm,
                    "summary": ins.excluded.summary,
                    "last_seen_at": func.now(),
                },
            )
            .returning(CourtCase.id, CourtCase.first_seen_at, CourtCase.last_seen_at)
        )
        row = db.execute(stmt).first()
        if row is not None and row[1] == row[2]:
            new += 1
    db.commit()
    return found, new


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.scrapers.causelist_worker",
        description="Scrape Judiciary cause lists into court_cases.",
    )
    p.add_argument("--court", help="Filter by court name, e.g. 'Environment and Land Court'")
    p.add_argument("--date", help="Cause list date YYYY-MM-DD")
    p.add_argument("--max-details", type=int, default=0,
                   help="Open N case detail pages for full parties/L.R. (slow)")
    p.add_argument("--headed", action="store_true", help="Show the browser window")
    p.add_argument("--dry-run", action="store_true", help="Scrape but do not write")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    for_date = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else None
    return run(
        court=args.court,
        for_date=for_date,
        headless=not args.headed,
        max_details=args.max_details,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
