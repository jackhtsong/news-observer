"""
Enrich pending news items (raw.feed_item) and add them to mart.event.

Only rows with status 'pending' are read, so nothing is ever enriched twice: each item ends
'ingested' (added to mart.event) or 'rejected' (with the reason in `verdict`) as soon as its
batch returns. Items are sent to Gemini in batches (BATCH per call) to stay well inside the
free tier's daily request allowance.

Per item, Gemini returns an English summary, a category, where the story happens, keywords,
and significance. The place is geocoded with OpenStreetMap; when that fails the story sits
at the centre of the country it is about. Stories with no single place (a worldwide market
move, a global summit with no host named) cannot go on the globe and are rejected.

Run:  python -m jobs.news.enrich [--limit N] [--max-calls 80]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
API_DIR = REPO_ROOT / "apps" / "api"
for path in (API_DIR, REPO_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from db import LAYER_IDS, clean_terms, database_configured, load_repo_env  # noqa: E402
from jobs.news import geocode, sources  # noqa: E402
from jobs.retry import (  # noqa: E402
    GeminiQuotaError,
    GeminiTransientError,
    call_gemini_with_retry,
    run_db_with_retry,
)

BATCH = 12  # items per Gemini call
MAX_CALLS = 80  # Gemini call budget per run (free-tier safe while draining backlogs)
MODEL = "gemini-3.5-flash-lite"
SPECIFICITY = {"precise": "point", "city": "city", "region": "region", "country": "country"}
COUNTRIES_GEOJSON = REPO_ROOT / "apps" / "web" / "src" / "data" / "countries.geojson.json"

PROMPT = """\
You enrich world news items from international outlets (BBC News, The Guardian, Al Jazeera).

For EACH item return an object with exactly these fields:
- "id": the item's id, unchanged
- "aboutCountryIso3": ISO 3166-1 alpha-3 code of the ONE country the story mainly happens in
  or concerns. Use "" only for genuinely international stories with no single main country
  (e.g. a worldwide market move).
- "summary": 2-3 sentence English summary for a general reader, with context and key details
- "layerId": the best category, one of: {layers}
- "location": {{"country": full country name or "", "region": state/province or "", "city": city/town or ""}}
  for where the story happens
- "locationSpecificity": "global" | "continent" | "country" | "region" | "city" | "precise"
- "keywords": 6-10 objects {{"text": ..., "relevance": 0.6-1.0, "type": "topic|entity|concept|location|technology|event|industry|organization|person"}}
- "significance": integer 0-100 newsworthiness (0-20 niche/local, 21-40 regional, 41-60 national,
  61-80 international, 81-100 major global event)

Respond with a JSON array only, one object per item, in any order.

ITEMS:
{items}
"""


def build_prompt(batch: list[dict]) -> str:
    items = [{
        "id": item["item_id"],
        "outlet": item["publisher_name"],
        "title": item["title"],
        "summary": (item["summary"] or "")[:500],
    } for item in batch]
    return PROMPT.format(layers=", ".join(LAYER_IDS), items=json.dumps(items, ensure_ascii=False, indent=1))


def placement(result: dict, coords: dict | None, centroids: dict[str, tuple[float, float]]) -> dict | None:
    """Where the story goes on the globe, or None when it has no single place."""
    specificity = result.get("locationSpecificity") or "country"
    about = str(result.get("aboutCountryIso3") or "").strip().upper() or None
    if coords and specificity in SPECIFICITY:
        return {"lat": coords["lat"], "lng": coords["lng"], "geo_precision": SPECIFICITY[specificity],
                "geo_source": "openstreetmap", "country_iso3": about}
    if about in centroids:
        lat, lng = centroids[about]
        return {"lat": lat, "lng": lng, "geo_precision": "country", "geo_source": "centroid", "country_iso3": about}
    return None


def verdict_for(result: dict, placed: dict | None) -> dict:
    about = str(result.get("aboutCountryIso3") or "").strip().upper() or None
    return {
        "aboutCountryIso3": about, "placed": placed is not None,
        "reason": None if placed else "no single place to show on the globe",
        "model": MODEL, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def country_centroids() -> dict[str, tuple[float, float]]:
    """Fallback point per ISO3: the centre of the country's largest polygon's bounding box."""
    data = json.loads(COUNTRIES_GEOJSON.read_text(encoding="utf-8"))
    centroids = {}
    for feature in data["features"]:
        geometry = feature["geometry"]
        polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
        ring = max((polygon[0] for polygon in polygons), key=len)
        lngs, lats = [p[0] for p in ring], [p[1] for p in ring]
        centroids[feature["id"]] = ((min(lats) + max(lats)) / 2, (min(lngs) + max(lngs)) / 2)
    return centroids


def call_gemini(client, prompt: str) -> list[dict]:
    response = client.models.generate_content(model=MODEL, contents=prompt, config={"response_mime_type": "application/json"})
    data = json.loads(response.text.strip())
    return data if isinstance(data, list) else []


_EVENT_INSERT = """
INSERT INTO mart.event (
  event_id, source, source_event_id, category, title, summary, info_url, image_url,
  occurred_at, updated_at, lng, lat, geo_precision, geo_source, significance,
  country_iso3, keywords, publisher_id, language, verification
) VALUES (
  %(event_id)s, %(source)s, %(item_id)s, %(category)s, %(title)s, %(summary)s, %(url)s, %(image_url)s,
  %(occurred_at)s, %(occurred_at)s, %(lng)s, %(lat)s, %(geo_precision)s, %(geo_source)s, %(significance)s,
  %(country_iso3)s, %(keywords)s::jsonb, %(publisher_id)s, 'en', %(verification)s::jsonb
)
ON CONFLICT DO NOTHING
"""
_FEED_ITEM_STATUS_UPDATE = "UPDATE raw.feed_item SET status = %s, verdict = %s::jsonb WHERE item_id = %s"
_PENDING_SQL = """
SELECT f.item_id, f.publisher_id, p.name, f.url, f.title, f.summary, f.image_url, f.published_at, f.fetched_at
FROM raw.feed_item f JOIN mart.publisher p USING (publisher_id)
WHERE f.status = 'pending' AND f.publisher_id = ANY(%s)
ORDER BY f.published_at DESC NULLS LAST
"""
_PENDING_KEYS = (
    "item_id",
    "publisher_id",
    "publisher_name",
    "url",
    "title",
    "summary",
    "image_url",
    "published_at",
    "fetched_at",
)


def enrich_pending(
    client,
    *,
    limit: int = 0,
    max_calls: int = MAX_CALLS,
    connect_fn=None,
    centroids: dict[str, tuple[float, float]] | None = None,
    geocode_fn: Callable[[str], dict | None] | None = None,
    gemini_fn: Callable | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    retry_sleep_fn: Callable[[float], None] | None = None,
    rand_fn: Callable[[], float] | None = None,
    log: Callable[[str], None] = print,
) -> dict:
    """Enrich pending feed items with short-lived retried DB connections and Gemini backoff."""
    centroids = country_centroids() if centroids is None else centroids
    geocode_lookup = geocode.geocode if geocode_fn is None else geocode_fn
    gemini_call = call_gemini if gemini_fn is None else gemini_fn
    nominatim_sleep = time.sleep if sleep_fn is None else sleep_fn
    retry_sleep = sleep_fn if retry_sleep_fn is None else retry_sleep_fn

    def _fetch_pending(conn) -> list[dict]:
        rows = conn.execute(_PENDING_SQL, (list(sources.SOURCE_BY_PUBLISHER),)).fetchall()
        return [dict(zip(_PENDING_KEYS, row)) for row in rows]

    pending = run_db_with_retry(_fetch_pending, connect_fn=connect_fn, sleep_fn=retry_sleep, rand_fn=rand_fn)
    if limit > 0:
        pending = pending[:limit]

    total_batches = -(-len(pending) // BATCH) if pending else 0
    log(f"{len(pending)} pending items → {total_batches} batches (budget: {max_calls} Gemini calls)")

    counts: dict[str, int | bool] = {
        "ingested": 0,
        "rejected": 0,
        "unanswered": 0,
        "geocoded": 0,
        "centroid": 0,
        "calls_used": 0,
        "stopped_early": False,
    }
    geo_cache: dict[str, dict | None] = {}
    calls_used = 0
    consecutive_transient_failures = 0
    deferred_items = 0

    for start in range(0, len(pending), BATCH):
        batch_num = start // BATCH + 1
        if calls_used >= max_calls:
            counts["stopped_early"] = True
            remaining = (len(pending) - start) + deferred_items
            log(f"  batch {batch_num}/{total_batches}: reached {max_calls}-call budget; {remaining} items left pending")
            break
        batch = pending[start:start + BATCH]
        try:
            results, attempts = call_gemini_with_retry(
                lambda items=batch: gemini_call(client, build_prompt(items)),
                budget_remaining=max_calls - calls_used,
                sleep_fn=retry_sleep,
                rand_fn=rand_fn,
            )
            calls_used += attempts
            consecutive_transient_failures = 0
        except GeminiQuotaError as exc:
            calls_used += exc.attempts
            counts["stopped_early"] = True
            remaining = (len(pending) - start) + deferred_items
            log(
                f"  batch {batch_num}/{total_batches}: Gemini daily quota reached ({str(exc)[:120]}); "
                f"stopping, {remaining} items left pending"
            )
            break
        except GeminiTransientError as exc:
            calls_used += exc.attempts
            consecutive_transient_failures += 1
            deferred_items += len(batch)
            log(
                f"  batch {batch_num}/{total_batches}: Gemini transient failure after {exc.attempts} attempts "
                f"({str(exc.cause)[:120]}); leaving {len(batch)} items pending"
            )
            if consecutive_transient_failures >= 2 or calls_used >= max_calls:
                counts["stopped_early"] = True
                remaining = (len(pending) - (start + len(batch))) + deferred_items
                log(
                    f"  stopping enrichment after {consecutive_transient_failures} consecutive transient failures; "
                    f"{remaining} items left pending"
                )
                break
            continue
        except Exception as error:  # noqa: BLE001 — non-transient error: stop; the rest stays pending
            calls_used += 1
            counts["stopped_early"] = True
            remaining = (len(pending) - start) + deferred_items
            log(
                f"  batch {batch_num}/{total_batches}: Gemini failed ({type(error).__name__}: {str(error)[:120]}); "
                f"stopping, {remaining} items left pending"
            )
            break

        by_id = {str(result.get("id")): result for result in results if isinstance(result, dict)}
        event_rows: list[dict] = []
        status_updates: list[tuple[str, str, str]] = []
        batch_ingested = 0
        batch_rejected = 0
        batch_unanswered = 0
        batch_geocoded = 0
        batch_centroid = 0

        for item in batch:
            result = by_id.get(item["item_id"])
            if result is None:
                batch_unanswered += 1  # left pending: retried on the next run
                continue
            specificity = result.get("locationSpecificity") or "country"
            query = geocode.build_query(result.get("location") or {}, specificity)
            coords = None
            if query and specificity in SPECIFICITY:
                cache_key = query.strip().lower()
                if cache_key not in geo_cache:
                    geo_cache[cache_key] = geocode_lookup(query)
                    nominatim_sleep(1.1)  # Nominatim fair use
                coords = geo_cache[cache_key]
            placed = placement(result, coords, centroids)
            verdict = verdict_for(result, placed)
            if placed is None:
                status_updates.append(("rejected", json.dumps(verdict), item["item_id"]))
                batch_rejected += 1
                continue
            if placed["geo_source"] == "openstreetmap":
                batch_geocoded += 1
            else:
                batch_centroid += 1
            significance = result.get("significance")
            layer = result.get("layerId") if result.get("layerId") in LAYER_IDS else "news"
            valid_sig = isinstance(significance, (int, float)) and not isinstance(significance, bool) and 0 <= significance <= 100
            event_rows.append({
                "event_id": f"rss:{item['item_id'][:20]}",
                "source": sources.SOURCE_BY_PUBLISHER[item["publisher_id"]],
                "item_id": item["item_id"],
                "category": layer,
                "title": item["title"],
                "summary": result.get("summary") or item["summary"],
                "url": item["url"],
                "image_url": item["image_url"],
                "occurred_at": item["published_at"] or item["fetched_at"],
                **placed,
                "significance": float(significance) if valid_sig else 30.0,
                "keywords": json.dumps(clean_terms(result.get("keywords"))),
                "publisher_id": item["publisher_id"],
                "verification": json.dumps(verdict),
            })
            status_updates.append((
                "ingested",
                json.dumps({**verdict, "summary": result.get("summary"), "layerId": layer}),
                item["item_id"],
            ))
            batch_ingested += 1

        if event_rows or status_updates:
            def _write_batch(conn, events=event_rows, updates=status_updates) -> None:
                with conn.transaction():
                    with conn.cursor() as cur:
                        if events:
                            cur.executemany(_EVENT_INSERT, events)
                        if updates:
                            cur.executemany(_FEED_ITEM_STATUS_UPDATE, updates)

            run_db_with_retry(_write_batch, connect_fn=connect_fn, sleep_fn=retry_sleep, rand_fn=rand_fn)

        counts["ingested"] += batch_ingested
        counts["rejected"] += batch_rejected
        counts["unanswered"] += batch_unanswered
        counts["geocoded"] += batch_geocoded
        counts["centroid"] += batch_centroid
        counts["calls_used"] = calls_used
        log(f"  batch {batch_num}/{total_batches}: {counts}")

    counts["calls_used"] = calls_used
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Enrich pending news items and add them to mart.event")
    parser.add_argument("--limit", type=int, default=0, help="Only process this many pending items")
    parser.add_argument("--max-calls", type=int, default=MAX_CALLS, help="Stop after this many Gemini calls (default: %(default)s)")
    args = parser.parse_args()

    load_repo_env()
    key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if not database_configured() or not key:
        raise SystemExit("DATABASE_URL and GOOGLE_API_KEY are required")
    from google import genai  # type: ignore

    client = genai.Client(api_key=key)
    counts = enrich_pending(client, limit=args.limit, max_calls=args.max_calls)
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
