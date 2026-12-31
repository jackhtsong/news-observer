"""API contract checks. No network, credentials, or repository cache writes."""

import contextlib
import inspect
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import db
import main
from db import DatabasePing

REPO_ROOT = Path(__file__).resolve().parents[3]


def _event(event_id: str, layer_id: str, significance: float, occurred_at: str, lat: float, lng: float) -> dict:
    """A minimal schema-valid Event, so tests do not depend on the bundled sample data."""
    return {
        "id": event_id,
        "source": "conflict_csv" if layer_id != "news" else "news",
        "sourceUrl": f"https://example.com/{event_id}",
        "imageUrl": None,
        "layerId": layer_id,
        "subtype": None,
        "title": f"Test {layer_id} event",
        "summary": None,
        "occurredAt": occurred_at,
        "updatedAt": occurred_at,
        "endedAt": None,
        "lng": lng,
        "lat": lat,
        "altM": None,
        "geoPrecision": "city",
        "geoSource": "native",
        "weight": None,
        "significance": significance,
        "countryIso3": None,
        "keywords": [],
        "entities": [],
        "rawRef": None,
        "tags": [],
        "attributes": {},
    }


def _make_page(events: list[dict], *, next_cursor: str | None = None, complete: bool = True, omitted: int = 0):
    params = inspect.signature(db.EventPage).parameters
    kwargs = {"events": events}
    if "next_cursor" in params:
        kwargs["next_cursor"] = next_cursor
    if "complete" in params:
        kwargs["complete"] = complete
    for key in ("omitted", "omitted_count", "omitted_rows", "skipped"):
        if key in params:
            kwargs[key] = omitted
            break
    return db.EventPage(**kwargs)


def _page_responder(rows: list[dict], ping: DatabasePing, *, next_cursor: str | None = None, complete: bool = True):
    """Simulate db.fetch_mart_events_page applying any validator passed by main."""
    def _fetch(**kwargs):
        validator = kwargs.get("validator")
        if validator is not None:
            usable = [row for row in rows if validator(row)]
            omitted = len(rows) - len(usable)
        else:
            usable, omitted = list(rows), 0
        return _make_page(usable, next_cursor=next_cursor, complete=complete, omitted=omitted), ping
    return _fetch


def _call_usable_rows(rows: list, kind: str) -> list:
    """Invoke main._usable_rows adapting to either validator-object or kind-name signatures."""
    sig = inspect.signature(main._usable_rows)
    param_names = list(sig.parameters)
    candidates = (
        ("EVENT_VALIDATOR", "_EVENT_VALIDATOR", "is_valid_event", "_is_valid_event", "validate_event", "_validate_event")
        if kind == "event"
        else ("LINK_VALIDATOR", "_LINK_VALIDATOR", "is_valid_link", "_is_valid_link", "validate_link", "_validate_link")
    )
    validator = next((getattr(main, name) for name in candidates if hasattr(main, name)), None)
    with contextlib.redirect_stderr(io.StringIO()):
        if len(param_names) >= 3 and validator is not None:
            result = main._usable_rows(rows, validator, kind)
        elif len(param_names) == 2 and validator is not None and param_names[1] not in ("kind", "label", "name"):
            result = main._usable_rows(rows, validator)
        elif len(param_names) == 2:
            result = main._usable_rows(rows, kind)
        else:
            result = main._usable_rows(rows, validator, kind)
    return result[0] if isinstance(result, tuple) else result


EVENTS = [
    _event("test:conflict", "conflict", 80, "2026-10-03T12:04:11Z", 38.2, -122.3),
    _event("test:protest", "protest", 55, "2026-10-03T11:40:00Z", 38.5, -122.4),
    _event("test:news", "news", 40, "2026-10-03T13:20:00Z", 38.3, -122.3),
]
LINKS = [{
    "id": "link:test:news:test:conflict",
    "sourceId": "test:news",
    "targetId": "test:conflict",
    "relation": "primary-story",
    "confidence": 0.74,
    "rationale": "The article reports the clash.",
    "citations": [],
    "model": "test",
}]
COMPACT_LINKS = [{
    "id": "link:test:news:test:conflict",
    "sourceId": "test:news",
    "targetId": "test:conflict",
    "relation": "primary-story",
    "confidence": 0.74,
    "rationale": "",
    "citations": [],
    "model": "",
}]


class ApiTests(unittest.TestCase):
    def setUp(self):
        if hasattr(main, "clear_cache"):
            main.clear_cache()
        if hasattr(db, "clear_cache"):
            db.clear_cache()
        self.addCleanup(lambda: main.clear_cache() if hasattr(main, "clear_cache") else None)
        self.addCleanup(lambda: db.clear_cache() if hasattr(db, "clear_cache") else None)

        self.events = json.loads(json.dumps(EVENTS))
        self.links = json.loads(json.dumps(LINKS))
        self.compact_links = json.loads(json.dumps(COMPACT_LINKS))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"DATABASE_URL": ""}))
        if hasattr(main, "_last_ingest_at"):
            self.enterContext(patch.object(main, "_last_ingest_at", None))
        for name, relative in {
            "SNAPSHOTS_DIR": "snapshots",
            "EVENTS_SNAPSHOT": "snapshots/events.json",
            "LINKS_SNAPSHOT": "snapshots/links.json",
            "SNAPSHOT_META": "snapshots/meta.json",
            "EVENTS_FIXTURE": "fixtures/events.json",
            "LINKS_FIXTURE": "fixtures/links.json",
        }.items():
            self.enterContext(patch.object(main, name, root / relative))
        main.EVENTS_FIXTURE.parent.mkdir()
        main.EVENTS_FIXTURE.write_text(json.dumps(self.events))
        main.LINKS_FIXTURE.write_text(json.dumps(self.links))
        self.client = self.enterContext(TestClient(main.app, raise_server_exceptions=False))

    def _patch_db(self, name: str, **kwargs):
        """Patch a db function on both db and main (if imported directly into main)."""
        stack = contextlib.ExitStack()
        mock_fn = stack.enter_context(patch.object(db, name, **kwargs))
        if hasattr(main, name):
            stack.enter_context(patch.object(main, name, new=mock_fn))
        return stack, mock_fn

    def test_fixture_contract_detail_and_links(self):
        response = self.client.get("/events")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["events"], self.events)
        self.assertEqual(set(body), {"generatedAt", "sourceStatus", "events", "nextCursor"})
        event_id = self.events[0]["id"]
        self.assertEqual(self.client.get(f"/events/{event_id}").json(), self.events[0])
        self.assertEqual(self.client.get(f"/events/{event_id}/links").json(), self.links)
        for path in ("/events/missing", "/events/missing/links"):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_filters_and_exclusive_end(self):
        response = self.client.get("/events", params={"types": "conflict,protest", "minSignificance": 60})
        self.assertEqual(response.json()["events"], [self.events[0]])
        timestamp = self.events[0]["occurredAt"]
        response = self.client.get("/events", params={"types": "conflict", "start": timestamp})
        self.assertEqual(response.json()["events"], [self.events[0]])
        response = self.client.get("/events", params={"types": "conflict", "end": timestamp})
        self.assertEqual(response.json()["events"], [])

    def test_invalid_queries_are_client_errors(self):
        for params in (
            {"start": "not-a-date"},
            {"start": "2026-10-03T12:00:00"},
            {"start": "2026-10-04T00:00:00Z", "end": "2026-10-03T00:00:00Z"},
            {"limit": 0},
            {"limit": 8001},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.client.get("/events", params=params).status_code, 422)

    def test_cors(self):
        response = self.client.options("/events", headers={
            "Origin": main.DEFAULT_VITE_ORIGIN,
            "Access-Control-Request-Method": "GET",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], main.DEFAULT_VITE_ORIGIN)

    def test_configured_database_ignores_the_fixture_query(self):
        live = [self.events[0]]
        healthy = DatabasePing("ok", None)
        p_ctx, _ = self._patch_db("fetch_mart_events_page", side_effect=_page_responder(live, healthy, complete=True))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), p_ctx:
            self.assertEqual(self.client.get("/events?fixture=1").json()["events"], live)

    def test_live_filter_and_small_limit_never_overwrite_existing_snapshot(self):
        healthy = DatabasePing("ok", "2026-10-03T14:00:00Z")
        dark = DatabasePing("dark", None, "simulated outage")

        # First, an unfiltered complete request populates the snapshot.
        full_ctx, _ = self._patch_db(
            "fetch_mart_events_page",
            side_effect=_page_responder(self.events, healthy, complete=True),
        )
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), full_ctx:
            self.assertEqual(self.client.get("/events").json()["events"], self.events)
            self.assertEqual(json.loads(main.EVENTS_SNAPSHOT.read_text()), self.events)

        # Next, a filtered/partial live request (complete=False) MUST NOT overwrite/truncate EVENTS_SNAPSHOT.
        partial_ctx, partial_mock = self._patch_db(
            "fetch_mart_events_page",
            side_effect=_page_responder([self.events[1]], healthy, complete=False),
        )
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), partial_ctx:
            response = self.client.get("/events?types=protest&limit=1")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["events"], [self.events[1]])
            self.assertEqual(partial_mock.call_args.kwargs["limit"], 1)
            self.assertEqual(list(partial_mock.call_args.kwargs["types"]), ["protest"])
            self.assertEqual(json.loads(main.EVENTS_SNAPSHOT.read_text()), self.events)

        # On DB outage, the full preserved snapshot is served.
        dark_ctx, _ = self._patch_db("fetch_mart_events_page", return_value=(None, dark))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), dark_ctx:
            response = self.client.get("/events")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["events"], self.events)
            self.assertEqual(response.json()["sourceStatus"]["database"], "dark")

    def test_configured_database_never_falls_back_to_samples(self):
        main.SNAPSHOTS_DIR.mkdir()
        dark = DatabasePing("dark", None, "simulated outage")
        for content in ("[", "[{}]", '["invalid event"]'):
            with self.subTest(content=content):
                main.EVENTS_SNAPSHOT.write_text(content)
                ev_ctx, _ = self._patch_db("fetch_mart_events_page", return_value=(None, dark))
                hp_ctx, _ = self._patch_db("check_database_health", return_value=dark)
                lk_ctx, _ = self._patch_db("fetch_mart_links_summary", return_value=(None, dark))
                with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx, hp_ctx, lk_ctx:
                    response = self.client.get("/events")
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json()["detail"]["failingSource"], "database")
                    self.assertEqual(self.client.get("/health").json()["dataSource"], "unavailable")
                    self.assertEqual(self.client.get("/links").status_code, 503)

    def test_unusable_live_rows_are_omitted_not_replaced_with_samples(self):
        healthy = DatabasePing("ok", None)
        ev_ctx, ev_mock = self._patch_db("fetch_mart_events_page", side_effect=_page_responder([{}], healthy, complete=True))
        hp_ctx, _ = self._patch_db("check_database_health", return_value=healthy)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx, hp_ctx:
            response = self.client.get("/events")
            health = self.client.get("/health").json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["events"], [])
        self.assertEqual(response.json()["sourceStatus"]["database"], "ok")
        self.assertEqual((health["ok"], health["dataSource"]), (True, "warehouse"))
        ev_mock.assert_called_once()  # /health must NOT call fetch_mart_events_page

    def test_health_fails_when_fixture_cache_is_unreadable(self):
        for content in ("[", "[{}]"):
            with self.subTest(content=content):
                main.EVENTS_FIXTURE.write_text(content)
                self.assertFalse(self.client.get("/health").json()["ok"])
                self.assertEqual(self.client.get("/events").status_code, 503)

    def test_outage_without_cache_names_database(self):
        main.EVENTS_FIXTURE.unlink()
        dark = DatabasePing("dark", None, "simulated outage")
        ev_ctx, _ = self._patch_db("fetch_mart_events_page", return_value=(None, dark))
        hp_ctx, _ = self._patch_db("check_database_health", return_value=dark)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx, hp_ctx:
            self.assertFalse(self.client.get("/health").json()["ok"])
            response = self.client.get("/events")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["detail"]["failingSource"], "database")

    def test_fixture_sources_are_not_reported_as_live(self):
        status = self.client.get("/events").json()["sourceStatus"]
        self.assertEqual(status, {"news": "fixture", "gdelt": "fixture", "database": "fixture"})

    def test_cursor_pages_all_results_and_rejects_changed_data(self):
        first = self.client.get("/events?limit=1").json()
        second = self.client.get("/events", params={"limit": 1, "cursor": first["nextCursor"]}).json()
        third = self.client.get("/events", params={"limit": 1, "cursor": second["nextCursor"]}).json()
        self.assertEqual(first["events"] + second["events"] + third["events"], self.events)
        self.assertIsNone(third["nextCursor"])
        main.EVENTS_FIXTURE.write_text(json.dumps(self.events[:1]))
        self.assertEqual(self.client.get("/events", params={"cursor": first["nextCursor"]}).status_code, 409)
        self.assertEqual(self.client.get("/events?cursor=invalid").status_code, 422)

    def test_db_cursor_errors_return_422_and_409_and_restart_succeeds(self):
        healthy = DatabasePing("ok", None)
        ev_ctx, _ = self._patch_db("fetch_mart_events_page", side_effect=ValueError("malformed cursor"))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx:
            self.assertEqual(self.client.get("/events?cursor=bad").status_code, 422)

        def stale_then_fresh(**kwargs):
            if kwargs.get("cursor") is not None:
                raise db.CursorStaleError("dataset changed")
            return _make_page(self.events, complete=True), healthy

        ev_ctx2, _ = self._patch_db("fetch_mart_events_page", side_effect=stale_then_fresh)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx2:
            stale_res = self.client.get("/events?cursor=stale-token")
            self.assertEqual(stale_res.status_code, 409)
            self.assertIn("Events changed; restart pagination without a cursor", str(stale_res.json().get("detail", "")))
            fresh_res = self.client.get("/events")
            self.assertEqual(fresh_res.status_code, 200)
            self.assertEqual(fresh_res.json()["events"], self.events)

    def test_multipage_snapshot_fallback_on_outage_and_409_on_db_recovery(self):
        from datetime import datetime, timezone
        from decimal import Decimal

        main.SNAPSHOTS_DIR.mkdir()
        main.EVENTS_SNAPSHOT.write_text(json.dumps(self.events))

        # Phase 1: DB outage — real db.fetch_mart_events_page hits failing db._connect and falls back to snapshot across all 3 pages.
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), patch.object(
            db, "_connect", side_effect=RuntimeError("simulated outage")
        ):
            p1 = self.client.get("/events", params={"limit": 1})
            self.assertEqual(p1.status_code, 200)
            b1 = p1.json()
            self.assertEqual(b1["events"], [self.events[0]])
            self.assertEqual(b1["sourceStatus"]["database"], "dark")
            self.assertIsNotNone(b1["nextCursor"])

            p2 = self.client.get("/events", params={"limit": 1, "cursor": b1["nextCursor"]})
            self.assertEqual(p2.status_code, 200)
            b2 = p2.json()
            self.assertEqual(b2["events"], [self.events[1]])
            self.assertIsNotNone(b2["nextCursor"])

            p3 = self.client.get("/events", params={"limit": 1, "cursor": b2["nextCursor"]})
            self.assertEqual(p3.status_code, 200)
            b3 = p3.json()
            self.assertEqual(b3["events"], [self.events[2]])
            self.assertIsNone(b3["nextCursor"])

        # Phase 2: DB recovers while client sends Page 1's v1 snapshot cursor -> 409 (not 422), then clean restart succeeds.
        class _Col(tuple):
            def __new__(cls, name: str):
                obj = super().__new__(cls, (name,))
                obj.name = name
                return obj

        live_ts = datetime(2026, 10, 3, 14, 0, tzinfo=timezone.utc)
        event_cols = (
            "id", "source", "source_url", "image_url", "layer_id", "subtype",
            "title", "summary", "occurred_at", "updated_at", "ended_at",
            "lng", "lat", "alt_m", "geo_precision", "geo_source", "weight",
            "significance", "country_iso3", "keywords", "entities", "raw_ref",
            "tags", "attributes",
        )
        live_row = (
            "live:recovered", "conflict_csv", "https://example.com/live", None, "conflict", None,
            "Recovered live event", None, live_ts, live_ts, None,
            Decimal("-122.3"), Decimal("38.2"), None, "city", "native", None,
            Decimal("80"), None, [], [], None, [], {},
        )

        class _HealthyCursor:
            def __init__(self):
                self.description = []
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, sql: str, _params=None):
                low = " ".join(sql.lower().split())
                if "raw.ingest_batch" in low or (("count(" in low or "max(" in low) and "with " not in low):
                    select_part = low.split(" from ", 1)[0]
                    ncols = select_part.count(",") + 1
                    self.description = [_Col(f"c{i}") for i in range(ncols)]
                    vals = [live_ts if ("pulled_at" in low or i > 0) else 1 for i in range(ncols)]
                    if "count(" in low:
                        vals[0] = 1
                    self._rows = [tuple(vals)]
                elif "mart.event" in low:
                    self.description = [_Col(c) for c in event_cols]
                    self._rows = [live_row]
                else:
                    self.description = [_Col("ok")]
                    self._rows = [(1,)]

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class _HealthyConn:
            def cursor(self, *_args, **_kwargs):
                return _HealthyCursor()

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), patch.object(
            db, "_connect", side_effect=_HealthyConn
        ):
            recovered_stale = self.client.get("/events", params={"limit": 1, "cursor": b1["nextCursor"]})
            self.assertEqual(recovered_stale.status_code, 409)
            self.assertIn(
                "Events changed; restart pagination without a cursor",
                str(recovered_stale.json().get("detail", "")),
            )
            restarted = self.client.get("/events", params={"limit": 1})
            self.assertEqual(restarted.status_code, 200)
            self.assertEqual([e["id"] for e in restarted.json()["events"]], ["live:recovered"])
            self.assertEqual(restarted.json()["sourceStatus"]["database"], "ok")

    def test_health_uses_lightweight_check_without_reading_all_events(self):
        # 1) DB unconfigured + check_database_health returns error -> fixture fallback
        unavailable = DatabasePing("error", None, "MART.EVENT missing")
        hp_ctx, hp_mock = self._patch_db("check_database_health", return_value=unavailable)
        ev_ctx, ev_mock = self._patch_db("fetch_mart_events_page", side_effect=AssertionError("must not read all events"))
        with hp_ctx, ev_ctx:
            body = self.client.get("/health").json()
        hp_mock.assert_called_once()
        ev_mock.assert_not_called()
        self.assertTrue(body["ok"])
        self.assertEqual(body["database"], "error")
        self.assertEqual(body["dataSource"], "fixture")
        self.assertIn("MART.EVENT", body["detail"])

        # 2) DB configured + check_database_health ok -> warehouse without calling fetch_mart_events_page
        healthy = DatabasePing("ok", "2026-10-03T14:00:00Z")
        hp_ctx2, _ = self._patch_db("check_database_health", return_value=healthy)
        ev_ctx2, ev_mock2 = self._patch_db("fetch_mart_events_page", side_effect=AssertionError("must not read all events"))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), hp_ctx2, ev_ctx2:
            body2 = self.client.get("/health").json()
        ev_mock2.assert_not_called()
        self.assertTrue(body2["ok"])
        self.assertEqual(body2["dataSource"], "warehouse")
        self.assertEqual(body2["lastIngestAt"], "2026-10-03T14:00:00Z")

        # 3) DB configured + check_database_health error + no snapshot -> unavailable (NEVER fixture!)
        hp_ctx3, _ = self._patch_db("check_database_health", return_value=unavailable)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), hp_ctx3:
            body3 = self.client.get("/health").json()
        self.assertFalse(body3["ok"])
        self.assertEqual(body3["dataSource"], "unavailable")

        # 4) DB configured + check_database_health error + valid snapshot -> snapshot fallback
        main.SNAPSHOTS_DIR.mkdir(exist_ok=True)
        main.EVENTS_SNAPSHOT.write_text(json.dumps(self.events))
        hp_ctx4, _ = self._patch_db("check_database_health", return_value=unavailable)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), hp_ctx4:
            body4 = self.client.get("/health").json()
        self.assertTrue(body4["ok"])
        self.assertNotEqual(body4["dataSource"], "fixture")
        self.assertEqual(body4["database"], "error")

    def test_one_bad_live_row_is_skipped_not_the_whole_warehouse(self):
        bad = {**self.events[0], "id": "test:bad", "keywords": ["not a term"]}
        healthy = DatabasePing("ok", None)
        ev_ctx, _ = self._patch_db(
            "fetch_mart_events_page",
            side_effect=_page_responder(self.events + [bad], healthy, complete=True),
        )
        hp_ctx, _ = self._patch_db("check_database_health", return_value=healthy)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx, hp_ctx:
            body = self.client.get("/events").json()
            health = self.client.get("/health").json()
        self.assertEqual([event["id"] for event in body["events"]], [event["id"] for event in self.events])
        self.assertEqual(body["sourceStatus"]["database"], "ok")
        self.assertEqual((health["database"], health["dataSource"]), ("ok", "warehouse"))

    def test_successful_empty_warehouse_remains_empty(self):
        main.SNAPSHOTS_DIR.mkdir()
        main.EVENTS_SNAPSHOT.write_text(json.dumps(self.events))
        healthy = DatabasePing("ok", None)
        ev_ctx, _ = self._patch_db("fetch_mart_events_page", side_effect=_page_responder([], healthy, complete=True))
        hp_ctx, _ = self._patch_db("check_database_health", return_value=healthy)
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx, hp_ctx:
            body = self.client.get("/events").json()
            health = self.client.get("/health").json()
        self.assertEqual(body["events"], [])
        self.assertEqual(body["sourceStatus"]["database"], "ok")
        self.assertEqual(json.loads(main.EVENTS_SNAPSHOT.read_text()), [])
        self.assertTrue(health["ok"])
        self.assertEqual(health["dataSource"], "warehouse")

    def test_event_detail_and_links_query_single_event_in_db_mode(self):
        healthy = DatabasePing("ok", None)
        dark = DatabasePing("dark", None, "simulated outage")
        full_link = {
            **self.links[0],
            "id": "link:live",
            "rationale": "Warehouse relation",
            "citations": {"evidence": ["Quote"]},
            "model": "gemini-2.5-flash",
        }
        event_id = self.events[0]["id"]
        ev_page_ctx, ev_page_mock = self._patch_db(
            "fetch_mart_events_page",
            side_effect=AssertionError("single-event routes must not scan all events"),
        )
        ev_one_ctx, ev_one_mock = self._patch_db(
            "fetch_mart_event",
            side_effect=lambda event_id, *_a, **_kw: (self.events[0] if event_id == self.events[0]["id"] else None, healthy),
        )
        ev_links_ctx, ev_links_mock = self._patch_db(
            "fetch_event_links",
            side_effect=lambda event_id, *_a, **_kw: (
                ([{}, full_link], self.events[0], healthy)
                if event_id == self.events[0]["id"]
                else ([], None, healthy)
            ),
        )
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_page_ctx, ev_one_ctx, ev_links_ctx:
            detail_res = self.client.get(f"/events/{event_id}")
            self.assertEqual(detail_res.status_code, 200)
            self.assertEqual(detail_res.json(), self.events[0])

            links_res = self.client.get(f"/events/{event_id}/links")
            self.assertEqual(links_res.status_code, 200)
            self.assertEqual(links_res.json(), [full_link])

            self.assertEqual(self.client.get("/events/missing").status_code, 404)
            self.assertEqual(self.client.get("/events/missing/links").status_code, 404)

        ev_page_mock.assert_not_called()
        self.assertGreaterEqual(ev_one_mock.call_count, 2)
        self.assertEqual(ev_links_mock.call_count, 2)
        first_call = ev_links_mock.call_args_list[0]
        passed_args = list(first_call.args) + list(first_call.kwargs.values())
        self.assertIn(event_id, passed_args)

        # Malformed event returned by fetch_mart_event / fetch_event_links -> 404 on both routes
        bad_event = {**self.events[0], "lat": 999}
        bad_one_ctx, _ = self._patch_db("fetch_mart_event", return_value=(bad_event, healthy))
        bad_links_ctx, _ = self._patch_db("fetch_event_links", return_value=([full_link], bad_event, healthy))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), bad_one_ctx, bad_links_ctx:
            self.assertEqual(self.client.get(f"/events/{event_id}").status_code, 404)
            self.assertEqual(self.client.get(f"/events/{event_id}/links").status_code, 404)

        # Outage fallback uses snapshots (never LINKS_FIXTURE while DB configured).
        main.SNAPSHOTS_DIR.mkdir(exist_ok=True)
        main.EVENTS_SNAPSHOT.write_text(json.dumps(self.events))
        main.LINKS_SNAPSHOT.write_text(json.dumps([full_link]))
        main.LINKS_FIXTURE.unlink()
        dark_one_ctx, _ = self._patch_db("fetch_mart_event", return_value=(None, dark))
        dark_links_ctx, _ = self._patch_db("fetch_event_links", return_value=(None, None, dark))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), dark_one_ctx, dark_links_ctx:
            self.assertEqual(self.client.get(f"/events/{event_id}/links").json(), [full_link])

    def test_all_links_endpoint_uses_summary_and_falls_back(self):
        self.assertEqual(self.client.get("/links").json(), self.compact_links)
        healthy = DatabasePing("ok", None)
        dark = DatabasePing("dark", None, "simulated outage")
        summary_link = {**self.compact_links[0], "id": "link:live"}

        sum_ctx, sum_mock = self._patch_db("fetch_mart_links_summary", return_value=([summary_link], healthy))
        ev_ctx, ev_mock = self._patch_db("fetch_mart_events_page")
        detail_lk_ctx, detail_lk_mock = self._patch_db("fetch_event_links")
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), sum_ctx, ev_ctx, detail_lk_ctx:
            body = self.client.get("/links").json()
            self.assertEqual(body, [summary_link])
            self.assertEqual((body[0]["rationale"], body[0]["citations"], body[0]["model"]), ("", [], ""))
            sum_mock.assert_called_once()
            ev_mock.assert_not_called()
            detail_lk_mock.assert_not_called()

        # On outage, serves cached LINKS_SNAPSHOT (not LINKS_FIXTURE).
        main.LINKS_FIXTURE.unlink()
        dark_ctx, _ = self._patch_db("fetch_mart_links_summary", return_value=(None, dark))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), dark_ctx:
            self.assertEqual(self.client.get("/links").json(), [summary_link])

    def test_invalid_live_links_are_omitted(self):
        healthy = DatabasePing("ok", None)
        path = f"/events/{self.events[0]['id']}/links"
        one_ctx, _ = self._patch_db("fetch_mart_event", return_value=(self.events[0], healthy))
        ev_lk_ctx, _ = self._patch_db("fetch_event_links", return_value=([{}, self.links[0]], self.events[0], healthy))
        sum_lk_ctx, _ = self._patch_db("fetch_mart_links_summary", return_value=([{}, self.compact_links[0]], healthy))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), one_ctx, ev_lk_ctx, sum_lk_ctx:
            self.assertEqual(self.client.get(path).json(), self.links)
            self.assertEqual(self.client.get("/links").json(), self.compact_links)

    def test_source_metadata_survives_snapshot_refresh(self):
        main.SNAPSHOTS_DIR.mkdir()
        main.SNAPSHOT_META.write_text(json.dumps({
            "lastIngestAt": "2026-10-03T14:00:00Z",
            "sourceStatus": {"news": "ok", "gdelt": "error"},
        }))
        healthy = DatabasePing("ok", None)
        ev_ctx, _ = self._patch_db("fetch_mart_events_page", side_effect=_page_responder(self.events, healthy, complete=True))
        with patch.dict(os.environ, {"DATABASE_URL": "configured"}), ev_ctx:
            status = self.client.get("/events").json()["sourceStatus"]
        self.assertEqual(status, {"news": "ok", "gdelt": "error", "database": "ok"})
        self.assertEqual(json.loads(main.SNAPSHOT_META.read_text())["sourceStatus"]["gdelt"], "error")

    def test_corrupt_metadata_does_not_break_health(self):
        main.SNAPSHOTS_DIR.mkdir()
        main.SNAPSHOT_META.write_bytes(b"\xff")
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_snapshot_write_failure_preserves_previous_file(self):
        main.SNAPSHOTS_DIR.mkdir()
        main.EVENTS_SNAPSHOT.write_text(json.dumps(self.events))
        with patch.object(Path, "replace", side_effect=OSError("simulated write failure")):
            main._write_snapshot([], last_ingest_at=None)
        self.assertEqual(json.loads(main.EVENTS_SNAPSHOT.read_text()), self.events)
        self.assertEqual(list(main.SNAPSHOTS_DIR.iterdir()), [main.EVENTS_SNAPSHOT])

    def test_snapshot_write_fails_fast_on_readonly_directory(self):
        main.SNAPSHOTS_DIR.mkdir()
        main.EVENTS_SNAPSHOT.write_text(json.dumps(self.events))
        if os.geteuid() == 0:
            self.skipTest("root bypasses POSIX directory read-only permissions")
        os.chmod(main.SNAPSHOTS_DIR, 0o555)
        try:
            main._write_snapshot([], last_ingest_at=None)
        finally:
            os.chmod(main.SNAPSHOTS_DIR, 0o755)
        self.assertEqual(json.loads(main.EVENTS_SNAPSHOT.read_text()), self.events)
        self.assertEqual(list(main.SNAPSHOTS_DIR.iterdir()), [main.EVENTS_SNAPSHOT])

    def test_outage_health_uses_snapshot_ingest_time(self):
        main.SNAPSHOTS_DIR.mkdir()
        main.SNAPSHOT_META.write_text('{"lastIngestAt":"2026-10-03T14:00:00Z"}')
        dark = DatabasePing("dark", None, "simulated outage")
        hp_ctx, _ = self._patch_db("check_database_health", return_value=dark)
        with hp_ctx:
            body = self.client.get("/health").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["lastIngestAt"], "2026-10-03T14:00:00Z")
        self.assertEqual(body["database"], "dark")

    def test_fast_validator_matches_json_schemas(self):
        base_event = self.events[0]
        base_link = self.links[0]

        valid_events = [
            base_event,
            {
                **base_event,
                "id": "test:bounds",
                "lat": -90,
                "lng": 180,
                "endedAt": "2026-10-03T15:00:00+02:00",
                "weight": 0,
                "altM": 12.5,
                "keywords": [{"text": "Vote", "type": "topic", "relevance": 0.5, "confidence": 1}],
                "entities": [{"text": "UN", "type": "org"}],
                "tags": ["breaking"],
                "attributes": {"nested": {"a": 1}},
            },
        ]

        invalid_events = [
            ("lat>90", {**base_event, "lat": 91}),
            ("lat<-90", {**base_event, "lat": -91}),
            ("lat=999", {**base_event, "lat": 999}),
            ("lng>180", {**base_event, "lng": 181}),
            ("lng<-180", {**base_event, "lng": -181}),
            ("naive occurredAt", {**base_event, "occurredAt": "2026-10-03T12:04:11"}),
            ("bad occurredAt", {**base_event, "occurredAt": "not-a-date"}),
            ("naive updatedAt", {**base_event, "updatedAt": "2026-10-03T12:04:11"}),
            ("naive endedAt", {**base_event, "endedAt": "2026-10-03T12:04:11"}),
            ("retired layerId", {**base_event, "layerId": "earthquake"}),
            ("unknown layerId", {**base_event, "layerId": "not_a_layer"}),
            ("extra key", {**base_event, "unexpectedField": 1}),
            ("missing title", {k: v for k, v in base_event.items() if k != "title"}),
            ("missing attributes", {k: v for k, v in base_event.items() if k != "attributes"}),
            ("bool lat", {**base_event, "lat": True}),
            ("bool lng", {**base_event, "lng": False}),
            ("bool significance", {**base_event, "significance": True}),
            ("bool weight", {**base_event, "weight": False}),
            ("bad keyword string", {**base_event, "keywords": ["not a term"]}),
            ("keyword missing type", {**base_event, "keywords": [{"text": "a"}]}),
            ("keyword relevance>1", {**base_event, "keywords": [{"text": "a", "type": "t", "relevance": 1.5}]}),
            ("keyword confidence<0", {**base_event, "keywords": [{"text": "a", "type": "t", "confidence": -0.1}]}),
            ("keyword bool relevance", {**base_event, "keywords": [{"text": "a", "type": "t", "relevance": True}]}),
            ("bad tags element", {**base_event, "tags": [123]}),
            ("non-dict attributes", {**base_event, "attributes": []}),
            ("non-dict row", "not-a-dict"),
        ]

        valid_links = [
            base_link,
            self.compact_links[0],
            {**base_link, "confidence": 0, "citations": {"plausibility": 0.8, "evidence": ["Quote"]}},
            {**base_link, "confidence": 1},
        ]

        invalid_links = [
            ("confidence>1", {**base_link, "confidence": 1.01}),
            ("confidence<0", {**base_link, "confidence": -0.01}),
            ("bool confidence", {**base_link, "confidence": True}),
            ("missing rationale", {k: v for k, v in base_link.items() if k != "rationale"}),
            ("missing model", {k: v for k, v in base_link.items() if k != "model"}),
            ("extra key", {**base_link, "extra": "nope"}),
            ("string citations", {**base_link, "citations": "not-list-or-object"}),
            ("int citations", {**base_link, "citations": 42}),
            ("null citations", {**base_link, "citations": None}),
            ("null rationale", {**base_link, "rationale": None}),
            ("non-dict row", []),
        ]

        # Optional cross-check against jsonschema if installed in the test environment.
        js_event_validator = js_link_validator = None
        try:
            from datetime import datetime
            from jsonschema import Draft202012Validator, FormatChecker

            fc = FormatChecker()
            if "date-time" not in fc.checkers:
                @fc.checks("date-time")
                def _check_rfc3339(value):
                    if not isinstance(value, str) or "T" not in value:
                        return False
                    try:
                        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    except ValueError:
                        return False
                    return parsed.tzinfo is not None

            event_schema = json.loads((REPO_ROOT / "packages/schema/event.schema.json").read_text())
            link_schema = json.loads((REPO_ROOT / "packages/schema/link.schema.json").read_text())
            js_event_validator = Draft202012Validator(event_schema, format_checker=fc)
            js_link_validator = Draft202012Validator(link_schema, format_checker=fc)
        except ImportError:
            pass

        for ev in valid_events:
            self.assertEqual(len(_call_usable_rows([ev], "event")), 1, f"valid event rejected: {ev['id']}")
            if js_event_validator is not None:
                self.assertTrue(js_event_validator.is_valid(ev))

        for label, bad in invalid_events:
            with self.subTest(event_case=label):
                self.assertEqual(_call_usable_rows([bad], "event"), [], f"invalid event accepted: {label}")
                if js_event_validator is not None:
                    self.assertFalse(js_event_validator.is_valid(bad), f"schema unexpectedly accepted {label}")

        for lk in valid_links:
            self.assertEqual(len(_call_usable_rows([lk], "link")), 1, f"valid link rejected: {lk}")
            if js_link_validator is not None:
                self.assertTrue(js_link_validator.is_valid(lk))

        for label, bad in invalid_links:
            with self.subTest(link_case=label):
                self.assertEqual(_call_usable_rows([bad], "link"), [], f"invalid link accepted: {label}")
                if js_link_validator is not None:
                    self.assertFalse(js_link_validator.is_valid(bad), f"schema unexpectedly accepted {label}")


if __name__ == "__main__":
    unittest.main()
