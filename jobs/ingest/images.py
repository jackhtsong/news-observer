"""
Find a thumbnail for events that have none, and store it in mart.event.image_url.

Every source uses the linked article page's og:image (or twitter:image) meta tag. Each
candidate is requested the way the browser will load it (no Referer, https) and kept only if
it answers with an image, so the cards never point at a broken thumbnail.

Used by jobs.ingest.backfill_images (daily, after enrichment) and at the end of run_ingest().
BBC and Guardian items usually arrive with their feed's image already; Al Jazeera's feed has
none, and GDELT rows only carry a URL.
"""

from __future__ import annotations

import concurrent.futures as futures
import html
import http.client
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
API_DIR = REPO_ROOT / "apps" / "api"
for path in (API_DIR, REPO_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from jobs.news.sources import NEWS_SOURCES  # noqa: E402
from jobs.retry import run_db_with_retry  # noqa: E402

USER_AGENT = "Mozilla/5.0 (compatible; eye-of-horus/1.0; +https://github.com/tm1944/eye-of-horus)"
TIMEOUT = 12
MAX_PAGE_BYTES = 1_000_000  # og:image lives in <head>; never read whole pages
SOURCES = (*NEWS_SOURCES, "conflict_csv")
META_IMAGE = re.compile(
    r"<meta\b[^>]*?(?:property|name)\s*=\s*[\"'](?:og:image(?::secure_url)?|og:image:url|twitter:image(?::src)?)[\"'][^>]*>",
    re.IGNORECASE,
)
CONTENT = re.compile(r"\bcontent\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
LOOKUP_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    ConnectionError,
    TimeoutError,
    ValueError,
    json.JSONDecodeError,
    KeyError,
    IndexError,
)
_IMAGE_UPDATE = "UPDATE mart.event SET image_url = %s WHERE event_id = %s AND image_url IS NULL"


def _request(url: str, *, accept: str) -> urllib.request.Request:
    # No Referer, matching the browser's referrerPolicy="no-referrer".
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})


def page_image(page_url: str) -> str | None:
    with urllib.request.urlopen(_request(page_url, accept="text/html"), timeout=TIMEOUT) as response:
        head = response.read(MAX_PAGE_BYTES).decode(response.headers.get_content_charset() or "utf-8", "replace")
    for tag in META_IMAGE.findall(head):
        content = CONTENT.search(tag)
        if content:
            return urllib.parse.urljoin(page_url, html.unescape(content.group(1).strip()))
    return None


def candidate_image(source: str, source_event_id: str, info_url: str | None) -> str | None:
    if not info_url:
        return None
    return page_image(info_url)


def usable_image(url: str) -> str | None:
    """The URL (upgraded to https when that works) if it serves an image without a Referer."""
    candidates = [url]
    if url.startswith("http://"):
        candidates.insert(0, "https://" + url[len("http://"):])  # https pages cannot show http images
    for candidate in candidates:
        if not candidate.startswith("https://"):
            continue
        try:
            with urllib.request.urlopen(_request(candidate, accept="image/*"), timeout=TIMEOUT) as response:
                if response.headers.get_content_type().startswith("image/"):
                    return candidate
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, ValueError):
            continue
    return None


def _lookup_one(row: tuple) -> tuple[str, str, str, str, str | None]:
    event_id, source, source_event_id, info_url = row
    try:
        candidate = candidate_image(source, source_event_id, info_url)
    except LOOKUP_ERRORS as exc:
        return event_id, source, "page_error", f"  page error   {event_id}  {type(exc).__name__}: {str(exc)[:80]}", None
    if not candidate:
        return event_id, source, "no_image", f"  no image     {event_id}  {(info_url or '')[:70]}", None
    image = usable_image(candidate)
    if not image:
        return event_id, source, "image_broken", f"  broken image {event_id}  {candidate[:90]}", None
    return event_id, source, "usable", f"  ok           {event_id}  {image[:90]}", image


def fill_missing_images(
    conn=None,
    *,
    sources=SOURCES,
    limit: int = 0,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
    connect_fn=None,
    batch_size: int = 50,
    workers: int = 8,
) -> dict:
    """Look up and store images for events that have none.

    When `conn is None`, candidates are read in a short retried DB connection, HTTP lookups
    run concurrently with no DB connection open, and updates are batch-written in chunks.
    """
    base_sql = """
        SELECT event_id, source, source_event_id, info_url FROM mart.event
        WHERE source = ANY(%s) AND image_url IS NULL
        ORDER BY occurred_at DESC, significance DESC, event_id
    """
    if limit > 0:
        query_sql = base_sql + "\n        LIMIT %s"
        query_params: tuple = (list(sources), limit)
    else:
        query_sql = base_sql
        query_params = (list(sources),)

    if conn is None:
        rows = run_db_with_retry(
            lambda db_conn: db_conn.execute(query_sql, query_params).fetchall(),
            connect_fn=connect_fn,
        )
    else:
        rows = conn.execute(query_sql, query_params).fetchall()
    if limit > 0:
        rows = rows[:limit]

    outcomes = ("usable", "no_image", "page_error", "image_broken")
    counts: dict[str, dict[str, int]] = {}
    updates: list[tuple[str, str]] = []

    if rows:
        with futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            looked_up = list(pool.map(_lookup_one, rows))
        for event_id, source, outcome, message, image in looked_up:
            tally = counts.setdefault(source, {"events": 0, **{name: 0 for name in outcomes}})
            tally["events"] += 1
            tally[outcome] += 1
            log(message)
            if image is not None:
                updates.append((image, event_id))

    if not dry_run and updates:
        chunk_size = max(1, batch_size)
        if conn is None:
            for start in range(0, len(updates), chunk_size):
                chunk = updates[start:start + chunk_size]

                def _write_chunk(db_conn, batch=chunk) -> None:
                    with db_conn.transaction():
                        with db_conn.cursor() as cur:
                            cur.executemany(_IMAGE_UPDATE, batch)

                run_db_with_retry(_write_chunk, connect_fn=connect_fn)
        else:
            with conn.cursor() as cur:
                for start in range(0, len(updates), chunk_size):
                    cur.executemany(_IMAGE_UPDATE, updates[start:start + chunk_size])
            conn.commit()

    return {"sources": counts, "dry_run": dry_run}
