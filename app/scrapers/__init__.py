"""Background scraper workers — scheduled CLI scripts.

CRITICAL: never import this package (or ``playwright``/``pymupdf``) from a
FastAPI webhook route. Meta requires a fast ``200 OK``; these workers run on
cron, read public records at their own pace and write into PostgreSQL.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models import ScrapeRun

_LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"


def get_logger(name: str) -> logging.Logger:
    logging.basicConfig(format=_LOG_FORMAT, level=logging.INFO)
    return logging.getLogger(name)


def record_run(
    db: Session,
    worker: str,
    *,
    started_at: Optional[datetime] = None,
    status: str = "running",
    items_found: int = 0,
    items_new: int = 0,
    items_updated: int = 0,
    error: Optional[str] = None,
    meta: Optional[dict[str, Any]] = None,
) -> ScrapeRun:
    """Persist a ``scrape_runs`` row so every worker run is traceable."""
    run = ScrapeRun(
        worker=worker,
        started_at=started_at or datetime.now(timezone.utc),
        status=status,
        items_found=items_found,
        items_new=items_new,
        items_updated=items_updated,
        error=error,
        meta=meta or {},
    )
    db.add(run)
    db.commit()
    return run
