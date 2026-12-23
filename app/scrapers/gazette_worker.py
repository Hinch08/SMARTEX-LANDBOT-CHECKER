"""Friday *Kenya Gazette* PDF indexer (new.kenyalaw.org/gazettes).

SCHEDULED CLI WORKER — never imported by FastAPI routes (spec §2).

Pipeline:
1. resolve the target Gazette date (defaults to the most recent Friday);
2. discover the issue's PDF link(s) on the listing page;
3. download the PDF with ``httpx`` (in memory, optional ``--save-pdf``);
4. compute SHA-256 and skip re-indexing an already-seen issue unless ``--force``;
5. extract text per page with PyMuPDF (``fitz``);
6. segment notices and classify them:
   * ``SECTION_33_LOST_TITLE``      — s.33 "lost title" traps
   * ``SECTION_73_CAUTION_REMOVAL`` — s.73 caution removals
   * ``LR_BLOCK_CONVERSION``        — Nairobi L.R. -> Block conversions
   * ``NLC_COMPULSORY_ACQUISITION`` — National Land Commission acquisitions
7. upsert into ``gazette_notices`` and record a ``scrape_runs`` row.

Usage::

    python -m app.scrapers.gazette_worker                  # last Friday
    python -m app.scrapers.gazette_worker --date 2026-12-18
    python -m app.scrapers.gazette_worker --pdf-url https://.../gazette.pdf
    python -m app.scrapers.gazette_worker --force --save-pdf artifacts/
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import fitz  # PyMuPDF
import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import GazetteNotice
from app.scrapers import get_logger, record_run
from app.services.audit_engine import normalize_parcel, normalize_party

log = get_logger("smartex.gazette")

# Segment a page into individual notices.
_NOTICE_SPLIT = re.compile(
    r"\n\s*(?=RE\s*:|IN THE MATTER OF|NOTICE IS HEREBY GIVEN|TAKE NOTICE|"
    r"WHEREAS\s|TAKE\s+NOTICE\s+THAT)",
    re.IGNORECASE,
)
# L.R. references: "L.R. 209/1234", "L.R. No. 9887", "LR 209/1234/5"
LR_RE = re.compile(
    r"\bL\.?\s?R\.?\s*(?:NO\.?|NUMBER)?\s*[:\-]?\s*"
    r"(\d{1,6}(?:\s*/\s*\d{1,8}){0,2})",
    re.IGNORECASE,
)
# Bare parcel numbers: "209/1234", "14502/201"
PARCEL_RE = re.compile(r"\b(\d{2,6}\s*/\s*\d{2,8}(?:\s*/\s*\d{1,4})?)\b")
_BLOCK_RE = re.compile(r"\bBLOCK\s*#?\s*(\d{1,4})\b", re.IGNORECASE)
_GAZETTE_NO_RE = re.compile(
    r"(?:kenya\s+)?gazette\s+(?:supplement\s+)?no\.?\s*(\d+)", re.IGNORECASE
)
_DATE_IN_TEXT = re.compile(
    r"(?:dated|published|issued)?\s*"
    r"(\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+\d{4})",
    re.IGNORECASE,
)

_HTML_ANCHOR = re.compile(r"<a\s[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)


# --------------------------------------------------------------------------
# Date helpers
# --------------------------------------------------------------------------

def last_friday(on: Optional[date] = None) -> date:
    """Kenya Gazette issues publish on Fridays."""
    d = on or datetime.now(timezone.utc).date()
    days_ahead = (d.weekday() - 4) % 7  # Friday == 4
    candidate = d - timedelta(days=days_ahead)
    return candidate


def _date_forms(d: date) -> list[str]:
    return [
        d.strftime("%Y-%m-%d"),
        d.strftime("%d-%m-%Y"),
        d.strftime("%d/%m/%Y"),
        d.strftime("%d %B %Y"),
        d.strftime("%d %b %Y"),
        d.strftime("%d%m%Y"),
    ]


# --------------------------------------------------------------------------
# Listing page -> PDF URLs
# --------------------------------------------------------------------------

def find_pdf_links(html_text: str, gazette_date: date) -> list[str]:
    """Anchor links whose href/label carries the Gazette date."""
    forms = _date_forms(gazette_date)
    hits: list[str] = []
    for href, label in _HTML_ANCHOR.findall(html_text):
        label_clean = re.sub(r"<[^>]+>", " ", label)
        blob = f"{href} {label_clean}"
        if not re.search(r"\.pdf(\?|#|$)", href, re.IGNORECASE):
            continue
        if any(form in blob for form in forms):
            hits.append(href)
    return list(dict.fromkeys(hits))


def _absolute(url: str, base: str) -> str:
    if url.startswith("http"):
        return url
    if url.startswith("/"):
        m = re.match(r"^(https?://[^/]+)", base)
        return (m.group(1) if m else base) + url
    return base.rstrip("/") + "/" + url


# --------------------------------------------------------------------------
# PDF parsing
# --------------------------------------------------------------------------

def classify_notice(text: str) -> str:
    t = text.lower()
    if "compulsory acquisition" in t or (
        "national land commission" in t and "acquisition" in t
    ):
        return "NLC_COMPULSORY_ACQUISITION"
    if (
        re.search(r"\blost\b[^.]{0,60}\b(title|title deed|document)s?\b", t)
        or re.search(r"\b(title|title deed|document)s?\b[^.]{0,60}\blost\b", t)
        or re.search(r"\bsection\s*33\b|\bs\.?\s*33\b", t)
    ):
        return "SECTION_33_LOST_TITLE"
    if "caution" in t and re.search(r"\b73\b|remov|withdraw|discontinu", t):
        return "SECTION_73_CAUTION_REMOVAL"
    if _BLOCK_RE.search(t) and re.search(
        r"convert|convers|now known as|renumber|re-number|subdivid", t
    ):
        return "LR_BLOCK_CONVERSION"
    return "OTHER"


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def extract_parties(block: str) -> Optional[str]:
    """Pull the 'RE: ...' / 'IN THE MATTER OF ...' party block."""
    m = re.search(
        r"(?:RE\s*:|IN THE MATTER OF)\s*(.{10,400}?)(?:\n\s*\n|NOTICE IS HEREBY GIVEN|$)",
        block,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        return _collapse(m.group(1))[:500]
    # Fallback: first meaningful line that is not a header/footer.
    for line in block.splitlines():
        line = _collapse(line)
        if len(line) > 25 and not line.upper().startswith(("KENYA GAZETTE", "MINISTRY", "GOVERNMENT")):
            return line[:500]
    return None


def _extract_lr(block: str) -> tuple[Optional[str], Optional[str]]:
    """Return ``(raw, normalized)`` of the first L.R./parcel reference found."""
    m = LR_RE.search(block)
    if m:
        raw = _collapse(m.group(1))
        return raw, normalize_parcel(raw)
    m = PARCEL_RE.search(block)
    if m:
        raw = _collapse(m.group(1))
        return raw, normalize_parcel(raw)
    return None, ""


def _merge_same_page_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse notices that share (page, L.R.) — my splitter often yields the
    ``RE:`` header and the notice body as two blocks. Keep the strongest
    classification and the richest text so the critical signal never loses.
    """
    priority = {
        "SECTION_33_LOST_TITLE": 0,
        "NLC_COMPULSORY_ACQUISITION": 1,
        "SECTION_73_CAUTION_REMOVAL": 2,
        "LR_BLOCK_CONVERSION": 3,
        "OTHER": 4,
    }
    merged: dict[Any, dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        # Rows without a parcel reference are never merged with each other.
        key = (row["page_no"], row["lr_number_norm"]) if row["lr_number_norm"] else (
            row["page_no"], f"__nolr_{idx}"
        )
        current = merged.get(key)
        if current is None:
            merged[key] = row
            continue
        if priority.get(row["notice_type"], 9) < priority.get(current["notice_type"], 9):
            current["notice_type"] = row["notice_type"]
        if len(row.get("body_excerpt") or "") > len(current.get("body_excerpt") or ""):
            current["body_excerpt"] = row["body_excerpt"]
            current["lr_number_raw"] = row.get("lr_number_raw") or current.get("lr_number_raw")
        old_parties = current.get("parties_text") or ""
        new_parties = row.get("parties_text") or ""
        if new_parties and new_parties not in old_parties:
            current["parties_text"] = (old_parties + " " + new_parties).strip()[:500]
    return list(merged.values())


def parse_pdf(pdf_bytes: bytes, *, gazette_date: date, pdf_url: str, pdf_sha256: str) -> list[dict[str, Any]]:
    """Segment one Gazette PDF into normalized ``gazette_notices`` rows."""
    rows: list[dict[str, Any]] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        total = doc.page_count
        for index in range(total):
            page = doc[index]
            text = page.get_text("text") or ""
            if not text.strip():
                continue
            page_no = index + 1

            gm = _GAZETTE_NO_RE.search(text[:2000])
            gazette_number = gm.group(1) if gm else None

            for block in _NOTICE_SPLIT.split(text):
                block = block.strip()
                if len(block) < 40:
                    continue
                notice_type = classify_notice(block)
                if notice_type == "OTHER":
                    # Only keep 'OTHER' when it clearly touches a parcel reference.
                    raw_lr, norm_lr = _extract_lr(block)
                    if not norm_lr:
                        continue
                else:
                    raw_lr, norm_lr = _extract_lr(block)

                parties = extract_parties(block)
                if not parties and not norm_lr:
                    continue

                rows.append(
                    {
                        "gazette_date": gazette_date,
                        "gazette_number": gazette_number,
                        "notice_type": notice_type,
                        "lr_number_raw": raw_lr,
                        "lr_number_norm": norm_lr or "",
                        "parties_text": normalize_party(parties) or (parties or ""),
                        "body_excerpt": _collapse(block)[:4000],
                        "source_url": pdf_url,
                        "pdf_url": pdf_url,
                        "pdf_sha256": pdf_sha256,
                        "page_no": page_no,
                    }
                )
            log.debug("page %s/%s -> %s notices", page_no, total, len(rows))
    return _merge_same_page_rows(rows)


# --------------------------------------------------------------------------
# Indexing
# --------------------------------------------------------------------------

def index_pdf(
    db: Session,
    pdf_bytes: bytes,
    *,
    gazette_date: date,
    pdf_url: str,
    force: bool = False,
) -> tuple[int, int]:
    """Insert parsed notices. Returns ``(found, new)``."""
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    already = db.scalar(
        select(func.count()).select_from(GazetteNotice).where(
            GazetteNotice.pdf_sha256 == pdf_sha256
        )
    )
    if already and not force:
        log.info("PDF %s already indexed (%s notices) — skip", pdf_sha256[:12], already)
        return 0, 0

    if force and already:
        db.execute(delete(GazetteNotice).where(GazetteNotice.pdf_sha256 == pdf_sha256))
        db.commit()

    rows = parse_pdf(
        pdf_bytes, gazette_date=gazette_date, pdf_url=pdf_url, pdf_sha256=pdf_sha256
    )
    new = 0
    for row in rows:
        stmt = (
            pg_insert(GazetteNotice)
            .values(**row)
            .on_conflict_do_nothing(
                constraint="uq_gazette_notice_identity",
            )
            .returning(GazetteNotice.id)
        )
        if db.execute(stmt).first() is not None:
            new += 1
    db.commit()
    return len(rows), new


def resolve_pdf_urls(client: httpx.Client, gazette_date: date) -> list[str]:
    settings = get_settings()
    listing = settings.gazette_base_url
    log.info("Fetching listing %s for %s", listing, gazette_date.isoformat())
    resp = client.get(listing, follow_redirects=True)
    resp.raise_for_status()
    links = find_pdf_links(resp.text, gazette_date)
    if not links:
        # Second chance: some listings paginate by month/year links only — try
        # the common year/month sub-path before giving up.
        year_url = f"{listing.rstrip('/')}/{gazette_date.year}/"
        try:
            resp2 = client.get(year_url, follow_redirects=True)
            resp2.raise_for_status()
            links = find_pdf_links(resp2.text, gazette_date)
        except httpx.HTTPError as exc:  # pragma: no cover
            log.warning("year listing failed: %s", exc)
    return [_absolute(u, listing) for u in links]


def run(
    gazette_date: date,
    *,
    pdf_url: Optional[str] = None,
    force: bool = False,
    dry_run: bool = False,
    save_dir: Optional[str] = None,
    limit: int = 5,
) -> int:
    settings = get_settings()
    started = datetime.now(timezone.utc)
    meta: dict[str, Any] = {
        "gazette_date": gazette_date.isoformat(),
        "force": force,
        "dry_run": dry_run,
        "pdf_url": pdf_url,
    }
    headers = {"User-Agent": settings.user_agent}

    with httpx.Client(headers=headers, timeout=settings.http_timeout_seconds, follow_redirects=True) as client:
        try:
            urls = [pdf_url] if pdf_url else resolve_pdf_urls(client, gazette_date)
        except httpx.HTTPError as exc:
            log.error("listing fetch failed: %s", exc)
            with session_scope() as db:
                record_run(
                    db, "gazette", started_at=started, status="failed",
                    error=str(exc)[:2000], meta=meta,
                )
            return 1

        if not urls:
            log.warning("No Gazette PDF found for %s", gazette_date.isoformat())
            with session_scope() as db:
                record_run(
                    db, "gazette", started_at=started, status="partial",
                    error="no pdf links matched the date", meta=meta,
                )
            return 0

        urls = urls[:limit]
        meta["pdf_urls"] = urls
        log.info("Indexing %s PDF(s) for %s", len(urls), gazette_date.isoformat())

        found_total = new_total = 0
        errors: list[str] = []
        hashes: list[str] = []

        for url in urls:
            try:
                resp = client.get(url)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                errors.append(f"{url}: {exc}")
                log.error("download failed %s: %s", url, exc)
                continue

            pdf_bytes = resp.content
            sha = hashlib.sha256(pdf_bytes).hexdigest()
            hashes.append(sha)

            if save_dir:
                out = Path(save_dir)
                out.mkdir(parents=True, exist_ok=True)
                (out / f"gazette-{gazette_date.isoformat()}-{sha[:10]}.pdf").write_bytes(pdf_bytes)
                log.info("saved %s", out / f"gazette-{gazette_date.isoformat()}-{sha[:10]}.pdf")

            if dry_run:
                rows = parse_pdf(
                    pdf_bytes, gazette_date=gazette_date, pdf_url=url, pdf_sha256=sha
                )
                found_total += len(rows)
                for row in rows[:20]:
                    log.info(
                        "[dry-run] %s | %s | %s | %s",
                        row["notice_type"], row["lr_number_norm"],
                        (row["parties_text"] or "")[:80], row["page_no"],
                    )
                continue

            with session_scope() as db:
                found, new = index_pdf(
                    db, pdf_bytes, gazette_date=gazette_date, pdf_url=url, force=force
                )
            found_total += found
            new_total += new
            log.info("%s -> %s notices (%s new)", url, found, new)

        status = "ok" if not errors else ("partial" if new_total or found_total else "failed")
        with session_scope() as db:
            record_run(
                db,
                "gazette",
                started_at=started,
                status=status,
                items_found=found_total,
                items_new=new_total,
                error="; ".join(errors)[:2000] or None,
                meta={**meta, "pdf_sha256": hashes},
            )
        log.info("Done: %s found, %s new (%s)", found_total, new_total, status)
        return 0 if status in ("ok", "partial") else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.scrapers.gazette_worker",
        description="Index Friday Kenya Gazette PDFs into gazette_notices.",
    )
    p.add_argument("--date", help="Gazette date YYYY-MM-DD (default: most recent Friday)")
    p.add_argument("--friday-of", help="Use the Friday of the given YYYY-MM-DD week")
    p.add_argument("--pdf-url", help="Index a specific Gazette PDF URL directly")
    p.add_argument("--limit", type=int, default=5, help="Max PDFs per run (default 5)")
    p.add_argument("--force", action="store_true", help="Re-index PDFs already seen")
    p.add_argument("--dry-run", action="store_true", help="Parse but do not write")
    p.add_argument("--save-pdf", help="Directory to archive downloaded PDFs (git-ignored)")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.date:
        gazette_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    elif args.friday_of:
        gazette_date = last_friday(datetime.strptime(args.friday_of, "%Y-%m-%d").date())
    else:
        gazette_date = last_friday()
    return run(
        gazette_date,
        pdf_url=args.pdf_url,
        force=args.force,
        dry_run=args.dry_run,
        save_dir=args.save_pdf,
        limit=args.limit,
    )


if __name__ == "__main__":
    sys.exit(main())
