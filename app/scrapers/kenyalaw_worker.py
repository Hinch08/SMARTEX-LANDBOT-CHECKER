"""ELC / Superior Court judgment harvester — ``pykenyalaw`` + local cache.

SCHEDULED CLI WORKER — never imported by FastAPI routes (spec §2).

``new.kenyalaw.org`` publishes free judgments; we index those that mention a
parcel (L.R.) number or a party name so the audit engine can surface active
litigation that has not yet been registered as a caution on the title.

Two access paths, tried in order:
1. ``pykenyalaw`` (spec-mandated) — the package's API is duck-typed here so
   minor upstream renames do not break the worker;
2. a plain ``httpx`` scrape of the site's search page as a fallback.

The database itself is the cache: rows are keyed by a SHA-1 fingerprint and
re-runs just refresh ``last_seen_at``.

Usage::

    python -m app.scrapers.kenyalaw_worker --parcel "209/1234"
    python -m app.scrapers.kenyalaw_worker --query "Mumbuzi Limited" --limit 20
    python -m app.scrapers.kenyalaw_worker --years 5 --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from datetime import date, datetime, timezone
from typing import Any, Optional
from urllib.parse import urljoin

import httpx
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import CourtCase
from app.scrapers import get_logger, record_run
from app.services.audit_engine import normalize_party, normalize_parcel

log = get_logger("smartex.kenyalaw")

LR_RE = re.compile(
    r"\bL\.?\s?R\.?\s*(?:NO\.?|NUMBER)?\s*[:\-]?\s*(\d{1,6}(?:\s*/\s*\d{1,8}){0,2})",
    re.IGNORECASE,
)
PARCEL_RE = re.compile(r"\b(\d{2,6}\s*/\s*\d{2,8}(?:\s*/\s*\d{1,4})?)\b")
CASE_RE = re.compile(
    r"\b([A-Z]{1,6}(?:[\s-][A-Z]{1,6})?\s*\d{1,4}\s*(?:/|of|OF)\s*\d{4})\b"
)
DATE_RE = re.compile(r"\b(\d{1,2}\s+[A-Z][a-z]+\s+\d{4}|\d{4}-\d{2}-\d{2})\b")


# --------------------------------------------------------------------------
# Result normalization
# --------------------------------------------------------------------------

def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """Read a field from a dict *or* an object (pykenyalaw result types)."""
    for name in names:
        if isinstance(obj, dict):
            if obj.get(name) is not None:
                return obj[name]
        else:
            value = getattr(obj, name, None)
            if value is not None:
                return value
    return default


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(_as_text(v) for v in value)
    return str(value)


def _as_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _as_text(value)
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19] if "T" in text else text, fmt).date()
        except ValueError:
            continue
    m = DATE_RE.search(text)
    if m:
        return _as_date(m.group(1))
    return None


def _absolute_url(url: str) -> str:
    """Canonicalise a kenyalaw href to an absolute ``https://new.kenyalaw.org/...``.

    The HTTP fallback (``_extract_hits``) returns root-relative hrefs like
    ``/akn/ke/judgment/...`` while ``pykenyalaw`` returns absolute ones. The
    fingerprint hashes the URL, so the two spellings used to produce two
    different SHA-1s for the *same* judgment — the duplicate rows seen in
    ``court_cases`` on 2026-12-23. Every path now goes through here, so
    both spellings collapse onto one canonical key.
    """
    if not url:
        return url
    settings = get_settings()
    return urljoin(settings.kenyalaw_search_url, url)


def normalize_hit(item: Any) -> Optional[dict[str, Any]]:
    """Turn a pykenyalaw/HTTP hit into a ``court_cases`` row payload."""
    url = _absolute_url(_as_text(_get(item, "url", "link", "href", "permalink")))
    title = _as_text(_get(item, "title", "case_name", "name", "heading"))
    body = _as_text(_get(item, "text", "body", "content", "judgment", "summary", default=""))
    blob = f"{title}\n{body}"

    case_number = _as_text(_get(item, "case_number", "cause_number", "caseNo"))
    if not case_number:
        m = CASE_RE.search(blob.upper())
        case_number = m.group(1) if m else None
    if not case_number:
        # FRBR/akn permalinks, e.g. /akn/ke/judgment/keelc/2015/674/eng@2015-01-30
        # -> court keelc, year 2015, sequence 674 -> "674/2015". Kenyan cause
        # numbers read "<seq>/<year>" and the year is always 4 digits.
        m = re.search(
            r"/akn/[^/]+/(?:judgment|judgement|decision|order)/[a-z]+/(\d{4})/(\d+)",
            url,
            re.I,
        )
        if m:
            case_number = f"{m.group(2)}/{m.group(1)}"
    if not case_number:
        # Fall back to the URL slug, e.g. /judgement/keelc/2021/123 -> 123/2021
        m = re.search(r"/(\d{1,4})/(\d{1,4})/?(?:$|[?#])", url)
        if m:
            first, second = m.group(1), m.group(2)
            # Kenyan cause numbers read "<seq>/<year>" — the year is 4 digits.
            case_number = (
                f"{second}/{first}" if len(first) == 4 else f"{first}/{second}"
            )
    if not case_number:
        return None

    court = _as_text(_get(item, "court", "court_name", "tribunal")) or None
    if not court and url:
        # FRBR permalinks put the court code after the doc type —
        # /akn/ke/judgment/keelc/2015/... — so prefer that over the first
        # /ke*/ segment, which is just the country code ("ke").
        slug = re.search(r"/(?:judgment|judgement|decision|order)/([a-z]+)/", url, re.I)
        if slug is None:
            slug = re.search(r"/(ke[a-z]*)/", url, re.I)
        if slug:
            court = {
                "keelc": "Environment and Land Court",
                "kehc": "High Court of Kenya",
                "keca": "Court of Appeal",
                "kenya": "Supreme Court of Kenya",
            }.get(slug.group(1).lower(), slug.group(1).upper())

    doc_date = _as_date(_get(item, "date", "judgment_date", "delivered", "filed"))

    subject_raw, subject_norm = None, ""
    for candidate in (_as_text(_get(item, "subject_lr", "parcel", "lr_number")), blob):
        m = LR_RE.search(candidate) or PARCEL_RE.search(candidate)
        if m:
            subject_raw = re.sub(r"\s+", " ", m.group(1)).strip()
            subject_norm = normalize_parcel(subject_raw)
            break

    summary = re.sub(r"\s+", " ", body).strip()[:4000] or title
    return {
        "case_number": case_number.strip(),
        "court": court,
        "case_status": "judgment",
        "parties_text": normalize_party(title) or title[:300],
        "doc_date": doc_date,
        "subject_lr_raw": subject_raw,
        "subject_lr_norm": subject_norm,
        "summary": summary,
        "source_url": url or None,
        "fingerprint": hashlib.sha1(
            f"kenyalaw|{case_number}|{doc_date.isoformat() if doc_date else ''}|{url}".encode()
        ).hexdigest(),
    }


# --------------------------------------------------------------------------
# Fetchers
# --------------------------------------------------------------------------

def _search_with_pykenyalaw(query: str, limit: int) -> list[Any]:
    """Adapter over ``pykenyalaw``.

    The distribution and the import name are both ``pykenyalaw`` (an earlier
    revision imported ``kenyalaw``, which does not exist, so this path always
    fell through to the HTTP fallback). Its documented API is::

        from pykenyalaw import Client, SearchRequest
        Client().search(SearchRequest(query="land"))

    which streams result objects exposing ``title`` / ``url`` / ``date`` /
    ``citation`` attributes — ``normalize_hit`` already reads objects as well
    as dicts, so the results are passed straight through.
    """
    import importlib

    module = importlib.import_module("pykenyalaw")
    client_cls = getattr(module, "Client", None)
    request_cls = getattr(module, "SearchRequest", None)

    if callable(client_cls) and callable(request_cls):
        client = client_cls()
        hits = client.search(request_cls(query=query))
        return list(hits)[:limit]

    # Older/alternate shapes the package might expose.
    for attr in ("search", "search_judgments", "search_judgements", "query"):
        fn = getattr(module, attr, None)
        if callable(fn):
            return list(fn(query))[:limit]

    raise RuntimeError(
        "pykenyalaw exposed no recognisable search entrypoint "
        f"(module attrs: {sorted(k for k in dir(module) if not k.startswith('_'))[:20]})"
    )


def _strip_tags(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def _extract_hits(html: str, limit: int) -> list[dict[str, Any]]:
    """Pull judgments out of a results fragment (HTML or JSON-wrapped).

    Each result is an ``<li class="... hit ...">`` containing the title
    anchor *and* a snippet with party names and the court. Keeping the
    snippet matters: the judgment detail pages sit behind an AWS WAF
    challenge (``202`` + ``x-amzn-waf-action: challenge`` + empty body), so
    this fragment is the only text we can reliably get — and it is enough
    for party / L.R. matching. Anchor-only extraction used to discard it.

    The "Download" anchors pointing at ``.../source`` are skipped: same
    judgment, different URL, which would fingerprint as a duplicate row.
    """
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()

    blocks = re.findall(r"<li\b[^>]*\bhit\b[^>]*>.*?</li>", html, re.I | re.S)
    if not blocks:
        blocks = [html]  # older/other markup: treat the whole fragment as one

    for block in blocks:
        m = re.search(
            r"<a\s[^>]*href=[\"']([^\"']*(?:judgement|judgment|akn)[^\"']*)[\"']"
            r"[^>]*>(.*?)</a>",
            block,
            re.I | re.S,
        )
        if not m:
            continue
        href, label = m.group(1), m.group(2)
        if href in seen:
            continue
        title = _strip_tags(label)
        if not title or title.lower() in {"download", "pdf", "html"}:
            continue
        seen.add(href)

        # Body = the block minus the anchor label we already used as title.
        body = _strip_tags(block.replace(label, " ", 1))
        # Snippets are ellipsised with "[...]" — trim around them, they mark
        # where kenyalaw.org cut the excerpt, not real content.
        body = re.sub(r"\[\s*\.\.\.\s*\]", " ", body)
        body = re.sub(r"\s+", " ", body).strip()
        if body in {title, "Download"}:
            body = ""

        hit: dict[str, Any] = {"url": href, "title": title}
        if body:
            hit["text"] = body
        hits.append(hit)
        if len(hits) >= limit:
            break
    return hits


def _search_with_http(query: str, limit: int, timeout: float) -> list[dict[str, Any]]:
    """Fallback: read kenyalaw.org's JSON search endpoint with httpx.

    Two things matter here, both learned from the live box on 2026-12-23:

    * ``settings.user_agent`` must look like a browser — Cloudflare answers
      403 to ``SmartexLandAudit/1.0`` and 200 to a Chrome string.
    * the HTML page ``/search/?q=...`` 403s even then, while
      ``/search/api/documents/`` returns 200 JSON whose ``results_html``
      field carries the very same anchors, so we parse that.
    """
    settings = get_settings()
    headers = {"User-Agent": settings.user_agent}
    params = {"page": 1, "search__all": f'(("{query}"))'}

    try:
        resp = httpx.get(
            settings.kenyalaw_api_url,
            params=params,
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
        resp.raise_for_status()
        payload = resp.json()
        fragment = payload.get("results_html") or payload.get("entity_results_html") or ""
        hits = _extract_hits(fragment, limit)
        if hits:
            log.info("kenyalaw API: %s hit(s) for %r", len(hits), query)
            return hits
        log.info("kenyalaw API returned no parseable hits for %r", query)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("kenyalaw API search failed (%s) — trying the HTML page", exc)

    # Last resort: the classic HTML search page.
    resp = httpx.get(
        settings.kenyalaw_search_url,
        params={"q": query},
        headers=headers,
        timeout=timeout,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return _extract_hits(resp.text, limit)


def _enrich(hit: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Fetch the judgment page to grab the full text (for L.R. + parties)."""
    settings = get_settings()
    url = hit.get("url")
    if not url:
        return hit
    url = _absolute_url(url)
    if hit.get("url") != url:
        hit["url"] = url
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": settings.user_agent},
            timeout=timeout,
            follow_redirects=True,
        )
        resp.raise_for_status()
        # The detail pages sit behind an AWS WAF: it answers 202 with
        # `x-amzn-waf-action: challenge` and Content-Length 0. That is a 2xx,
        # so raise_for_status() passes — but there is no text, and assigning
        # it would erase the snippet already captured from the search payload.
        raw = resp.text.strip()
        if not raw:
            log.info("no body for %s (WAF challenge?) — keeping search snippet", url)
            return hit
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.I | re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        hit["text"] = re.sub(r"\s+", " ", text).strip()[:20000]
    except httpx.HTTPError as exc:
        log.warning("could not enrich %s: %s", url, exc)
    return hit


def search_judgments(
    query: str,
    *,
    limit: int = 25,
    enrich: bool = True,
    timeout: float = 45.0,
) -> list[dict[str, Any]]:
    hits: list[Any] = []
    try:
        hits = _search_with_pykenyalaw(query, limit)
        log.info("pykenyalaw returned %s hit(s) for %r", len(hits), query)
    except Exception as exc:  # package missing / API drift -> HTTP fallback
        log.warning("pykenyalaw path failed (%s) — falling back to httpx", exc)
        try:
            hits = _search_with_http(query, limit, timeout)
        except httpx.HTTPError as exc2:
            log.error("kenyalaw HTTP search failed: %s", exc2)
            return []

    normalized: list[dict[str, Any]] = []
    for hit in list(hits)[:limit]:
        if enrich and isinstance(hit, dict) and hit.get("url") and not hit.get("text"):
            hit = _enrich(hit, timeout)
        record = normalize_hit(hit)
        if record:
            normalized.append(record)
    return normalized


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def upsert(db: Session, records: list[dict[str, Any]]) -> tuple[int, int]:
    found = new = 0
    for rec in records:
        found += 1
        values = {
            "source": "kenyalaw",
            "fingerprint": rec["fingerprint"],
            "case_number": rec["case_number"],
            "court": rec.get("court"),
            "case_type": "Judgment",
            "case_status": rec.get("case_status") or "judgment",
            "doc_date": rec.get("doc_date"),
            "parties_text": rec.get("parties_text"),
            "subject_lr_raw": rec.get("subject_lr_raw"),
            "subject_lr_norm": rec.get("subject_lr_norm") or "",
            "summary": rec.get("summary"),
            "source_url": rec.get("source_url"),
        }
        ins = pg_insert(CourtCase).values(**values)
        stmt = (
            ins.on_conflict_do_update(
                constraint="uq_court_case_fingerprint",
                set_={
                    # SQLAlchemy 2.0: `excluded` is an attribute of the insert
                    # statement (the row we tried to insert).
                    "parties_text": ins.excluded.parties_text,
                    "summary": ins.excluded.summary,
                    "subject_lr_raw": ins.excluded.subject_lr_raw,
                    "subject_lr_norm": ins.excluded.subject_lr_norm,
                    "case_status": ins.excluded.case_status,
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


def run(
    *,
    query: str,
    limit: int = 25,
    enrich: bool = True,
    dry_run: bool = False,
) -> int:
    started = datetime.now(timezone.utc)
    meta = {"query": query, "limit": limit, "enrich": enrich, "dry_run": dry_run}
    try:
        records = search_judgments(query, limit=limit, enrich=enrich)
    except Exception as exc:
        log.exception("kenyalaw run failed")
        with session_scope() as db:
            record_run(db, "kenyalaw", started_at=started, status="failed",
                       error=str(exc)[:2000], meta=meta)
        return 1

    if dry_run:
        for rec in records:
            log.info("[dry-run] %s | %s | %s | %s", rec["case_number"], rec["court"],
                     rec["parties_text"][:70], rec["subject_lr_norm"])
        with session_scope() as db:
            record_run(db, "kenyalaw", started_at=started, status="ok",
                       items_found=len(records), meta=meta)
        return 0

    with session_scope() as db:
        found, new = upsert(db, records)
        record_run(db, "kenyalaw", started_at=started,
                   status="ok" if found else "partial",
                   items_found=found, items_new=new, meta=meta)
    log.info("kenyalaw: %s judgments, %s new", found, new)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.scrapers.kenyalaw_worker",
        description="Index new.kenyalaw.org ELC/superior court judgments.",
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--parcel", help="Search judgments mentioning an L.R./parcel number")
    src.add_argument("--query", help="Free-text search (party name, subject matter)")
    p.add_argument("--limit", type=int, default=25, help="Max judgments per run")
    p.add_argument("--no-enrich", action="store_true",
                   help="Skip fetching each judgment page (faster, shallower)")
    p.add_argument("--dry-run", action="store_true", help="Fetch but do not write")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    query = f'"{args.parcel}" {normalize_parcel(args.parcel)}' if args.parcel else args.query
    return run(query=query, limit=args.limit, enrich=not args.no_enrich, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
