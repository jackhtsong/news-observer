"""News enrichment: placement on the globe, prompt shape, geocode queries, outlet list, and Gemini/DB resilience."""

import contextlib
import inspect
import json
import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from jobs import retry  # noqa: E402
from jobs.news import enrich as e  # noqa: E402
from jobs.news import geocode, sources  # noqa: E402

ITEM = {"item_id": "abc", "publisher_name": "BBC News", "title": "Election called", "summary": "S"}
CENTROIDS = {"FRA": (46.0, 2.0)}


class FakeGeminiError(Exception):
    """Simulates google-genai APIError with status code and message."""

    def __init__(self, message: str, *, code: int):
        super().__init__(message)
        self.code = code
        self.status_code = code


def _high_demand_503() -> FakeGeminiError:
    return FakeGeminiError(
        "503 UNAVAILABLE. {'error': {'code': 503, 'message': 'The model is currently experiencing high demand. "
        "Please try again later.', 'status': 'UNAVAILABLE'}}",
        code=503,
    )


def _call_gemini_retry(fn, *, max_retries=3, budget_remaining=None, base_delay=1.0, sleep_fn=None):
    """Invoke jobs.retry.call_gemini_with_retry adapting to keyword names."""
    sig = inspect.signature(retry.call_gemini_with_retry)
    params = sig.parameters
    kwargs = {}
    for k in ("max_retries", "retries"):
        if k in params:
            kwargs[k] = max_retries
            break
    if budget_remaining is not None:
        for k in ("budget_remaining", "max_calls", "budget"):
            if k in params:
                kwargs[k] = budget_remaining
                break
    for k in ("base_delay", "initial_delay", "delay"):
        if k in params:
            kwargs[k] = base_delay
            break
    sleep_passed = False
    if sleep_fn is not None:
        for k in ("sleep_fn", "sleep"):
            if k in params:
                kwargs[k] = sleep_fn
                sleep_passed = True
                break
    if sleep_fn is not None and not sleep_passed:
        target = retry.time if hasattr(retry, "time") else None
        ctx = patch.object(target, "sleep", side_effect=sleep_fn) if target is not None else patch("time.sleep", side_effect=sleep_fn)
        with ctx:
            return retry.call_gemini_with_retry(fn, **kwargs)
    return retry.call_gemini_with_retry(fn, **kwargs)


class _Col(tuple):
    def __new__(cls, name: str):
        obj = super().__new__(cls, (name,))
        obj.name = name
        return obj


def _extract_select_cols(sql: str) -> list[str]:
    m = re.search(r"\bselect\b(.*?)\bfrom\b", sql, re.IGNORECASE | re.DOTALL)
    if not m:
        return []
    cols = []
    for part in m.group(1).split(","):
        part = part.strip()
        as_match = re.search(r"\bas\s+([a-zA-Z0-9_]+)\s*$", part, re.IGNORECASE)
        if as_match:
            cols.append(as_match.group(1).lower())
        else:
            cols.append(part.split(".")[-1].strip().lower())
    return cols


class _EnrichDbTracker:
    """Fake DB for enrich orchestration: serves pending items, tracks open connections and status updates."""

    def __init__(self, pending_items: list[dict]):
        self.pending_items = list(pending_items)
        self.open_count = 0
        self.opened_conns: list[_EnrichFakeConn] = []
        self.executed: list[tuple[str, object]] = []
        self._served_pending = False

    def connect(self) -> "_EnrichFakeConn":
        conn = _EnrichFakeConn(self)
        self.opened_conns.append(conn)
        self.open_count += 1
        return conn


class _EnrichFakeCursor:
    def __init__(self, tracker: _EnrichDbTracker, *, dict_rows: bool = False):
        self.tracker = tracker
        self.dict_rows = dict_rows
        self.description: list[_Col] = []
        self._rows: list = []
        self._idx = 0
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql: str, params=None):
        self.tracker.executed.append((sql, params))
        low = " ".join(sql.lower().split())
        self._idx = 0
        self._rows = []
        self.description = []

        if ("raw.feed_item" in low or "raw.news_item" in low) and not low.startswith(("update", "insert", "delete")):
            cols = _extract_select_cols(sql) or [
                "item_id", "publisher_id", "publisher_name", "canonical_url", "title", "summary", "published_at", "fetched_at", "image_url"
            ]
            self.description = [_Col(c) for c in cols]
            items = [] if self.tracker._served_pending else self.tracker.pending_items
            self.tracker._served_pending = True
            for it in items:
                default_dt = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
                row_map = {
                    "item_id": it["item_id"],
                    "id": it["item_id"],
                    "publisher_id": it.get("publisher_id", "pub:bbc.co.uk"),
                    "publisher_name": it.get("publisher_name", "BBC News"),
                    "name": it.get("publisher_name", "BBC News"),
                    "outlet": it.get("publisher_name", "BBC News"),
                    "canonical_url": it.get("canonical_url", f"https://www.bbc.co.uk/news/{it['item_id']}"),
                    "url": it.get("canonical_url", f"https://www.bbc.co.uk/news/{it['item_id']}"),
                    "title": it["title"],
                    "summary": it.get("summary", "S"),
                    "published_at": it.get("published_at", default_dt),
                    "fetched_at": it.get("fetched_at", default_dt),
                    "image_url": it.get("image_url"),
                    "status": "pending",
                }
                if self.dict_rows:
                    self._rows.append({c: row_map.get(c) for c in cols})
                else:
                    self._rows.append(tuple(row_map.get(c) for c in cols))
            return

        if "returning" in low:
            self.description = [_Col("id")]
            self._rows = [(1,)]
            self.rowcount = 1
            return

        self.rowcount = 1

    def executemany(self, sql: str, seq):
        for p in seq:
            self.execute(sql, p)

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


class _EnrichFakeConn:
    def __init__(self, tracker: _EnrichDbTracker):
        self.tracker = tracker
        self.closed = False

    def cursor(self, *args, **kwargs):
        dict_rows = bool(kwargs.get("row_factory"))
        return _EnrichFakeCursor(self.tracker, dict_rows=dict_rows)

    def execute(self, sql: str, params=None):
        cur = _EnrichFakeCursor(self.tracker)
        cur.execute(sql, params)
        return cur

    def commit(self):
        pass

    def rollback(self):
        pass

    @contextlib.contextmanager
    def transaction(self):
        try:
            yield self
        except BaseException:
            self.rollback()
            raise
        else:
            self.commit()

    def close(self):
        if not self.closed:
            self.closed = True
            self.tracker.open_count -= 1

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class _FakeGeminiClient:
    """Fake google-genai client recording call count and open DB connections."""

    def __init__(self, handler):
        self.call_count = 0
        self._handler = handler
        self.models = self

    def generate_content(self, *args, **kwargs):
        self.call_count += 1
        text = self._handler(self.call_count, args, kwargs)
        return type("Resp", (), {"text": text})()


def _find_enrich_runner():
    for name in ("enrich_pending", "run_enrich", "enrich_news", "enrich_items", "enrich_all", "run", "enrich"):
        fn = getattr(e, name, None)
        if callable(fn):
            return fn
    for name, fn in inspect.getmembers(e, inspect.isfunction):
        if fn.__module__ != e.__name__ or name.startswith("_") or name == "call_gemini":
            continue
        params = set(inspect.signature(fn).parameters)
        if params & {"connect_fn", "max_calls", "client", "conn"}:
            return fn
    return getattr(e, "main", None)


def _invoke_enrich_runner(runner, *, tracker: _EnrichDbTracker, client, max_calls: int, sleeps: list):
    sig = inspect.signature(runner)
    params = sig.parameters
    kwargs = {}
    if "conn" in params:
        kwargs["conn"] = None
    if "connect_fn" in params:
        kwargs["connect_fn"] = tracker.connect
    if "client" in params:
        kwargs["client"] = client
    if "max_calls" in params:
        kwargs["max_calls"] = max_calls
    if "batch_size" in params:
        kwargs["batch_size"] = 1
    if "centroids" in params:
        kwargs["centroids"] = CENTROIDS
    if "sleep_fn" in params:
        kwargs["sleep_fn"] = sleeps.append

    patches = []
    for attr in ("connect", "connect_db", "_connect", "get_connection"):
        if hasattr(e, attr):
            patches.append(patch.object(e, attr, side_effect=tracker.connect))
    for attr in ("load_centroids", "_load_centroids"):
        if hasattr(e, attr):
            patches.append(patch.object(e, attr, return_value=CENTROIDS))
    for attr in ("make_client", "_make_client", "gemini_client", "get_client"):
        if hasattr(e, attr):
            patches.append(patch.object(e, attr, return_value=client))
    if hasattr(e, "genai") and hasattr(e.genai, "Client"):
        patches.append(patch.object(e.genai, "Client", return_value=client))
    if hasattr(retry, "time"):
        patches.append(patch.object(retry.time, "sleep", side_effect=sleeps.append))
    if hasattr(e, "time"):
        patches.append(patch.object(e.time, "sleep", side_effect=sleeps.append))
    try:
        import psycopg as _pg
        patches.append(patch.object(_pg, "connect", side_effect=tracker.connect))
    except ImportError:
        pass

    with patch.dict("os.environ", {"DATABASE_URL": "postgresql://test.invalid/db", "GOOGLE_API_KEY": "test-only"}):
        for p in patches:
            p.start()
        try:
            return runner(**kwargs)
        finally:
            for p in reversed(patches):
                p.stop()


class EnrichTests(unittest.TestCase):
    def test_geocoded_places_win_then_the_country_centre(self):
        result = {"aboutCountryIso3": "fra", "locationSpecificity": "city"}
        placed = e.placement(result, {"lat": 48.85, "lng": 2.35}, CENTROIDS)
        self.assertEqual(
            (placed["lat"], placed["geo_precision"], placed["geo_source"], placed["country_iso3"]),
            (48.85, "city", "openstreetmap", "FRA"),
        )
        fallback = e.placement(result, None, CENTROIDS)
        self.assertEqual(
            (fallback["lat"], fallback["lng"], fallback["geo_precision"], fallback["geo_source"]),
            (46.0, 2.0, "country", "centroid"),
        )

    def test_stories_with_no_single_place_are_rejected(self):
        result = {"aboutCountryIso3": "", "locationSpecificity": "global"}
        self.assertIsNone(e.placement(result, None, CENTROIDS))
        self.assertIsNone(e.placement({"aboutCountryIso3": "ZZZ"}, None, CENTROIDS), "unknown country code")
        verdict = e.verdict_for(result, None)
        self.assertEqual((verdict["placed"], verdict["aboutCountryIso3"]), (False, None))
        self.assertEqual(verdict["reason"], "no single place to show on the globe")
        self.assertIsNone(e.verdict_for({"aboutCountryIso3": "FRA"}, {"lat": 0})["reason"])

    def test_prompt_carries_ids_outlet_and_only_current_layers(self):
        prompt = e.build_prompt([ITEM])
        items = json.loads(prompt.split("ITEMS:\n", 1)[1])
        self.assertEqual(items[0]["id"], "abc")
        self.assertEqual(items[0]["outlet"], "BBC News")
        self.assertIn("politics", prompt)
        self.assertNotIn("earthquake", prompt)

    def test_geocode_query_is_as_precise_as_the_specificity(self):
        place = {"country": "France", "region": "Île-de-France", "city": "Paris"}
        self.assertEqual(geocode.build_query(place, "city"), "Paris, France")
        self.assertEqual(geocode.build_query(place, "region"), "Île-de-France, France")
        self.assertEqual(geocode.build_query(place, "country"), "France")
        self.assertEqual(geocode.build_query({"country": "France"}, "city"), "France")
        self.assertEqual(geocode.build_query(place, "global"), "")

    def test_outlets_are_the_three_world_desks(self):
        self.assertEqual(sources.NEWS_SOURCES, ("bbc", "guardian", "aljazeera"))
        self.assertEqual(sources.SOURCE_BY_PUBLISHER["pub:theguardian.com"], "guardian")
        self.assertTrue(all(outlet["feed_url"].startswith("https://") for outlet in sources.OUTLETS))


class GeminiRetryTests(unittest.TestCase):
    def test_503_high_demand_retries_with_exponential_backoff_and_jitter(self):
        # Deterministic midpoint RNG verifies strict exponential growth across retries.
        calls = {"n": 0}
        sleeps_mid = []

        def flaky():
            calls["n"] += 1
            if calls["n"] < 4:
                raise _high_demand_503()
            return {"ok": True}

        def _rng_patches(frac: float):
            ps = [
                patch("random.uniform", side_effect=lambda a, b: a + (b - a) * frac),
                patch("random.random", return_value=frac),
            ]
            if hasattr(retry, "uniform"):
                ps.append(patch.object(retry, "uniform", side_effect=lambda a, b: a + (b - a) * frac))
            if hasattr(retry, "random") and callable(retry.random):
                ps.append(patch.object(retry, "random", return_value=frac))
            return ps

        ps_mid = _rng_patches(0.5)
        for p in ps_mid:
            p.start()
        try:
            out = _call_gemini_retry(flaky, max_retries=4, budget_remaining=10, base_delay=1.0, sleep_fn=sleeps_mid.append)
        finally:
            for p in reversed(ps_mid):
                p.stop()

        if isinstance(out, tuple) and len(out) == 2 and isinstance(out[1], int):
            result, attempts = out
            self.assertEqual(attempts, 4)
        else:
            result = out
        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls["n"], 4)
        self.assertEqual(len(sleeps_mid), 3)
        self.assertTrue(0 < sleeps_mid[0] < sleeps_mid[1] < sleeps_mid[2], f"expected exponential growth: {sleeps_mid}")

        # Varying RNG confirms jitter actually modulates sleep values within positive bounded ranges.
        def run_with_rng(frac: float) -> list[float]:
            state = {"n": 0}
            delays = []

            def two_503s():
                state["n"] += 1
                if state["n"] <= 2:
                    raise _high_demand_503()
                return "recovered"

            ps = _rng_patches(frac)
            for p in ps:
                p.start()
            try:
                res = _call_gemini_retry(two_503s, max_retries=3, budget_remaining=10, base_delay=1.0, sleep_fn=delays.append)
            finally:
                for p in reversed(ps):
                    p.stop()
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], int):
                self.assertEqual(res, ("recovered", 3))
            else:
                self.assertEqual(res, "recovered")
            return delays

        low_delays = run_with_rng(0.1)
        high_delays = run_with_rng(0.9)
        self.assertEqual(len(low_delays), 2)
        self.assertEqual(len(high_delays), 2)
        self.assertNotEqual(low_delays, high_delays, "backoff delays must include jitter")
        self.assertTrue(all(0 < d <= 60 for d in low_delays + high_delays))

    def test_persistent_503_stops_at_max_retries_and_raises_transient_error(self):
        attempts = 0
        sleeps = []

        def always_503():
            nonlocal attempts
            attempts += 1
            raise _high_demand_503()

        with self.assertRaises(retry.GeminiTransientError) as ctx:
            _call_gemini_retry(always_503, max_retries=2, budget_remaining=10, base_delay=1.0, sleep_fn=sleeps.append)

        self.assertEqual(attempts, 3, "must make exactly 1 + max_retries attempts")
        self.assertEqual(len(sleeps), 2)
        for attr in ("attempts", "calls", "calls_made"):
            if hasattr(ctx.exception, attr):
                self.assertEqual(getattr(ctx.exception, attr), 3)

    def test_budget_remaining_strictly_caps_total_attempts_including_retries(self):
        for budget, expected_attempts in ((2, 2), (1, 1)):
            with self.subTest(budget=budget):
                attempts = 0
                sleeps = []

                def always_503():
                    nonlocal attempts
                    attempts += 1
                    raise _high_demand_503()

                with self.assertRaises(retry.GeminiTransientError):
                    _call_gemini_retry(
                        always_503,
                        max_retries=5,
                        budget_remaining=budget,
                        base_delay=1.0,
                        sleep_fn=sleeps.append,
                    )
                self.assertEqual(attempts, expected_attempts)
                self.assertEqual(len(sleeps), expected_attempts - 1)

    def test_non_retryable_errors_do_not_waste_retries(self):
        non_retryable = [
            ("400 bad request", FakeGeminiError("400 INVALID_ARGUMENT: Invalid prompt", code=400)),
            ("401 unauthorized", FakeGeminiError("401 UNAUTHENTICATED: API key invalid", code=401)),
            (
                "daily quota exhaustion",
                FakeGeminiError(
                    "429 RESOURCE_EXHAUSTED: You exceeded your current quota "
                    "(GenerateRequestsPerDayPerProjectPerModel-FreeTier)",
                    code=429,
                ),
            ),
        ]
        for label, err in non_retryable:
            with self.subTest(case=label):
                attempts = 0
                sleeps = []

                def fail_once():
                    nonlocal attempts
                    attempts += 1
                    raise err

                with self.assertRaises((FakeGeminiError, retry.GeminiQuotaError)):
                    _call_gemini_retry(fail_once, max_retries=3, budget_remaining=10, base_delay=1.0, sleep_fn=sleeps.append)

                self.assertEqual(attempts, 1, f"{label} must not be retried")
                self.assertEqual(sleeps, [])


class EnrichResilienceTests(unittest.TestCase):
    def test_enrich_leaves_items_pending_on_persistent_503_and_respects_max_calls_budget(self):
        runner = _find_enrich_runner()
        self.assertIsNotNone(runner, "jobs.news.enrich must expose an enrichment runner function")

        items = [
            {**ITEM, "item_id": "item-1", "title": "Election called in Paris"},
            {**ITEM, "item_id": "item-2", "title": "Summit opens in Lyon"},
            {**ITEM, "item_id": "item-3", "title": "Rail strike begins in Marseille"},
        ]
        tracker = _EnrichDbTracker(items)
        sleeps = []

        def always_503(_attempt, _args, _kwargs):
            raise _high_demand_503()

        client = _FakeGeminiClient(always_503)
        try:
            _invoke_enrich_runner(runner, tracker=tracker, client=client, max_calls=2, sleeps=sleeps)
        except retry.GeminiTransientError:
            pass

        self.assertGreaterEqual(client.call_count, 1)
        self.assertLessEqual(client.call_count, 2, "max_calls must strictly cap total Gemini attempts including retries")
        self.assertEqual(tracker.open_count, 0)

        # Verify no pending item was marked rejected or ingested/enriched/done.
        for sql, params in tracker.executed:
            low = " ".join(sql.lower().split())
            if "update raw.feed_item" in low or "update raw.news_item" in low:
                combined = f"{low} {params!r}".lower()
                self.assertNotIn("rejected", combined, "transient 503 must leave items pending, not rejected")
                self.assertNotIn("ingested", combined, "transient 503 must leave items pending, not ingested")
                self.assertNotIn("enriched", combined, "transient 503 must leave items pending")

    def test_enrich_holds_no_db_connection_open_during_gemini_or_geocode_and_recovers_from_503(self):
        runner = _find_enrich_runner()
        self.assertIsNotNone(runner, "jobs.news.enrich must expose an enrichment runner function")

        tracker = _EnrichDbTracker([ITEM])
        sleeps = []
        open_during_gemini = []
        open_during_geocode = []

        verdict = {
            "id": ITEM["item_id"],
            "item_id": ITEM["item_id"],
            "category": "politics",
            "layerId": "politics",
            "significance": 72,
            "aboutCountryIso3": "FRA",
            "locationSpecificity": "city",
            "location": {"country": "France", "region": "Île-de-France", "city": "Paris"},
            "place": {"country": "France", "region": "Île-de-France", "city": "Paris"},
            "country": "France",
            "region": "Île-de-France",
            "city": "Paris",
            "locationName": "Paris, France",
            "summary": "Election called in Paris.",
            "keywords": [{"text": "election", "type": "topic", "relevance": 0.9}],
            "entities": [],
        }

        def flaky_gemini(attempt, args, kwargs):
            open_during_gemini.append(tracker.open_count)
            if attempt <= 2:
                raise _high_demand_503()
            contents = kwargs.get("contents") or (args[1] if len(args) > 1 else "")
            schema_part = str(contents).split("ITEMS:\n", 1)[0]
            if '"results"' in schema_part:
                return json.dumps({"results": [verdict]})
            if '"items"' in schema_part:
                return json.dumps({"items": [verdict]})
            return json.dumps([verdict])

        def fake_geocode(*_args, **_kwargs):
            open_during_geocode.append(tracker.open_count)
            return {"lat": 48.85, "lng": 2.35}

        client = _FakeGeminiClient(flaky_gemini)
        geo_patches = [patch.object(geocode, "geocode", side_effect=fake_geocode)]
        if callable(getattr(e, "geocode", None)):
            geo_patches.append(patch.object(e, "geocode", side_effect=fake_geocode))
        for p in geo_patches:
            p.start()
        try:
            _invoke_enrich_runner(runner, tracker=tracker, client=client, max_calls=10, sleeps=sleeps)
        finally:
            for p in reversed(geo_patches):
                p.stop()

        self.assertEqual(client.call_count, 3, "must recover on 3rd attempt after two 503 high-demand errors")
        self.assertEqual(open_during_gemini, [0, 0, 0], "0 DB connections may be open during call_gemini")
        self.assertTrue(open_during_geocode, "geocode.geocode should run for city-level placement")
        self.assertTrue(
            all(c == 0 for c in open_during_geocode),
            f"0 DB connections may be open during geocode.geocode, saw: {open_during_geocode}",
        )
        self.assertEqual(tracker.open_count, 0, "all DB connections must be closed after enrichment")


if __name__ == "__main__":
    unittest.main()
