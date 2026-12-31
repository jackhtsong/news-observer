"""Eye of Horus FastAPI: events, links, and health from the database (samples only without one)."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

import db
from db import (
    CursorStaleError,
    DatabasePing,
    check_database_health,
    database_configured,
    fetch_event_links,
    fetch_mart_event,
    fetch_mart_events_page,
    fetch_mart_links_summary,
    load_repo_env,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = REPO_ROOT / "data" / "fixtures"
SNAPSHOTS_DIR = REPO_ROOT / "data" / "snapshots"
# API-shaped (mart.event) sample data, served when no database is configured or reachable.
EVENTS_FIXTURE = FIXTURES_DIR / "api_events.json"
LINKS_FIXTURE = FIXTURES_DIR / "api_links.json"
EVENTS_SNAPSHOT = SNAPSHOTS_DIR / "events.json"
LINKS_SNAPSHOT = SNAPSHOTS_DIR / "links.json"
SNAPSHOT_META = SNAPSHOTS_DIR / "meta.json"

DEFAULT_VITE_ORIGIN = "http://127.0.0.1:43123"
_SCHEMA_DIR = REPO_ROOT / "packages" / "schema"
_EVENT_SCHEMA = json.loads((_SCHEMA_DIR / "event.schema.json").read_text(encoding="utf-8"))
_LINK_SCHEMA = json.loads((_SCHEMA_DIR / "link.schema.json").read_text(encoding="utf-8"))
_EVENT_KEYS: frozenset[str] = frozenset(_EVENT_SCHEMA["required"])
_LINK_KEYS: frozenset[str] = frozenset(_LINK_SCHEMA["required"])
_LAYER_IDS: frozenset[str] = frozenset(_EVENT_SCHEMA["properties"]["layerId"]["enum"])
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)

load_repo_env()

# In-process last-known ingest time, updated by warehouse reads.
_last_ingest_at: str | None = None


def clear_cache() -> None:
    """Clear in-process database query caches."""
    db.clear_cache()


def _cors_origins() -> list[str]:
    raw = os.environ.get("CORS_ORIGIN") or os.environ.get("VITE_ORIGIN") or DEFAULT_VITE_ORIGIN
    origins = [part.strip().rstrip("/") for part in raw.split(",") if part.strip()]
    if DEFAULT_VITE_ORIGIN in origins and "http://localhost:43123" not in origins:
        origins.append("http://localhost:43123")
    return list(dict.fromkeys(origins))


app = FastAPI(title="Eye of Horus API", version="0.3.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_snapshot_meta() -> dict[str, Any]:
    if not SNAPSHOT_META.is_file():
        return {}
    try:
        data = _load_json(SNAPSHOT_META)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember_last_ingest(value: str | None) -> str | None:
    global _last_ingest_at
    if value:
        _last_ingest_at = value
    return _last_ingest_at


def _resolved_last_ingest(ping_value: str | None = None) -> str | None:
    if ping_value:
        return _remember_last_ingest(ping_value)
    meta = _read_snapshot_meta()
    stored = meta.get("lastIngestAt")
    candidates = [value for value in (stored, _last_ingest_at) if isinstance(value, str)]
    valid: list[tuple[datetime, str]] = []
    for value in candidates:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                valid.append((parsed, value))
        except ValueError:
            continue
    return max(valid)[1] if valid else None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_iso_datetime(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATETIME_RE.match(value):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _validate_term(term: Any, field: str) -> None:
    if not isinstance(term, dict):
        raise ValueError(f"{field} item must be an object")
    if not isinstance(term.get("text"), str) or not isinstance(term.get("type"), str):
        raise ValueError(f"{field} item requires string text and type")
    if "relevance" in term:
        relevance = term["relevance"]
        if not _is_number(relevance) or not (0 <= relevance <= 1):
            raise ValueError(f"{field} relevance must be a number in [0, 1]")
    if "confidence" in term:
        confidence = term["confidence"]
        if not _is_number(confidence) or not (0 <= confidence <= 1):
            raise ValueError(f"{field} confidence must be a number in [0, 1]")


def _validate_event_row(row: Any) -> None:
    """Enforce every rule of packages/schema/event.schema.json in fast Python."""
    if not isinstance(row, dict):
        raise ValueError("event must be an object")
    if row.keys() != _EVENT_KEYS:
        missing = _EVENT_KEYS - row.keys()
        extra = row.keys() - _EVENT_KEYS
        if missing:
            raise ValueError(f"missing required event fields: {sorted(missing)}")
        raise ValueError(f"unexpected event fields: {sorted(extra)}")

    for key in ("id", "source", "title", "geoPrecision", "geoSource"):
        if not isinstance(row[key], str):
            raise ValueError(f"{key} must be a string")
    for key in ("sourceUrl", "imageUrl", "subtype", "summary", "countryIso3", "rawRef"):
        value = row[key]
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} must be a string or null")

    layer_id = row["layerId"]
    if not isinstance(layer_id, str) or layer_id not in _LAYER_IDS:
        raise ValueError("layerId must be a valid event layer")

    if not _is_iso_datetime(row["occurredAt"]):
        raise ValueError("occurredAt must be a timezone-aware ISO-8601 date-time")
    if not _is_iso_datetime(row["updatedAt"]):
        raise ValueError("updatedAt must be a timezone-aware ISO-8601 date-time")
    ended_at = row["endedAt"]
    if ended_at is not None and not _is_iso_datetime(ended_at):
        raise ValueError("endedAt must be a timezone-aware ISO-8601 date-time or null")

    lng = row["lng"]
    if not _is_number(lng) or not (-180 <= lng <= 180):
        raise ValueError("lng must be a number in [-180, 180]")
    lat = row["lat"]
    if not _is_number(lat) or not (-90 <= lat <= 90):
        raise ValueError("lat must be a number in [-90, 90]")
    alt_m = row["altM"]
    if alt_m is not None and not _is_number(alt_m):
        raise ValueError("altM must be a number or null")
    weight = row["weight"]
    if weight is not None and not _is_number(weight):
        raise ValueError("weight must be a number or null")
    if not _is_number(row["significance"]):
        raise ValueError("significance must be a number")

    for field in ("keywords", "entities"):
        items = row[field]
        if not isinstance(items, list):
            raise ValueError(f"{field} must be an array")
        for item in items:
            _validate_term(item, field)

    tags = row["tags"]
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("tags must be an array of strings")
    if not isinstance(row["attributes"], dict):
        raise ValueError("attributes must be an object")


def _validate_link_row(row: Any) -> None:
    """Enforce every rule of packages/schema/link.schema.json in fast Python."""
    if not isinstance(row, dict):
        raise ValueError("link must be an object")
    if row.keys() != _LINK_KEYS:
        missing = _LINK_KEYS - row.keys()
        extra = row.keys() - _LINK_KEYS
        if missing:
            raise ValueError(f"missing required link fields: {sorted(missing)}")
        raise ValueError(f"unexpected link fields: {sorted(extra)}")

    for key in ("id", "sourceId", "targetId", "relation", "rationale", "model"):
        if not isinstance(row[key], str):
            raise ValueError(f"{key} must be a string")
    confidence = row["confidence"]
    if not _is_number(confidence) or not (0 <= confidence <= 1):
        raise ValueError("confidence must be a number in [0, 1]")
    if not isinstance(row["citations"], (list, dict)):
        raise ValueError("citations must be an array or object")


def _check_live_event(row: dict[str, Any]) -> bool:
    try:
        _validate_event_row(row)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"skipped event {row.get('id') if isinstance(row, dict) else '?'}: {exc}", file=sys.stderr)
        return False
    return True


_check_live_event._logs_errors = True  # type: ignore[attr-defined]


def _validate_rows(data: Any, kind: str) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise ValueError(f"{kind} data is not a JSON array")
    validator = _validate_event_row if kind == "event" else _validate_link_row
    for index, row in enumerate(data):
        try:
            validator(row)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{kind} row {index} violates the shared schema: {exc}") from exc
    return data


def _usable_rows(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """Database rows that pass the shared schema. A malformed row is logged and omitted; the
    rest are served, even when that leaves none."""
    validator = _validate_event_row if kind == "event" else _validate_link_row
    usable = []
    for index, row in enumerate(rows):
        try:
            validator(row)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"skipped {kind} {row.get('id') if isinstance(row, dict) else index}: {exc}", file=sys.stderr)
        else:
            usable.append(row)
    return usable


def _link_summary(link: dict[str, Any]) -> dict[str, Any]:
    return {**link, "rationale": "", "citations": [], "model": ""}


def _load_json_array(path: Path, kind: str) -> list[dict[str, Any]]:
    return _validate_rows(_load_json(path), kind)


def _load_events_cache() -> tuple[list[dict[str, Any]], str]:
    """Without a database, the bundled samples (then any snapshot). With one, only the last
    real snapshot: a configured site never shows sample events. Raises 503 if nothing is readable."""
    if database_configured():
        order: tuple[tuple[Path, str], ...] = ((EVENTS_SNAPSHOT, "snapshot"),)
    else:
        order = ((EVENTS_FIXTURE, "fixture"), (EVENTS_SNAPSHOT, "snapshot"))
    errors: list[str] = []
    for path, label in order:
        if not path.is_file():
            errors.append(f"{label} missing ({path})")
            continue
        try:
            return _load_json_array(path, "event"), label
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"{label} unreadable: {exc}")
    raise HTTPException(
        status_code=503,
        detail={
            "error": "No cached events available",
            "failingSource": "database" if database_configured() else "fixtures",
            "reasons": errors,
        },
    )


def _load_links_cache() -> tuple[list[dict[str, Any]], str]:
    """Without a database, the bundled samples (then any snapshot). With one, only the last
    real snapshot: a configured site never shows sample links. Raises 503 if nothing is readable."""
    if database_configured():
        order: tuple[tuple[Path, str], ...] = ((LINKS_SNAPSHOT, "snapshot"),)
    else:
        order = ((LINKS_FIXTURE, "fixture"), (LINKS_SNAPSHOT, "snapshot"))
    errors: list[str] = []
    for path, label in order:
        if not path.is_file():
            errors.append(f"{label} missing ({path})")
            continue
        try:
            return _load_json_array(path, "link"), label
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"{label} unreadable: {exc}")
    raise HTTPException(
        status_code=503,
        detail={
            "error": "No cached links available",
            "failingSource": "database" if database_configured() else "fixtures",
            "reasons": errors,
        },
    )


def _atomic_write_json(path: Path, payload: Any, *, indent: int | None = None) -> None:
    """Readers see either the old file or a complete replacement. Opens the temporary file
    before serializing so read-only filesystems fail immediately without wasting CPU."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
            handle.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _write_snapshot(events: list[dict[str, Any]], *, last_ingest_at: str | None) -> None:
    """Best-effort last-good write after a complete unfiltered MART read."""
    try:
        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(EVENTS_SNAPSHOT, events)
        meta = {
            **_read_snapshot_meta(),
            "lastIngestAt": last_ingest_at,
            "savedAt": _now_iso(),
            "eventCount": len(events),
        }
        _atomic_write_json(SNAPSHOT_META, meta, indent=2)
        _remember_last_ingest(last_ingest_at)
    except OSError:
        pass


def _write_links_snapshot(links: list[dict[str, Any]]) -> None:
    try:
        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(LINKS_SNAPSHOT, links)
    except OSError:
        pass


def _use_fixtures() -> bool:
    # Sample data is only for running without a database.
    return not database_configured()


def _source_status(*, database: str, data_source: str) -> dict[str, str]:
    # Warehouse availability does not prove the feeds ingested successfully.
    feed_status = "fixture" if data_source == "fixture" else "unknown"
    status = {"news": feed_status, "gdelt": feed_status, "database": database}
    if data_source != "fixture":
        stored = _read_snapshot_meta().get("sourceStatus", {})
        if isinstance(stored, dict):
            for source in ("news", "gdelt"):
                value = stored.get(source)
                if isinstance(value, str) and value in {"ok", "error", "dark", "unknown"}:
                    status[source] = value
    return status


def _parse_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timezone required")
        return parsed
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="start/end must be ISO-8601 timestamps with a timezone") from exc


def _event_time(event: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(event["occurredAt"].replace("Z", "+00:00"))


def _filtered_events(
    events: list[dict[str, Any]],
    *,
    types: str | None,
    start: datetime | None,
    end: datetime | None,
    min_significance: float,
) -> list[dict[str, Any]]:
    layer_ids = {part.strip() for part in types.split(",") if part.strip()} if types else None

    out: list[dict[str, Any]] = []
    for event in events:
        if layer_ids and event["layerId"] not in layer_ids:
            continue
        if float(event["significance"]) < min_significance:
            continue
        occurred = _event_time(event)
        if start and occurred < start:
            continue
        if end and occurred >= end:
            continue
        out.append(event)
    return out


def _page_events(events: list[dict[str, Any]], limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
    # Bind an offset to the actual result set so a refresh cannot silently skip
    # or duplicate events halfway through paging. Restart on a 409 response.
    fingerprint = hashlib.sha256(json.dumps(events, sort_keys=True).encode()).hexdigest()
    offset = 0
    if cursor is not None:
        try:
            if len(cursor) > 512:
                raise ValueError("cursor too long")
            data = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            if not isinstance(data, dict):
                raise ValueError("invalid cursor payload")
            if data.get("v") == 2:
                raise HTTPException(409, detail="Events changed; restart pagination without a cursor")
            offset = data["offset"]
            if type(offset) is not int or offset < 0 or not isinstance(data["fingerprint"], str):
                raise ValueError("invalid cursor payload")
        except HTTPException:
            raise
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise HTTPException(422, detail="Invalid event cursor") from exc
        if data["fingerprint"] != fingerprint:
            raise HTTPException(409, detail="Events changed; restart pagination without a cursor")
    end = offset + limit
    next_cursor = None
    if end < len(events):
        next_cursor = base64.urlsafe_b64encode(json.dumps({"offset": end, "fingerprint": fingerprint}).encode()).decode()
    return events[offset:end], next_cursor


def _load_events_fallback(ping: DatabasePing) -> tuple[list[dict[str, Any]], dict[str, str], str]:
    """Database dark or erroring -> the last good snapshot, never sample data."""
    try:
        events, label = _load_events_cache()
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
        detail = {
            **detail,
            "failingSource": "database",
            "databaseStatus": ping.status,
            "databaseDetail": ping.detail,
        }
        raise HTTPException(status_code=503, detail=detail) from exc

    database_status = ping.status if ping.status in {"dark", "error"} else "dark"
    detail = ping.detail or f"Serving {label} after database {database_status}"
    return events, _source_status(database=database_status, data_source=label), detail


@app.get("/health")
def health() -> dict[str, Any]:
    """Lightweight single-connection database health check without scanning all events."""
    ping = check_database_health()
    data_source = "warehouse"
    last_ingest = _resolved_last_ingest(ping.last_ingest_at)
    ok = ping.status == "ok"
    detail = ping.detail
    if ping.status != "ok":
        try:
            _, data_source = _load_events_cache()
            ok = True
        except HTTPException:
            data_source = "unavailable"
            detail = f"{detail or 'Warehouse unavailable'}; no readable event cache"
    return {
        "ok": ok,
        "usingFixtures": data_source == "fixture",
        "dataSource": data_source,
        "sourceStatus": _source_status(database=ping.status, data_source=data_source),
        "database": ping.status,
        "warmupMs": ping.warmup_ms,
        "lastIngestAt": last_ingest,
        "detail": detail,
    }


@app.get("/events")
def list_events(
    types: str | None = None,
    start: str | None = None,
    end: str | None = None,
    minSignificance: float = 0,
    limit: int = Query(default=2000, ge=1, le=8000),
    cursor: str | None = None,
) -> dict[str, Any]:
    start_dt, end_dt = _parse_iso(start), _parse_iso(end)
    if start_dt is not None and end_dt is not None and start_dt > end_dt:
        raise HTTPException(status_code=422, detail="start must be before or equal to end")

    if _use_fixtures():
        events, label = _load_events_cache()
        filtered = _filtered_events(
            events,
            types=types,
            start=start_dt,
            end=end_dt,
            min_significance=minSignificance,
        )
        page, next_cursor = _page_events(filtered, limit, cursor)
        return {
            "generatedAt": _now_iso(),
            "sourceStatus": _source_status(database="fixture", data_source=label),
            "events": page,
            "nextCursor": next_cursor,
        }

    parsed_types = [part.strip() for part in types.split(",") if part.strip()] if types else None
    if parsed_types == []:
        parsed_types = None

    try:
        event_page, ping = fetch_mart_events_page(
            types=parsed_types,
            start=start_dt,
            end=end_dt,
            min_significance=minSignificance,
            limit=limit,
            cursor=cursor,
            validator=_check_live_event,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid event cursor") from exc
    except CursorStaleError as exc:
        raise HTTPException(status_code=409, detail="Events changed; restart pagination without a cursor") from exc

    if event_page is not None:
        last_ingest = _resolved_last_ingest(ping.last_ingest_at)
        if event_page.complete:
            _write_snapshot(event_page.events, last_ingest_at=last_ingest)
        return {
            "generatedAt": _now_iso(),
            "sourceStatus": _source_status(database="ok", data_source="warehouse"),
            "events": event_page.events,
            "nextCursor": event_page.next_cursor,
        }

    events, source_status, fallback_detail = _load_events_fallback(ping)
    filtered = _filtered_events(
        events,
        types=types,
        start=start_dt,
        end=end_dt,
        min_significance=minSignificance,
    )
    page, next_cursor = _page_events(filtered, limit, cursor)
    return {
        "generatedAt": _now_iso(),
        "sourceStatus": source_status,
        "events": page,
        "nextCursor": next_cursor,
        "fallbackDetail": fallback_detail,
    }


@app.get("/links")
def list_links() -> list[dict[str, Any]]:
    """Compact link summaries in one read, so the globe can draw arcs without fetching prose."""
    if _use_fixtures():
        links, _ = _load_links_cache()
        return [_link_summary(link) for link in links]

    links, _ping = fetch_mart_links_summary()
    if links is not None:
        summaries = [_link_summary(link) for link in _usable_rows(links, "link")]
        _write_links_snapshot(summaries)
        return summaries

    try:
        cached, _ = _load_links_cache()
    except HTTPException as exc:
        raise HTTPException(
            status_code=503,
            detail={"failingSource": "database", "error": "No usable links or link cache"},
        ) from exc
    return [_link_summary(link) for link in cached]


@app.get("/events/{event_id}/links")
def get_event_links(event_id: str) -> list[dict[str, Any]]:
    if _use_fixtures():
        events, _ = _load_events_cache()
        if not any(event["id"] == event_id for event in events):
            raise HTTPException(status_code=404, detail=f"event not found: {event_id}")
        links, _ = _load_links_cache()
        return [
            link
            for link in links
            if link["sourceId"] == event_id or link["targetId"] == event_id
        ]

    links, event_row, ping = fetch_event_links(event_id)
    if ping.status == "ok":
        _remember_last_ingest(ping.last_ingest_at)
        if event_row is None or not _check_live_event(event_row):
            raise HTTPException(status_code=404, detail=f"event not found: {event_id}")
        return _usable_rows(links or [], "link")

    events, _status, _detail = _load_events_fallback(ping)
    if not any(event["id"] == event_id for event in events):
        raise HTTPException(status_code=404, detail=f"event not found: {event_id}")
    try:
        cached_links, _ = _load_links_cache()
    except HTTPException as exc:
        raise HTTPException(
            status_code=503,
            detail={"failingSource": "database", "error": "No usable links or link cache"},
        ) from exc
    return [
        link
        for link in cached_links
        if link["sourceId"] == event_id or link["targetId"] == event_id
    ]


@app.get("/events/{event_id}")
def get_event(event_id: str) -> dict[str, Any]:
    if _use_fixtures():
        events, _ = _load_events_cache()
        for event in events:
            if event["id"] == event_id:
                return event
        raise HTTPException(status_code=404, detail=f"event not found: {event_id}")

    event, ping = fetch_mart_event(event_id)
    if ping.status == "ok":
        _remember_last_ingest(ping.last_ingest_at)
        if event is None or not _check_live_event(event):
            raise HTTPException(status_code=404, detail=f"event not found: {event_id}")
        return event

    events, _status, _detail = _load_events_fallback(ping)
    for cached_event in events:
        if cached_event["id"] == event_id:
            return cached_event
    raise HTTPException(status_code=404, detail=f"event not found: {event_id}")
