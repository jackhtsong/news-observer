"""Postgres (Neon) access for health checks, paged event reads, and links.

Fixture mode needs no DATABASE_URL. The connector imports only when a URL is set.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
# Only categories the shared Event schema still lists are served; rows of retired
# categories (such as the former natural-hazard layers) stay out of the API.
LAYER_IDS: list[str] = json.loads(
    (REPO_ROOT / "packages" / "schema" / "event.schema.json").read_text(encoding="utf-8")
)["properties"]["layerId"]["enum"]

_JSON_PRIMITIVES = {str, int, float, bool, type(None)}
_EVENTS_CACHE_MAX = 64
_EVENTS_CACHE: OrderedDict[tuple[Any, ...], EventPage] = OrderedDict()
_LINKS_CACHE: dict[str, list[dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()

_SINGLE_EVENT_SQL = """
SELECT
  e.event_id AS id,
  e.source,
  e.info_url AS source_url,
  e.image_url,
  e.category AS layer_id,
  e.subtype,
  e.title,
  e.summary,
  e.occurred_at,
  e.updated_at,
  e.ended_at,
  e.lng,
  e.lat,
  e.alt_m,
  e.geo_precision,
  e.geo_source,
  e.weight,
  e.significance,
  e.country_iso3,
  COALESCE(e.keywords, '[]'::jsonb) AS keywords,
  COALESCE(e.entities, '[]'::jsonb) AS entities,
  e.raw_ref,
  COALESCE(
    (
      SELECT array_agg(t.tag ORDER BY t.tag)
      FROM mart.event_tag t
      WHERE t.event_id = e.event_id
    ),
    ARRAY[]::text[]
  ) AS tags,
  CASE e.category
    WHEN 'conflict' THEN to_jsonb(cf) - 'event_id'
    WHEN 'protest' THEN to_jsonb(pr) - 'event_id'
    WHEN 'strategic_development' THEN to_jsonb(sd) - 'event_id'
    ELSE NULL
  END AS attributes
FROM mart.event e
LEFT JOIN mart.conflict cf ON e.category = 'conflict' AND cf.event_id = e.event_id
LEFT JOIN mart.protest pr ON e.category = 'protest' AND pr.event_id = e.event_id
LEFT JOIN mart.strategic_development sd ON e.category = 'strategic_development' AND sd.event_id = e.event_id
WHERE e.event_id = %(event_id)s AND e.category = ANY(%(layers)s)
"""


class CursorStaleError(Exception):
    """Raised when the underlying filtered event set changed since the cursor was minted."""


@dataclass
class EventPage:
    events: list[dict[str, Any]]
    next_cursor: str | None
    fingerprint: str = ""
    omitted_count: int = 0
    complete: bool = False


@dataclass
class DatabasePing:
    status: str  # ok | dark | error | fixture
    last_ingest_at: str | None
    detail: str | None = None
    warmup_ms: int | None = None


def clear_cache() -> None:
    """Reset the in-process version-validated query caches."""
    with _CACHE_LOCK:
        _EVENTS_CACHE.clear()
        _LINKS_CACHE.clear()


def load_repo_env() -> None:
    """Process environment wins, followed by .env, then legacy .env.local."""
    from dotenv import load_dotenv

    for name in (".env", ".env.local"):
        load_dotenv(REPO_ROOT / name, override=False)


def database_url() -> str:
    load_repo_env()
    return os.environ.get("DATABASE_URL", "").strip()


def database_configured() -> bool:
    return bool(database_url())


def _iso_z(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("+00:00"):
        text = text[:-6] + "Z"
    return text


def _iso_z_exact(value: Any) -> str | None:
    """UTC ISO string preserving sub-second precision when present (for keyset cursors)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        utc = value.astimezone(timezone.utc)
        if utc.microsecond:
            return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    return _iso_z(value)


def _fp_scalar(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _failure(what: str, exc: Exception) -> str:
    """A safe public detail (error type only), with the full error in the server log.

    The log line masks any password in a connection string, so it is safe in Vercel's logs;
    the response never carries the message, which can name the host or user.
    """
    message = re.sub(r"(://[^:/@\s]+:)[^@\s]+@", r"\1***@", str(exc))
    print(f"database {what}: {type(exc).__name__}: {message}", file=sys.stderr)
    reason = next((label for phrase, label in _KNOWN_FAILURES if phrase in message.lower()), None)
    return f"Database {what} ({type(exc).__name__}{': ' + reason if reason else ''})"


# Common connection failures, named in /health without any host, user, or password.
_KNOWN_FAILURES = (
    ("password authentication failed", "password authentication failed"),
    ("could not translate host name", "host name not found; check the connection string"),
    ("name or service not known", "host name not found; check the connection string"),
    ("invalid dsn", "malformed connection string"),
    ("invalid connection option", "malformed connection string"),
    ("missing \"=\"", "malformed connection string"),
    ("timeout expired", "connection timed out"),
    ("timed out", "connection timed out"),
    ("does not exist", "database, role, or endpoint does not exist"),
    ("endpoint is disabled", "Neon endpoint is disabled"),
    ("ssl", "TLS/SSL negotiation failed"),
    ("connection refused", "connection refused"),
)


def _ipv4_hostaddr(url: str) -> dict[str, str]:
    """{"hostaddr": IPv4} for the URL's host name, or {} when there is none to pin.

    Vercel functions cannot open outbound IPv6 connections, and Neon's host names resolve to
    IPv6 as well as IPv4, so a connection may try the IPv6 address and fail ("Cannot assign
    requested address"). Pinning the IPv4 address avoids that; libpq still sends `host` for
    TLS verification and SNI, which Neon uses to route to the right endpoint.
    """
    import socket

    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(url)
    host, port = str(params.get("host") or ""), str(params.get("port") or "5432")
    if not host or params.get("hostaddr") or "," in host + port or host.startswith("/") or not port.isdigit():
        return {}  # already pinned, several hosts, a Unix socket, or no host
    try:
        socket.inet_pton(socket.AF_INET, host)
        return {}  # already an IPv4 literal
    except OSError:
        pass
    try:
        infos = socket.getaddrinfo(host, int(port), socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return {}  # let libpq report the lookup failure itself
    return {"hostaddr": infos[0][4][0]} if infos else {}


def _connect():
    import psycopg

    url = database_url()
    # Neon's pooled (PgBouncer) URLs reject startup options such as `-c statement_timeout`,
    # so the query limit is set after connecting; it holds for the connection's transaction,
    # which is all one API read uses. Poolers also cannot keep prepared statements, so
    # psycopg's automatic preparation is off.
    conn = psycopg.connect(url, connect_timeout=5, sslmode="require", prepare_threshold=None, **_ipv4_hostaddr(url))
    try:
        conn.execute("SET statement_timeout = 10000")
    except Exception:
        conn.close()
        raise
    return conn


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _json_safe(value: Any) -> Any:
    if type(value) in _JSON_PRIMITIVES:
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return _iso_z(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def clean_terms(value: Any) -> list[dict[str, Any]]:
    """Keywords or entities in the shared `term` shape. Gemini sometimes returns bare strings,
    leaves out `type`, or scores 0-100; fix what can be fixed and drop the rest."""
    if not value:
        return []
    if isinstance(value, str):
        value = _json_value(value)
    if not isinstance(value, list):
        return []
    terms: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, str):
            text = item.strip()
            if text:
                terms.append({"text": text, "type": "topic"})
            continue
        if not isinstance(item, dict):
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        text = raw_text.strip()
        if not text:
            continue
        kind = item.get("type")
        term: dict[str, Any] = {
            key: _json_safe(val)
            for key, val in item.items()
            if key not in ("relevance", "confidence")
        }
        term["text"] = text
        term["type"] = kind if isinstance(kind, str) and kind else "topic"
        for key in ("relevance", "confidence"):
            score = item.get(key)
            if isinstance(score, Decimal):
                score = float(score)
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                score = score / 100 if 1 < score <= 100 else score
                if 0 <= score <= 1:
                    term[key] = float(score)
        terms.append(term)
    return terms


def _clean_attributes(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    data = _json_value(value) if isinstance(value, str) else value
    if not isinstance(data, dict) or not data:
        return {}
    cleaned: dict[str, Any] = {}
    for key, item in data.items():
        if item is None or key == "event_id":
            continue
        cleaned[key] = _json_safe(item)
    return cleaned


def _row_to_event(row: dict[str, Any]) -> dict[str, Any]:
    raw_tags = row.get("tags")
    if isinstance(raw_tags, str):
        raw_tags = _json_value(raw_tags)
    occurred_at = _iso_z(row.get("occurred_at"))
    updated_at = _iso_z(row.get("updated_at")) or occurred_at
    ended_at = _iso_z(row.get("ended_at"))
    return {
        "id": _json_safe(row["id"]),
        "source": _json_safe(row["source"]),
        "sourceUrl": _json_safe(row.get("source_url")),
        "imageUrl": _json_safe(row.get("image_url")),
        "layerId": _json_safe(row["layer_id"]),
        "subtype": _json_safe(row.get("subtype")),
        "title": _json_safe(row["title"]),
        "summary": _json_safe(row.get("summary")),
        "occurredAt": occurred_at,
        "updatedAt": updated_at,
        "endedAt": ended_at,
        "lng": _json_safe(row["lng"]),
        "lat": _json_safe(row["lat"]),
        "altM": _json_safe(row.get("alt_m")),
        "geoPrecision": _json_safe(row["geo_precision"]),
        "geoSource": _json_safe(row["geo_source"]),
        "weight": _json_safe(row.get("weight")),
        "significance": _json_safe(row["significance"]),
        "countryIso3": _json_safe(row.get("country_iso3")),
        "keywords": clean_terms(row.get("keywords")),
        "entities": clean_terms(row.get("entities")),
        "rawRef": _json_safe(row.get("raw_ref")),
        "tags": [_json_safe(tag) for tag in raw_tags] if isinstance(raw_tags, list) else [],
        "attributes": _clean_attributes(row.get("attributes")),
    }


def _read_last_ingest(conn: Any, cur: Any) -> str | None:
    try:
        cur.execute("SELECT MAX(pulled_at) FROM raw.ingest_batch")
        row = cur.fetchone()
        return _iso_z(row[0] if row else None)
    except Exception:  # noqa: BLE001 — schema may not be applied yet
        conn.rollback()
        return None


_SNAPSHOT_CURSOR = object()


def _decode_cursor(cursor: str) -> tuple[str, datetime, str] | object:
    try:
        if len(cursor) > 512:
            raise ValueError("cursor too long")
        raw = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("cursor not an object")
        if set(data.keys()) == {"offset", "fingerprint"}:
            offset = data["offset"]
            fp = data["fingerprint"]
            if type(offset) is int and offset >= 0 and isinstance(fp, str):
                return _SNAPSHOT_CURSOR
            raise ValueError("invalid snapshot cursor fields")
        version = data.get("v")
        fp = data.get("fp")
        at = data.get("at")
        event_id = data.get("id")
        if type(version) is not int or version != 2:
            raise ValueError("unsupported cursor version")
        if not isinstance(fp, str) or not isinstance(at, str) or not isinstance(event_id, str) or not event_id:
            raise ValueError("invalid cursor fields")
        parsed_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        if parsed_at.tzinfo is None:
            raise ValueError("cursor timestamp missing timezone")
        return fp, parsed_at, event_id
    except (ValueError, KeyError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid event cursor") from exc


def _encode_cursor(fingerprint: str, occurred_at: str, event_id: str) -> str:
    payload = {"v": 2, "fp": fingerprint, "at": occurred_at, "id": event_id}
    return base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def _events_page_sql(where_sql: str, keyset_sql: str) -> str:
    return f"""
    WITH page AS (
      SELECT e.event_id, e.source, e.info_url, e.image_url, e.category, e.subtype,
             e.title, e.summary, e.occurred_at, e.updated_at, e.ended_at,
             e.lng, e.lat, e.alt_m, e.geo_precision, e.geo_source,
             e.weight, e.significance, e.country_iso3, e.keywords, e.entities, e.raw_ref
      FROM mart.event e
      WHERE {where_sql}
        {keyset_sql}
      ORDER BY e.occurred_at DESC, e.event_id ASC
      LIMIT %(fetch_limit)s
    ),
    page_tags AS (
      SELECT t.event_id, array_agg(t.tag ORDER BY t.tag) AS tags
      FROM mart.event_tag t
      JOIN page p ON p.event_id = t.event_id
      GROUP BY t.event_id
    )
    SELECT p.event_id AS id, p.source, p.info_url AS source_url, p.image_url,
           p.category AS layer_id, p.subtype, p.title, p.summary,
           p.occurred_at, p.updated_at, p.ended_at, p.lng, p.lat, p.alt_m,
           p.geo_precision, p.geo_source, p.weight, p.significance, p.country_iso3,
           COALESCE(p.keywords, '[]'::jsonb) AS keywords,
           COALESCE(p.entities, '[]'::jsonb) AS entities,
           p.raw_ref,
           COALESCE(pt.tags, ARRAY[]::text[]) AS tags,
           CASE p.category
             WHEN 'conflict' THEN to_jsonb(cf) - 'event_id'
             WHEN 'protest' THEN to_jsonb(pr) - 'event_id'
             WHEN 'strategic_development' THEN to_jsonb(sd) - 'event_id'
             ELSE NULL
           END AS attributes
    FROM page p
    LEFT JOIN page_tags pt ON pt.event_id = p.event_id
    LEFT JOIN mart.conflict cf ON p.category = 'conflict' AND cf.event_id = p.event_id
    LEFT JOIN mart.protest pr ON p.category = 'protest' AND pr.event_id = p.event_id
    LEFT JOIN mart.strategic_development sd ON p.category = 'strategic_development' AND sd.event_id = p.event_id
    ORDER BY p.occurred_at DESC, p.event_id ASC
    """


def _fetch_single_event_row(cur: Any, event_id: str) -> dict[str, Any] | None:
    cur.execute(_SINGLE_EVENT_SQL, {"event_id": event_id, "layers": LAYER_IDS})
    row = cur.fetchone()
    if row is None:
        return None
    columns = [col.name for col in cur.description]
    return _row_to_event(dict(zip(columns, row, strict=True)))


def ping_and_warmup(*, fetch_last_ingest: bool = True) -> DatabasePing:
    if not database_configured():
        return DatabasePing(
            status="fixture",
            last_ingest_at=None,
            detail="DATABASE_URL unset; fixture mode",
        )

    started = time.perf_counter()
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001 — surface network and auth failures
        return DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("connection unavailable", exc),
        )

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
            warmup_ms = int((time.perf_counter() - started) * 1000)
            last_ingest_at = _read_last_ingest(conn, cur) if fetch_last_ingest else None
            return DatabasePing(
                status="ok",
                last_ingest_at=last_ingest_at,
                warmup_ms=warmup_ms,
            )
    except Exception as exc:  # noqa: BLE001
        return DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("warmup failed", exc),
            warmup_ms=int((time.perf_counter() - started) * 1000),
        )
    finally:
        conn.close()


def check_database_health() -> DatabasePing:
    """Single-connection O(1) health probe: SELECT 1, last ingest, and mart.event readability."""
    if not database_configured():
        return DatabasePing(
            status="fixture",
            last_ingest_at=None,
            detail="DATABASE_URL unset; fixture mode",
        )

    started = time.perf_counter()
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        return DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("connection unavailable", exc),
        )

    try:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT 1")
                cur.fetchone()
            except Exception as exc:  # noqa: BLE001
                return DatabasePing(
                    status="dark",
                    last_ingest_at=None,
                    detail=_failure("warmup failed", exc),
                    warmup_ms=int((time.perf_counter() - started) * 1000),
                )
            warmup_ms = int((time.perf_counter() - started) * 1000)
            last_ingest_at = _read_last_ingest(conn, cur)
            try:
                cur.execute(
                    "SELECT 1 FROM mart.event WHERE category = ANY(%(layers)s) LIMIT 1",
                    {"layers": LAYER_IDS},
                )
                cur.fetchone()
            except Exception:  # noqa: BLE001
                return DatabasePing(
                    status="error",
                    last_ingest_at=last_ingest_at,
                    detail="mart.event unavailable",
                    warmup_ms=warmup_ms,
                )
            return DatabasePing(
                status="ok",
                last_ingest_at=last_ingest_at,
                detail=None,
                warmup_ms=warmup_ms,
            )
    finally:
        conn.close()


def fetch_mart_events_page(
    *,
    types: list[str] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    min_significance: float = 0,
    limit: int = 2000,
    cursor: str | None = None,
    validator: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[EventPage | None, DatabasePing]:
    """Read one filtered, keyset-paged slice of mart.event on a single connection."""
    cursor_data = _decode_cursor(cursor) if cursor is not None else None

    if not database_configured():
        return None, DatabasePing(
            status="fixture",
            last_ingest_at=None,
            detail="DATABASE_URL unset; fixture mode",
        )

    if types is None:
        layers = list(LAYER_IDS)
    else:
        wanted = set(types)
        layers = [layer for layer in LAYER_IDS if layer in wanted]

    started = time.perf_counter()
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        return None, DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("connection unavailable on event read", exc),
        )

    warmup_ms = int((time.perf_counter() - started) * 1000)
    last_ingest_at: str | None = None
    try:
        with conn.cursor() as cur:
            last_ingest_at = _read_last_ingest(conn, cur)
            if cursor_data is _SNAPSHOT_CURSOR:
                cur.execute(
                    "SELECT 1 FROM mart.event WHERE category = ANY(%(layers)s) LIMIT 1",
                    {"layers": LAYER_IDS},
                )
                cur.fetchone()
                clear_cache()
                raise CursorStaleError("Events changed; restart pagination without a cursor")

            where_clauses = [
                "e.category = ANY(%(layers)s)",
                "e.significance >= %(min_significance)s",
            ]
            params: dict[str, Any] = {
                "layers": layers,
                "min_significance": float(min_significance),
            }
            if start is not None:
                where_clauses.append("e.occurred_at >= %(start)s")
                params["start"] = start
            if end is not None:
                where_clauses.append("e.occurred_at < %(end)s")
                params["end"] = end
            where_sql = " AND ".join(where_clauses)

            cur.execute(
                f"""
                SELECT
                  COUNT(*),
                  COALESCE(SUM(e.significance), 0),
                  MAX(e.ingested_at),
                  MAX(e.updated_at),
                  MAX(e.occurred_at),
                  MIN(e.event_id),
                  MAX(e.event_id)
                FROM mart.event e
                WHERE {where_sql}
                """,
                params,
            )
            fp_row = cur.fetchone() or (0, 0, None, None, None, None, None)
            fp_payload = [
                *(_fp_scalar(item) for item in fp_row),
                layers,
                _iso_z(start),
                _iso_z(end),
                float(min_significance),
            ]
            fingerprint = hashlib.sha256(
                json.dumps(fp_payload, separators=(",", ":")).encode("utf-8")
            ).hexdigest()

            if cursor_data is not None and cursor_data[0] != fingerprint:
                clear_cache()
                raise CursorStaleError("Events changed; restart pagination without a cursor")

            cache_key = (
                fingerprint,
                tuple(layers),
                _iso_z(start),
                _iso_z(end),
                float(min_significance),
                limit,
                cursor,
                validator is not None,
            )
            with _CACHE_LOCK:
                cached = _EVENTS_CACHE.get(cache_key)
                if cached is not None:
                    _EVENTS_CACHE.move_to_end(cache_key)
                    return (
                        EventPage(
                            events=list(cached.events),
                            next_cursor=cached.next_cursor,
                            fingerprint=cached.fingerprint,
                            omitted_count=cached.omitted_count,
                            complete=cached.complete,
                        ),
                        DatabasePing("ok", last_ingest_at, None, warmup_ms),
                    )

            valid: list[dict[str, Any]] = []
            valid_raw_at: list[Any] = []
            omitted_count = 0
            has_more = False
            need = limit + 1
            key_at: Any = cursor_data[1] if cursor_data is not None else None
            key_id: str | None = cursor_data[2] if cursor_data is not None else None

            while True:
                query_params = dict(params)
                query_params["fetch_limit"] = need
                if key_at is not None and key_id is not None:
                    keyset_sql = (
                        "AND (e.occurred_at < %(c_at)s "
                        "OR (e.occurred_at = %(c_at)s AND e.event_id > %(c_id)s))"
                    )
                    query_params["c_at"] = key_at
                    query_params["c_id"] = key_id
                else:
                    keyset_sql = ""

                cur.execute(_events_page_sql(where_sql, keyset_sql), query_params)
                columns = [col.name for col in cur.description]
                raw_rows = cur.fetchall()
                if not raw_rows:
                    has_more = False
                    break

                last_row_dict: dict[str, Any] | None = None
                for raw_row in raw_rows:
                    row_dict = dict(zip(columns, raw_row, strict=True))
                    last_row_dict = row_dict
                    event = _row_to_event(row_dict)
                    if validator is None:
                        valid.append(event)
                        valid_raw_at.append(row_dict.get("occurred_at"))
                        continue
                    try:
                        accepted = bool(validator(event))
                    except (ValueError, KeyError, TypeError, AttributeError) as exc:
                        accepted = False
                        print(f"skipped event {event.get('id')}: {exc}", file=sys.stderr)
                    else:
                        if not accepted and not getattr(validator, "_logs_errors", False):
                            print(
                                f"skipped event {event.get('id')}: violates the shared schema",
                                file=sys.stderr,
                            )
                    if accepted:
                        valid.append(event)
                        valid_raw_at.append(row_dict.get("occurred_at"))
                    else:
                        omitted_count += 1

                if len(valid) >= limit + 1:
                    has_more = True
                    break
                if len(raw_rows) < need:
                    has_more = False
                    break
                assert last_row_dict is not None
                key_at = last_row_dict.get("occurred_at")
                key_id = last_row_dict.get("id")
                if key_at is None or not key_id:
                    has_more = False
                    break
                need = (limit + 1) - len(valid)

            page_events = valid[:limit]
            next_cursor = None
            if has_more and page_events:
                last_at = _iso_z_exact(valid_raw_at[limit - 1]) or page_events[-1]["occurredAt"]
                next_cursor = _encode_cursor(fingerprint, last_at, page_events[-1]["id"])

            complete = (
                types is None
                and start is None
                and end is None
                and min_significance <= 0
                and cursor is None
                and next_cursor is None
            )
            page = EventPage(
                events=page_events,
                next_cursor=next_cursor,
                fingerprint=fingerprint,
                omitted_count=omitted_count,
                complete=complete,
            )
            with _CACHE_LOCK:
                _EVENTS_CACHE[cache_key] = page
                _EVENTS_CACHE.move_to_end(cache_key)
                while len(_EVENTS_CACHE) > _EVENTS_CACHE_MAX:
                    _EVENTS_CACHE.popitem(last=False)

            return (
                EventPage(
                    events=list(page.events),
                    next_cursor=page.next_cursor,
                    fingerprint=page.fingerprint,
                    omitted_count=page.omitted_count,
                    complete=page.complete,
                ),
                DatabasePing("ok", last_ingest_at, None, warmup_ms),
            )
    except CursorStaleError:
        raise
    except Exception:  # noqa: BLE001
        return None, DatabasePing(
            status="error",
            last_ingest_at=last_ingest_at,
            detail="mart.event unavailable",
            warmup_ms=warmup_ms,
        )
    finally:
        conn.close()


def fetch_mart_event(event_id: str) -> tuple[dict[str, Any] | None, DatabasePing]:
    """Read a single event by event_id on one connection."""
    if not database_configured():
        return None, DatabasePing(
            status="fixture",
            last_ingest_at=None,
            detail="DATABASE_URL unset; fixture mode",
        )

    started = time.perf_counter()
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        return None, DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("connection unavailable on event read", exc),
        )

    warmup_ms = int((time.perf_counter() - started) * 1000)
    last_ingest_at: str | None = None
    try:
        with conn.cursor() as cur:
            last_ingest_at = _read_last_ingest(conn, cur)
            event = _fetch_single_event_row(cur, event_id)
            return event, DatabasePing("ok", last_ingest_at, None, warmup_ms)
    except Exception:  # noqa: BLE001
        return None, DatabasePing(
            status="error",
            last_ingest_at=last_ingest_at,
            detail="mart.event unavailable",
            warmup_ms=warmup_ms,
        )
    finally:
        conn.close()


def fetch_mart_links_summary() -> tuple[list[dict[str, Any]] | None, DatabasePing]:
    """Read compact EventLink summaries for all links whose endpoints are valid events."""
    if not database_configured():
        return None, DatabasePing(
            status="fixture",
            last_ingest_at=None,
            detail="DATABASE_URL unset; fixture mode",
        )

    started = time.perf_counter()
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        return None, DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("connection unavailable on link read", exc),
        )

    warmup_ms = int((time.perf_counter() - started) * 1000)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT l.cnt, l.min_id, l.max_id, l.sum_conf, e.cnt, e.max_ingested
                FROM (
                  SELECT
                    COUNT(*) AS cnt,
                    MIN(link_id) AS min_id,
                    MAX(link_id) AS max_id,
                    COALESCE(SUM(confidence), 0) AS sum_conf
                  FROM mart.event_link
                ) l
                CROSS JOIN (
                  SELECT COUNT(*) AS cnt, MAX(ingested_at) AS max_ingested
                  FROM mart.event
                  WHERE category = ANY(%(layers)s)
                ) e
                """,
                {"layers": LAYER_IDS},
            )
            ver_row = cur.fetchone() or (0, None, None, 0, 0, None)
            version = json.dumps(
                [_fp_scalar(item) for item in ver_row],
                separators=(",", ":"),
            )
            with _CACHE_LOCK:
                cached = _LINKS_CACHE.get(version)
                if cached is not None:
                    return list(cached), DatabasePing("ok", None, None, warmup_ms)

            cur.execute(
                """
                SELECT l.link_id, l.source_id, l.target_id, l.relation, l.confidence
                FROM mart.event_link l
                JOIN mart.event s ON s.event_id = l.source_id AND s.category = ANY(%(layers)s)
                JOIN mart.event t ON t.event_id = l.target_id AND t.category = ANY(%(layers)s)
                ORDER BY l.link_id
                """,
                {"layers": LAYER_IDS},
            )
            links = [
                {
                    "id": link_id,
                    "sourceId": source_id,
                    "targetId": target_id,
                    "relation": relation,
                    "confidence": float(confidence) if isinstance(confidence, Decimal) else confidence,
                    "rationale": "",
                    "citations": [],
                    "model": "",
                }
                for link_id, source_id, target_id, relation, confidence in cur.fetchall()
            ]
            with _CACHE_LOCK:
                _LINKS_CACHE.clear()
                _LINKS_CACHE[version] = links
            return list(links), DatabasePing("ok", None, None, warmup_ms)
    except Exception:  # noqa: BLE001
        return None, DatabasePing(
            status="error",
            last_ingest_at=None,
            detail="mart.event_link unavailable",
            warmup_ms=warmup_ms,
        )
    finally:
        conn.close()


def fetch_event_links(
    event_id: str,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, DatabasePing]:
    """Read one event and every full EventLink touching it on a single connection."""
    if not database_configured():
        return None, None, DatabasePing(
            status="fixture",
            last_ingest_at=None,
            detail="DATABASE_URL unset; fixture mode",
        )

    started = time.perf_counter()
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        return None, None, DatabasePing(
            status="dark",
            last_ingest_at=None,
            detail=_failure("connection unavailable on event links read", exc),
        )

    warmup_ms = int((time.perf_counter() - started) * 1000)
    last_ingest_at: str | None = None
    try:
        with conn.cursor() as cur:
            last_ingest_at = _read_last_ingest(conn, cur)
            event_row = _fetch_single_event_row(cur, event_id)
            if event_row is None:
                return [], None, DatabasePing("ok", last_ingest_at, None, warmup_ms)

            cur.execute(
                """
                SELECT l.link_id, l.source_id, l.target_id, l.relation, l.confidence,
                       l.rationale, l.citations, l.model
                FROM mart.event_link l
                JOIN mart.event s ON s.event_id = l.source_id AND s.category = ANY(%(layers)s)
                JOIN mart.event t ON t.event_id = l.target_id AND t.category = ANY(%(layers)s)
                WHERE l.source_id = %(event_id)s OR l.target_id = %(event_id)s
                ORDER BY l.link_id
                """,
                {"event_id": event_id, "layers": LAYER_IDS},
            )
            links: list[dict[str, Any]] = []
            for (
                link_id,
                source_id,
                target_id,
                relation,
                confidence,
                rationale,
                citations,
                model,
            ) in cur.fetchall():
                parsed = _json_value(citations)
                links.append({
                    "id": link_id,
                    "sourceId": source_id,
                    "targetId": target_id,
                    "relation": relation,
                    "confidence": float(confidence) if isinstance(confidence, Decimal) else confidence,
                    "rationale": rationale or "",
                    "citations": _json_safe(parsed) if isinstance(parsed, (list, dict)) else [],
                    "model": model or "",
                })
            return links, event_row, DatabasePing("ok", last_ingest_at, None, warmup_ms)
    except Exception:  # noqa: BLE001
        return None, None, DatabasePing(
            status="error",
            last_ingest_at=last_ingest_at,
            detail="mart.event_link unavailable",
            warmup_ms=warmup_ms,
        )
    finally:
        conn.close()
