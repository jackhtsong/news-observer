"""Exercise the database adapter contract without accessing a live database."""

import base64
import contextlib
import io
import json
import logging
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import db

EVENT_COLUMNS = (
    "id",
    "source",
    "source_url",
    "image_url",
    "layer_id",
    "subtype",
    "title",
    "summary",
    "occurred_at",
    "updated_at",
    "ended_at",
    "lng",
    "lat",
    "alt_m",
    "geo_precision",
    "geo_source",
    "weight",
    "significance",
    "country_iso3",
    "keywords",
    "entities",
    "raw_ref",
    "tags",
    "attributes",
)

LINK_FULL_COLUMNS = (
    "id",
    "source_id",
    "target_id",
    "relation",
    "confidence",
    "rationale",
    "citations",
    "model",
)

LINK_SUMMARY_COLUMNS = (
    "id",
    "source_id",
    "target_id",
    "relation",
    "confidence",
)

REPO_ROOT = Path(__file__).resolve().parents[3]


class _Col(tuple):
    """psycopg-compatible column metadata supporting both col[0] and col.name."""

    def __new__(cls, name: str):
        obj = super().__new__(cls, (name,))
        obj.name = name
        return obj


def _db_row(
    event_id: str,
    layer_id: str,
    significance: float,
    occurred_at: datetime,
    lat: float = 38.2,
    lng: float = -122.3,
    *,
    keywords=None,
    updated_at: datetime | None = None,
    tags=None,
) -> dict:
    return {
        "id": event_id,
        "source": "conflict_csv" if layer_id != "news" else "news",
        "source_url": f"https://example.com/{event_id}",
        "image_url": None,
        "layer_id": layer_id,
        "subtype": None,
        "title": f"Event {event_id}",
        "summary": None,
        "occurred_at": occurred_at,
        "updated_at": updated_at or occurred_at,
        "ended_at": None,
        "lng": Decimal(str(lng)),
        "lat": Decimal(str(lat)),
        "alt_m": None,
        "geo_precision": "city",
        "geo_source": "native",
        "weight": None,
        "significance": Decimal(str(significance)),
        "country_iso3": None,
        "keywords": [] if keywords is None else keywords,
        "entities": [],
        "raw_ref": None,
        "tags": [] if tags is None else tags,
        "attributes": {},
    }


def _split_top_level_select(sql: str) -> list[str]:
    """Return top-level SELECT expressions before FROM."""
    m = re.search(r"\bselect\b(.*?)\bfrom\b", sql, re.IGNORECASE | re.DOTALL)
    if not m:
        return ["1"]
    body = m.group(1)
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts or ["1"]


class FakeDbState:
    """In-memory state backing FakeConnection/FakeCursor for SQL contract tests."""

    def __init__(
        self,
        rows: list[dict] | None = None,
        *,
        last_ingest_at: datetime | None = None,
        links: list[tuple] | None = None,
        fail_mart_event: Exception | None = None,
    ):
        self.rows = list(rows or [])
        self.last_ingest_at = last_ingest_at
        self.links = list(links or [])
        self.fail_mart_event = fail_mart_event
        self.executed: list[tuple[str, object]] = []
        self.connections: list[FakeConnection] = []

    def connect(self) -> "FakeConnection":
        conn = FakeConnection(self)
        self.connections.append(conn)
        return conn


class FakeCursor:
    def __init__(self, state: FakeDbState):
        self.state = state
        self.description: list[_Col] = []
        self._rows: list[tuple] = []
        self._idx = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql: str, params=None):
        self.state.executed.append((sql, params))
        low = " ".join(sql.lower().split())
        self._idx = 0
        self.description = []
        self._rows = []

        if "mart.event" in low and self.state.fail_mart_event is not None:
            raise self.state.fail_mart_event

        # Health / simple probe: SELECT 1 (no FROM)
        if re.fullmatch(r"select\s+1\s*;?", low):
            self.description = [_Col("ok")]
            self._rows = [(1,)]
            return

        # mart.event_link queries
        if "mart.event_link" in low:
            # Distinguish version-check aggregate query from link data query
            if "count(" in low:
                exprs = _split_top_level_select(sql)
                max_link_id = max((r[0] for r in self.state.links), default=None)
                vals = []
                for expr in exprs:
                    el = expr.lower()
                    if "count(" in el:
                        vals.append(len(self.state.links))
                    elif "pulled_at" in el or "created_at" in el or "updated_at" in el:
                        vals.append(self.state.last_ingest_at)
                    elif "link_id" in el:
                        vals.append(max_link_id)
                    else:
                        vals.append(1)
                self.description = [_Col(f"c{i}") for i in range(len(vals))]
                self._rows = [tuple(vals)]
                return

            rows = self.state.links
            # Filter by event_id when querying single-event links
            event_id = self._extract_event_id(params)
            if event_id is not None and ("source_id" in low and "target_id" in low and "where" in low):
                rows = [r for r in rows if r[1] == event_id or r[2] == event_id]
            is_summary = "rationale" not in low and "citations" not in low and "model" not in low
            if is_summary:
                self.description = [_Col(c) for c in LINK_SUMMARY_COLUMNS]
                self._rows = [r[:5] for r in rows]
            else:
                self.description = [_Col(c) for c in LINK_FULL_COLUMNS]
                self._rows = [r for r in rows]
            return

        # Lightweight mart.event readability probe (SELECT ... FROM mart.event LIMIT 1)
        is_limit_one = "limit 1" in low or (
            "limit" in low and (
                params == (1,)
                or params == [1]
                or (isinstance(params, dict) and 1 in params.values())
            )
        )
        if (
            "mart.event" in low
            and "with " not in low
            and "event_id =" not in low
            and "event_id=" not in low
            and "count(" not in low
            and "max(" not in low
            and is_limit_one
        ):
            self.description = [_Col("ok")]
            self._rows = [(1,)] if self.state.rows else []
            return

        # Dataset metadata / fingerprint / ingest_batch aggregate queries
        if (
            "raw.ingest_batch" in low
            or (
                any(fn in low for fn in ("count(", "max(", "string_agg(", "md5("))
                and "with " not in low
                and "mart.event" in low
            )
        ):
            exprs = _split_top_level_select(sql)
            vals = []
            max_occ = max((r["occurred_at"] for r in self.state.rows), default=None)
            max_upd = max((r["updated_at"] for r in self.state.rows), default=None)
            max_id = max((r["id"] for r in self.state.rows), default=None)
            for expr in exprs:
                el = expr.lower()
                if "||" in el or "md5(" in el or "string_agg(" in el:
                    vals.append(f"{len(self.state.rows)}|{max_upd}|{max_occ}|{max_id}|{self.state.last_ingest_at}")
                elif "pulled_at" in el or "ingest_batch" in el:
                    vals.append(self.state.last_ingest_at)
                elif "count(" in el:
                    vals.append(len(self.state.rows))
                elif "updated_at" in el:
                    vals.append(max_upd)
                elif "occurred_at" in el:
                    vals.append(max_occ)
                elif "event_id" in el:
                    vals.append(max_id)
                else:
                    vals.append(1)
            self.description = [_Col(f"c{i}") for i in range(len(vals))]
            self._rows = [tuple(vals)]
            return

        # Single-event lookup by event_id
        if "mart.event" in low and "with " not in low and re.search(r"event_id\s*=", low):
            event_id = self._extract_event_id(params)
            layers = self._extract_layers(params)
            matched = [
                r for r in self.state.rows
                if r["id"] == event_id and (layers is None or r["layer_id"] in layers)
            ]
            self.description = [_Col(c) for c in EVENT_COLUMNS]
            self._rows = [tuple(r[c] for c in EVENT_COLUMNS) for r in matched[:1]]
            return

        # Main paged mart.event query
        if "mart.event" in low:
            filtered = self._filter_events(low, params)
            self.description = [_Col(c) for c in EVENT_COLUMNS]
            self._rows = [tuple(r[c] for c in EVENT_COLUMNS) for r in filtered]
            return

        self.description = [_Col("ok")]
        self._rows = [(1,)]

    def _extract_event_id(self, params) -> str | None:
        if isinstance(params, dict):
            for key in ("event_id", "id", "target_event_id"):
                if key in params and isinstance(params[key], str):
                    return params[key]
        elif isinstance(params, (tuple, list)):
            for val in params:
                if isinstance(val, str):
                    return val
        return None

    def _extract_layers(self, params) -> set[str] | None:
        if isinstance(params, dict):
            for key in ("layers", "types", "categories", "layer_ids"):
                val = params.get(key)
                if isinstance(val, (list, tuple, set)):
                    return set(val)
        elif isinstance(params, (tuple, list)):
            for val in params:
                if isinstance(val, (list, tuple, set)):
                    return set(val)
        return None

    def _filter_events(self, low: str, params) -> list[dict]:
        rows = sorted(
            self.state.rows,
            key=lambda r: (-r["occurred_at"].timestamp(), r["id"]),
        )
        layers = None
        start = None
        end = None
        min_sig = None
        cursor_ts = None
        cursor_id = None
        limit = None

        if isinstance(params, dict):
            layers = self._extract_layers(params)
            for k, v in params.items():
                kl = k.lower()
                if v is None or isinstance(v, (list, tuple, set)):
                    continue
                parsed_dt = v if isinstance(v, datetime) else None
                if parsed_dt is None and isinstance(v, str) and any(
                    tok in kl for tok in ("start", "end", "at", "ts", "time", "date", "occurred")
                ):
                    try:
                        parsed_dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                    except ValueError:
                        parsed_dt = None
                if kl in ("start", "start_at", "start_time", "since", "from_ts") and parsed_dt is not None:
                    start = parsed_dt
                elif kl in ("end", "end_at", "end_time", "until", "to_ts") and parsed_dt is not None:
                    end = parsed_dt
                elif "sig" in kl:
                    min_sig = float(v)
                elif "limit" in kl:
                    limit = int(v)
                elif parsed_dt is not None:
                    cursor_ts = parsed_dt
                elif isinstance(v, str):
                    cursor_id = v
        elif isinstance(params, (tuple, list)):
            # Best-effort positional extraction matched against SQL clauses
            p_iter = iter(params)
            for m in re.finditer(r"(\S+\s*(?:=|>=|<=|<|>|any|limit)\s*\(?%s)", low):
                clause = m.group(1)
                try:
                    val = next(p_iter)
                except StopIteration:
                    break
                if "limit" in clause and isinstance(val, int):
                    limit = val
                elif "any" in clause and isinstance(val, (list, tuple)):
                    layers = set(val)
                elif "significance" in clause and isinstance(val, (int, float, Decimal)):
                    min_sig = float(val)
                elif "occurred_at" in clause and ">=" in clause and isinstance(val, datetime):
                    start = val
                elif "occurred_at" in clause and "<" in clause and isinstance(val, datetime):
                    if cursor_ts is None and "event_id" in low and ">" in low and end is not None:
                        cursor_ts = val
                    elif end is None:
                        end = val
                    else:
                        cursor_ts = val
                elif "event_id" in clause and ">" in clause and isinstance(val, str):
                    cursor_id = val

        if limit is None:
            m = re.search(r"\blimit\s+(\d+)\b", low)
            if m:
                limit = int(m.group(1))

        out = []
        for r in rows:
            if layers is not None and r["layer_id"] not in layers:
                continue
            if start is not None and r["occurred_at"] < start:
                continue
            if end is not None and r["occurred_at"] >= end:
                continue
            if min_sig is not None and float(r["significance"]) < min_sig:
                continue
            if cursor_ts is not None and cursor_id is not None:
                if not (
                    r["occurred_at"] < cursor_ts
                    or (r["occurred_at"] == cursor_ts and r["id"] > cursor_id)
                ):
                    continue
            out.append(r)

        if limit is not None:
            out = out[:limit]
        return out

    def fetchone(self):
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self):
        rest = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rest


class FakeConnection:
    def __init__(self, state: FakeDbState):
        self.state = state
        self.closed = False
        self.close_calls = 0

    def cursor(self, *_args, **_kwargs):
        return FakeCursor(self.state)

    def execute(self, sql: str, params=None):
        cur = FakeCursor(self.state)
        cur.execute(sql, params)
        return cur

    def close(self):
        self.closed = True
        self.close_calls += 1

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        if hasattr(db, "clear_cache"):
            db.clear_cache()
        self.addCleanup(lambda: db.clear_cache() if hasattr(db, "clear_cache") else None)

    def test_environment_precedence_and_legacy_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / ".env").write_text('DATABASE_URL="postgresql://primary.invalid/db"\n')
            (root / ".env.local").write_text("DATABASE_URL=legacy\nGOOGLE_API_KEY=test-only\n")
            with patch.object(db, "REPO_ROOT", root), patch.dict(os.environ, {}, clear=True):
                db.load_repo_env()
                self.assertEqual(db.database_url(), "postgresql://primary.invalid/db")
                self.assertEqual(os.environ["GOOGLE_API_KEY"], "test-only")
                os.environ["DATABASE_URL"] = "process-wins"
                db.load_repo_env()
                self.assertEqual(db.database_url(), "process-wins")

    def test_terms_are_coerced_to_the_shared_shape(self):
        raw = json.dumps([
            "Ceasefire",
            {"text": " Gaza ", "relevance": 85},
            {"text": "UN", "type": "organization", "relevance": 0.9},
            {"text": "", "type": "topic"},
            {"type": "topic"},
            7,
            {"text": "Aid", "type": None, "confidence": -1},
        ])
        self.assertEqual(db.clean_terms(raw), [
            {"text": "Ceasefire", "type": "topic"},
            {"text": "Gaza", "type": "topic", "relevance": 0.85},
            {"text": "UN", "type": "organization", "relevance": 0.9},
            {"text": "Aid", "type": "topic"},
        ])
        self.assertEqual(db.clean_terms("not json"), [])
        self.assertEqual(db.clean_terms(None), [])

    def test_check_database_health_opens_one_connection_and_probes_limit_one(self):
        pulled_at = datetime(2026, 10, 3, 14, 0, tzinfo=timezone.utc)
        state = FakeDbState(
            rows=[_db_row("ev:1", "conflict", 80, pulled_at)],
            last_ingest_at=pulled_at,
        )
        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect) as connect:
            ping = db.check_database_health()

        self.assertEqual(ping.status, "ok")
        self.assertEqual(ping.last_ingest_at, "2026-10-03T14:00:00Z")
        connect.assert_called_once()
        self.assertTrue(state.connections[0].closed)

        sqls = [" ".join(sql.lower().split()) for sql, _ in state.executed]
        self.assertTrue(any("select 1" in s for s in sqls), sqls)
        self.assertTrue(any("raw.ingest_batch" in s and "max(pulled_at)" in s for s in sqls), sqls)
        mart_queries = [s for s in sqls if "mart.event" in s]
        self.assertTrue(mart_queries, "health check must verify mart.event readability")
        for mq in mart_queries:
            self.assertIn("limit 1", mq, "health check must NEVER read all mart.event rows")

    def test_check_database_health_error_on_mart_failure_and_dark_without_leaking_creds(self):
        state = FakeDbState(fail_mart_event=RuntimeError("relation mart.event does not exist"))
        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            result = db.check_database_health()
        self.assertEqual(result.status, "error")
        self.assertTrue(state.connections[0].closed)

        with patch.object(db, "database_configured", return_value=True), patch.object(
            db, "_connect", side_effect=RuntimeError("postgresql://user:private@host/db")
        ):
            dark = db.check_database_health()
        self.assertEqual(dark.status, "dark")
        self.assertNotIn("private", dark.detail or "")

        if hasattr(db, "ping_and_warmup"):
            with patch.object(db, "database_configured", return_value=True), patch.object(
                db, "_connect", side_effect=RuntimeError("postgresql://user:private@host/db")
            ):
                legacy = db.ping_and_warmup()
            self.assertEqual(legacy.status, "dark")
            self.assertNotIn("private", legacy.detail or "")

    def test_fetch_mart_events_page_filters_and_pages_in_sql_on_one_connection(self):
        base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        rows = [
            _db_row("ev:conflict-new", "conflict", 80, base + timedelta(hours=2)),
            _db_row("ev:protest-mid", "protest", 65, base + timedelta(hours=1)),
            _db_row("ev:conflict-low", "conflict", 20, base + timedelta(minutes=30)),
            _db_row("ev:news-top", "news", 90, base + timedelta(hours=3)),
            _db_row("ev:conflict-old", "conflict", 75, base - timedelta(hours=1)),
        ]
        state = FakeDbState(rows=rows, last_ingest_at=base + timedelta(hours=4))

        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect) as connect:
            page1, ping1 = db.fetch_mart_events_page(
                types=["conflict", "protest"],
                start=base,
                end=base + timedelta(hours=3),
                min_significance=50,
                limit=1,
            )

        self.assertEqual(ping1.status, "ok")
        self.assertIsNotNone(page1)
        connect.assert_called_once()
        self.assertTrue(state.connections[0].closed)
        self.assertEqual([e["id"] for e in page1.events], ["ev:conflict-new"])
        self.assertIsNotNone(page1.next_cursor)

        # Inspect the paged SQL query: CTE LIMIT before joining event_tag/details, SQL filters, no hazard_exposure.
        paged_calls = [(sql, params) for sql, params in state.executed if "with " in sql.lower() and "mart.event" in sql.lower()]
        self.assertTrue(paged_calls, f"Expected CTE WITH page query in {state.executed!r}")
        sql, _params = paged_calls[0]
        low = " ".join(sql.lower().split())
        self.assertNotIn("mart.hazard_exposure", low)
        self.assertNotIn("earthquake", db.LAYER_IDS)
        self.assertRegex(low, r"\bwith\s+\w+\s+as\s*\(")
        self.assertIn("limit", low)
        self.assertIn("category = any", low)
        self.assertIn("occurred_at >=", low)
        self.assertIn("occurred_at <", low)
        self.assertRegex(low, r"significance[^,\n]*>=")
        self.assertRegex(low, r"order by .*occurred_at\s+desc.*event_id\s+asc")
        if "mart.event_tag" in low:
            self.assertLess(
                low.find("limit"),
                low.find("mart.event_tag"),
                "LIMIT must page mart.event inside CTE before joining mart.event_tag",
            )

        # Page 2 using keyset cursor gets the remaining matching row and ends pagination.
        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            page2, ping2 = db.fetch_mart_events_page(
                types=["conflict", "protest"],
                start=base,
                end=base + timedelta(hours=3),
                min_significance=50,
                limit=1,
                cursor=page1.next_cursor,
            )
        self.assertEqual(ping2.status, "ok")
        self.assertEqual([e["id"] for e in page2.events], ["ev:protest-mid"])
        self.assertIsNone(page2.next_cursor)

    def test_fetch_mart_events_page_rejects_malformed_cursors(self):
        bad_cursors = [
            "not-valid-base64!!!",
            "x" * 513,
            base64.urlsafe_b64encode(b"not-json").decode(),
            base64.urlsafe_b64encode(b"{}").decode(),
            base64.urlsafe_b64encode(json.dumps({"v": 1, "fp": "x"}).encode()).decode(),
            base64.urlsafe_b64encode(json.dumps({"offset": -1, "fingerprint": "abc"}).encode()).decode(),
            base64.urlsafe_b64encode(json.dumps({"offset": True, "fingerprint": "abc"}).encode()).decode(),
            base64.urlsafe_b64encode(json.dumps({"occurredAt": "not-a-date", "id": "a"}).encode()).decode(),
        ]
        state = FakeDbState(rows=[])
        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            for bad in bad_cursors:
                with self.subTest(cursor=bad[:32]):
                    with self.assertRaises(ValueError):
                        db.fetch_mart_events_page(cursor=bad)

    def test_fetch_mart_events_page_handles_v1_snapshot_cursor_on_outage_and_recovery(self):
        v1_cursor = base64.urlsafe_b64encode(
            json.dumps({"offset": 1, "fingerprint": "abc"}).encode()
        ).decode()

        # 1) DB dark: returns (None, dark ping) instead of raising ValueError, without leaking credentials.
        with patch.object(db, "database_configured", return_value=True), patch.object(
            db, "_connect", side_effect=RuntimeError("postgresql://user:secret@host/db")
        ):
            page, ping = db.fetch_mart_events_page(limit=1, cursor=v1_cursor)
        self.assertIsNone(page)
        self.assertEqual(ping.status, "dark")
        self.assertNotIn("secret", ping.detail or "")

        # 2) DB recovered and healthy: raises CursorStaleError and clears cache.
        base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        state = FakeDbState(
            rows=[_db_row("ev:1", "conflict", 80, base + timedelta(hours=1))],
            last_ingest_at=base + timedelta(hours=2),
        )
        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            # Populate cache first so we can verify CursorStaleError clears it.
            warm, ping_warm = db.fetch_mart_events_page(limit=1)
            self.assertEqual(ping_warm.status, "ok")
            self.assertEqual([e["id"] for e in warm.events], ["ev:1"])

            # Mutate dataset underneath before sending the v1 snapshot cursor.
            state.rows.append(_db_row("ev:2", "conflict", 95, base + timedelta(hours=3)))
            state.last_ingest_at = base + timedelta(hours=4)

            with self.assertRaises(db.CursorStaleError):
                db.fetch_mart_events_page(limit=1, cursor=v1_cursor)

            # Restarting without a cursor reads fresh DB data because cache was cleared.
            restarted, ping_fresh = db.fetch_mart_events_page(limit=1)
            self.assertEqual(ping_fresh.status, "ok")
            self.assertEqual([e["id"] for e in restarted.events], ["ev:2"])

    def test_fetch_mart_events_page_continues_when_events_arrive_mid_load(self):
        base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        rows = [
            _db_row("ev:1", "conflict", 80, base + timedelta(hours=2)),
            _db_row("ev:2", "conflict", 70, base + timedelta(hours=1)),
        ]
        state = FakeDbState(rows=rows, last_ingest_at=base + timedelta(hours=3))

        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            page1, ping1 = db.fetch_mart_events_page(limit=1)
            self.assertEqual(ping1.status, "ok")
            self.assertIsNotNone(page1.next_cursor)

            # Mutate underlying dataset (new event + newer ingest timestamp).
            fresh_ts = base + timedelta(hours=5)
            state.rows.append(_db_row("ev:3", "conflict", 95, fresh_ts))
            state.last_ingest_at = fresh_ts

            page2, ping2 = db.fetch_mart_events_page(limit=1, cursor=page1.next_cursor)
            self.assertEqual(ping2.status, "ok")
            self.assertEqual([e["id"] for e in page1.events + page2.events], ["ev:1", "ev:2"])
            self.assertIsNone(page2.next_cursor)

            # Restarting without a cursor must return fresh data (a new fingerprint misses the cache).
            restarted, ping_fresh = db.fetch_mart_events_page(limit=1)
            self.assertEqual(ping_fresh.status, "ok")
            self.assertEqual([e["id"] for e in restarted.events], ["ev:3"])

    def test_fetch_mart_events_page_omits_malformed_rows_logs_stderr_and_refills_limit(self):
        base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        rows = [
            _db_row("ev:good-1", "conflict", 80, base + timedelta(hours=5), lat=38.0, lng=-122.0),
            _db_row("ev:bad-lat", "conflict", 75, base + timedelta(hours=4), lat=999.0, lng=-122.0),
            _db_row("ev:bad-lng", "conflict", 70, base + timedelta(hours=3), lat=37.0, lng=999.0),
            _db_row("ev:good-2", "conflict", 65, base + timedelta(hours=2), lat=36.0, lng=-122.0),
            _db_row("ev:good-3", "conflict", 60, base + timedelta(hours=1), lat=35.0, lng=-122.0),
        ]
        state = FakeDbState(rows=rows, last_ingest_at=base + timedelta(hours=6))

        def strict_validator(event: dict) -> bool:
            lat = event.get("lat")
            lng = event.get("lng")
            if not isinstance(lat, (int, float)) or isinstance(lat, bool) or not (-90 <= lat <= 90):
                return False
            if not isinstance(lng, (int, float)) or isinstance(lng, bool) or not (-180 <= lng <= 180):
                return False
            return True

        err_buf = io.StringIO()
        handler = logging.StreamHandler(err_buf)
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        try:
            with contextlib.redirect_stderr(err_buf), \
                    patch.object(db, "database_configured", return_value=True), \
                    patch.object(db, "_connect", side_effect=state.connect):
                page1, ping1 = db.fetch_mart_events_page(limit=2, validator=strict_validator)
                self.assertEqual(ping1.status, "ok")
                self.assertEqual([e["id"] for e in page1.events], ["ev:good-1", "ev:good-2"])
                self.assertIsNotNone(page1.next_cursor, "ev:good-3 remains for next page")

                page2, ping2 = db.fetch_mart_events_page(limit=2, cursor=page1.next_cursor, validator=strict_validator)
                self.assertEqual(ping2.status, "ok")
                self.assertEqual([e["id"] for e in page2.events], ["ev:good-3"])
                self.assertIsNone(page2.next_cursor)
        finally:
            root_logger.removeHandler(handler)

        self.assertTrue(err_buf.getvalue().strip(), "Malformed rows must be logged to stderr")

        # Even if 0 valid rows remain, return empty EventPage with status="ok".
        bad_only = FakeDbState(rows=[_db_row("ev:only-bad", "conflict", 80, base, lat=999.0)], last_ingest_at=base)
        if hasattr(db, "clear_cache"):
            db.clear_cache()
        with contextlib.redirect_stderr(io.StringIO()), \
                patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=bad_only.connect):
            empty_page, empty_ping = db.fetch_mart_events_page(limit=2, validator=strict_validator)
        self.assertEqual(empty_ping.status, "ok")
        self.assertIsNotNone(empty_page)
        self.assertEqual(empty_page.events, [])
        self.assertIsNone(empty_page.next_cursor)

    def test_fetch_mart_events_page_caches_and_clear_cache_resets(self):
        base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        state = FakeDbState(rows=[_db_row("ev:1", "conflict", 80, base)], last_ingest_at=base)

        def page_queries():
            return [sql for sql, _ in state.executed if "with " in sql.lower() and "mart.event" in sql.lower()]

        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            p1, _ = db.fetch_mart_events_page(limit=10)
            first_count = len(page_queries())
            self.assertEqual(first_count, 1)

            p2, _ = db.fetch_mart_events_page(limit=10)
            self.assertEqual(p2.events, p1.events)
            self.assertEqual(len(page_queries()), first_count, "unchanged dataset must serve from cache")

            db.clear_cache()
            p3, _ = db.fetch_mart_events_page(limit=10)
            self.assertEqual(p3.events, p1.events)
            self.assertEqual(len(page_queries()), first_count + 1, "clear_cache must force a fresh DB query")

    def test_fetch_mart_event_and_event_links_query_by_event_id(self):
        base = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
        rows = [
            _db_row("ev:a", "conflict", 80, base),
            _db_row("ev:b", "news", 50, base),
        ]
        link_rows = [
            ("link:1", "ev:a", "ev:b", "primary-story", Decimal("0.9"), "Detailed rationale", {"evidence": ["Match"]}, "gemini"),
            ("link:2", "ev:x", "ev:y", "related", Decimal("0.7"), "Other", [], "gemini"),
        ]
        state = FakeDbState(rows=rows, links=link_rows, last_ingest_at=base)

        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            event, ping = db.fetch_mart_event("ev:a")
            missing, ping_missing = db.fetch_mart_event("ev:missing")
            links, event_row, ping_links = db.fetch_event_links("ev:a")

        self.assertEqual(ping.status, "ok")
        self.assertIsNotNone(event)
        self.assertEqual(event["id"], "ev:a")
        self.assertEqual(ping_missing.status, "ok")
        self.assertIsNone(missing)
        self.assertEqual(ping_links.status, "ok")
        self.assertIsNotNone(event_row)
        self.assertEqual(event_row["id"], "ev:a")
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["id"], "link:1")
        self.assertEqual(links[0]["rationale"], "Detailed rationale")
        self.assertEqual(links[0]["citations"], {"evidence": ["Match"]})
        self.assertEqual(links[0]["model"], "gemini")
        self.assertEqual(links[0]["confidence"], 0.9)
        json.dumps(links)

        # Verify event lookup filtered by event_id in SQL (not full-table scan).
        event_sqls = [sql.lower() for sql, _ in state.executed if "mart.event" in sql.lower() and "mart.event_link" not in sql.lower()]
        self.assertTrue(all("event_id" in s and "where" in s for s in event_sqls), event_sqls)

    def test_fetch_mart_links_summary_joins_active_events_and_omits_heavy_columns(self):
        link_rows = [
            ("link:1", "ev:a", "ev:b", "related", Decimal("0.9"), "Heavy rationale", {"evidence": ["x"]}, "gemini"),
        ]
        state = FakeDbState(links=link_rows)
        with patch.object(db, "database_configured", return_value=True), \
                patch.object(db, "_connect", side_effect=state.connect):
            links, ping = db.fetch_mart_links_summary()

        self.assertEqual(ping.status, "ok")
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0], {
            "id": "link:1",
            "sourceId": "ev:a",
            "targetId": "ev:b",
            "relation": "related",
            "confidence": 0.9,
            "rationale": "",
            "citations": [],
            "model": "",
        })
        json.dumps(links)

        # Verify data SQL (excluding version-check count query) joins mart.event on both endpoints and omits heavy columns.
        link_sql_calls = [
            (sql, params)
            for sql, params in state.executed
            if "mart.event_link" in sql.lower() and "count(" not in sql.lower()
        ]
        self.assertTrue(link_sql_calls)
        sql, params = link_sql_calls[0]
        low = " ".join(sql.lower().split())
        self.assertNotIn("rationale", low)
        self.assertNotIn("citations", low)
        self.assertNotIn("model", low)
        self.assertGreaterEqual(
            len(re.findall(r"\bmart\.event\b(?!_)", low)),
            2,
            "must join mart.event on both source and target endpoints",
        )
        # Confirm active LAYER_IDS passed as filter parameter
        param_values = list(params.values()) if isinstance(params, dict) else list(params or ())
        self.assertTrue(
            any(isinstance(v, (list, tuple)) and set(v) == set(db.LAYER_IDS) for v in param_values),
            f"Expected LAYER_IDS in query params: {params!r}",
        )

        # Verify compact link satisfies packages/schema/link.schema.json required keys.
        schema = json.loads((REPO_ROOT / "packages/schema/link.schema.json").read_text())
        self.assertEqual(set(links[0].keys()), set(schema["required"]))

    def test_postgres_numeric_and_nested_attributes_are_json_serializable(self):
        row = {
            "id": "test",
            "source": "conflict_csv",
            "layer_id": "conflict",
            "title": "Test",
            "lng": Decimal("1.2"),
            "lat": Decimal("3.4"),
            "significance": Decimal("5"),
            "geo_precision": "point",
            "geo_source": "native",
            "occurred_at": datetime(2026, 10, 3, tzinfo=timezone.utc),
            "attributes": {"depth": Decimal("6.7")},
        }
        event = db._row_to_event(row)
        self.assertEqual(event["attributes"]["depth"], 6.7)
        json.dumps(event)

    def test_connection_requires_tls_and_bounded_queries(self):
        with patch.object(db, "database_url", return_value="postgresql://test.invalid/db"), patch("psycopg.connect") as connect:
            db._connect()
        self.assertEqual(connect.call_args.kwargs["sslmode"], "require")
        self.assertEqual(connect.call_args.kwargs["connect_timeout"], 5)
        # No startup options: Neon's pooled URLs reject them. The limit is set after connecting.
        self.assertNotIn("options", connect.call_args.kwargs)
        self.assertIsNone(connect.call_args.kwargs["prepare_threshold"])
        connect.return_value.execute.assert_called_once_with("SET statement_timeout = 10000")

    def test_connection_pins_an_ipv4_address_for_host_names(self):
        # Vercel functions have no outbound IPv6; Neon host names resolve to both families.
        url = "postgresql://user:pw@ep-x.us-east-2.aws.neon.tech/neondb?sslmode=require"
        ipv4 = [(2, 1, 6, "", ("3.21.0.10", 5432))]
        with patch.object(db, "database_url", return_value=url), patch("psycopg.connect") as connect, \
                patch("socket.getaddrinfo", return_value=ipv4) as lookup:
            db._connect()
        self.assertEqual(connect.call_args.kwargs["hostaddr"], "3.21.0.10")
        self.assertEqual(connect.call_args.args[0], url, "host stays in the URL for TLS and SNI")
        self.assertEqual(lookup.call_args.args[:3], ("ep-x.us-east-2.aws.neon.tech", 5432, 2))
        for unpinned in (
            "postgresql://u:p@10.0.0.5/db",
            "postgresql://u:p@h1,h2/db",
            "postgresql:///db?host=/tmp",
            "postgresql://u:p@h/db?hostaddr=1.2.3.4",
        ):
            self.assertEqual(db._ipv4_hostaddr(unpinned), {}, unpinned)
        with patch("socket.getaddrinfo", side_effect=OSError("no such host")):
            self.assertEqual(db._ipv4_hostaddr(url), {}, "lookup failures are left for libpq to report")


if __name__ == "__main__":
    unittest.main()
