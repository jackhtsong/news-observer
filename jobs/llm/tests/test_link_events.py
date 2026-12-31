"""Linker candidate selection, model reply parsing, and Gemini/DB resilience."""

import contextlib
import inspect
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from jobs import retry  # noqa: E402
from jobs.llm import link_events as links  # noqa: E402

NOW = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)


def story(event_id, keywords, hours_ago=0, lat=0.0, lng=0.0, category="politics"):
    return {
        "id": event_id,
        "category": category,
        "occurred_at": NOW - timedelta(hours=hours_ago),
        "lat": lat,
        "lng": lng,
        "keywords": [{"text": word} for word in keywords],
    }


class FakeGeminiError(Exception):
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


class _FakeGeminiClient:
    def __init__(self, handler):
        self.call_count = 0
        self._handler = handler
        self.models = self

    def generate_content(self, *args, **kwargs):
        self.call_count += 1
        text = self._handler(self.call_count, args, kwargs)
        return type("Resp", (), {"text": text})()


def _smart_link_reply(contents: str) -> str:
    low = contents.lower()
    if "confidence_overall" in low or "explicit_evidence" in low or "reasoning_chain" in low:
        return json.dumps({
            "accept": True,
            "confidence_overall": 0.92,
            "confidence_plausibility": 0.85,
            "confidence_evidence": 0.9,
            "reasoning_chain": "Both stories report the same senate vote.",
            "explicit_evidence": ["Both mention the senate vote."],
            "world_knowledge": "",
        })
    hyp = [{
        "article_id": "b",
        "plausibility": 0.9,
        "type": "SAME_EVENT",
        "mechanism": "Both stories report the same senate vote.",
        "causal_chain": ["a", "b"],
    }]
    return json.dumps(hyp)


class _LinkDbTracker:
    """Fake short-lived DB connection tracker for link_news_to_news(None, connect_fn=...)."""

    def __init__(self, rows: list[tuple]):
        self.rows = list(rows)
        self.open_count = 0
        self.opened_conns: list[_TrackedLinkConn] = []
        self.executed: list[tuple[str, object]] = []
        self.commits = 0

    def connect(self) -> "_TrackedLinkConn":
        conn = _TrackedLinkConn(self)
        self.opened_conns.append(conn)
        self.open_count += 1
        return conn


class _TrackedLinkCursor:
    def __init__(self, tracker: _LinkDbTracker):
        self.tracker = tracker
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql: str, params=None):
        self.tracker.executed.append((sql, params))
        low = " ".join(sql.lower().split())
        if low.startswith("select") and "mart.event" in low:
            self._rows = list(self.tracker.rows)
        else:
            self._rows = []

    def executemany(self, sql: str, seq_of_params):
        for params in seq_of_params:
            self.execute(sql, params)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class _TrackedLinkConn:
    def __init__(self, tracker: _LinkDbTracker):
        self.tracker = tracker
        self.closed = False

    def cursor(self, *_args, **_kwargs):
        return _TrackedLinkCursor(self.tracker)

    def commit(self):
        self.tracker.commits += 1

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


class CandidateTests(unittest.TestCase):
    def test_only_pending_stories_are_analysed_and_pairs_are_not_repeated(self):
        events = [story("new1", ["vote", "senate"]), story("new2", ["vote", "senate"]), story("old", ["vote", "senate"])]
        found = links._find_news_news_candidates(events, {"new1", "new2"})
        self.assertEqual(sorted(found), ["new1", "new2"])
        self.assertEqual([e["id"] for e in found["new1"]], ["new2", "old"])
        self.assertEqual([e["id"] for e in found["new2"]], ["old"], "new1↔new2 is already covered from new1")

    def test_candidates_are_capped_and_ranked_by_overlap_then_recency(self):
        events = [story("new", ["a", "b", "c"], category="finance")]
        events += [story(f"far{i}", ["x"], hours_ago=i, lat=60, category="finance") for i in range(1, 9)]
        events.append(story("match", ["a", "b", "c"], hours_ago=50, lat=60, category="sports"))
        found = links._find_news_news_candidates(events, {"new"}, max_candidates=3)["new"]
        self.assertEqual([e["id"] for e in found], ["match", "far1", "far2"])

    def test_unrelated_stories_yield_no_candidates(self):
        events = [story("new", ["a"], category="sports"), story("other", ["z"], hours_ago=100, lat=50, category="health")]
        self.assertEqual(links._find_news_news_candidates(events, {"new"}), {})


class ModelReplyTests(unittest.TestCase):
    def test_scores_accept_the_shapes_gemini_sends(self):
        for value, expected in (
            (0.85, 0.85), ("0.85", 0.85), ("85%", 0.85), (85, 0.85), ("high", 0.8),
            (" Medium ", 0.6), (1, 1.0), (1.4, 1.0), (-0.2, 0.0), ("n/a", 0.0),
            (None, 0.0), (True, 0.0), (float("nan"), 0.0), ([0.9], 0.0),
        ):
            self.assertAlmostEqual(links._score(value), expected, msg=repr(value))

    def test_string_plausibility_no_longer_crashes_and_strings_are_read(self):
        news_a = story("a", ["x"])
        candidates = [story("b", ["x"]), story("c", ["x"])]
        hypotheses = [
            {"article_id": "b", "plausibility": "0.9", "type": "SAME_EVENT", "causal_chain": ["a", "b"]},
            {"article_id": "c", "plausibility": "low", "type": "SHARES_CONTEXT"},
            "not a dict",
        ]
        verification = {
            "accept": True,
            "confidence_overall": "95%",
            "confidence_plausibility": "high",
            "confidence_evidence": 0.9,
            "reasoning_chain": "Same vote.",
            "explicit_evidence": "Both name it.",
        }
        with patch.object(links, "_generate_hypotheses_batch", return_value=hypotheses), \
                patch.object(links, "_verify_hypothesis", return_value=verification) as verify, \
                patch.object(links.time, "sleep"):
            verified, calls = links._verify_news_news_batch(object(), news_a, candidates)
        self.assertEqual(calls, 1, "only the plausible hypothesis is verified")
        verify.assert_called_once()
        self.assertEqual(verified[0]["confidence"], 0.95)
        self.assertEqual(verified[0]["confidence_plausibility"], 0.8)
        self.assertEqual(verified[0]["evidence"], ["Both name it."])
        self.assertTrue(links._has_evidence(verified[0]), "article evidence alone is enough (no world knowledge)")
        self.assertFalse(links._has_evidence({"evidence": [], "world_knowledge": ""}))

    def test_one_failing_story_is_skipped_and_the_run_continues(self):
        conn = MagicMock()
        conn.closed = False
        cursor = conn.cursor.return_value
        now = NOW
        cursor.fetchall.return_value = [
            ("a", "politics", "A", None, now, 0.0, 0.0, [{"text": "vote"}, {"text": "senate"}], True),
            ("b", "politics", "B", None, now, 0.0, 0.0, [{"text": "vote"}, {"text": "senate"}], True),
            ("c", "politics", "C", None, now, 0.0, 0.0, [{"text": "vote"}, {"text": "senate"}], True),
        ]
        outcomes = iter([TypeError("'>=' not supported between instances of 'str' and 'float'"), (2, 1, 0)])

        def link_one(*_args, **_kwargs):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(links, "_link_one", side_effect=link_one):
            result = links.link_news_to_news(conn, client=object(), max_calls=50)
        self.assertEqual(result["links_created"], 1, "the second story still ran")
        conn.rollback.assert_called_once()
        marked = [call.args[1][0] for call in cursor.execute.call_args_list if "linked_at" in call.args[0]]
        self.assertIn(["a"], marked, "the failed story is marked so it is not retried every day")


class LinkResilienceTests(unittest.TestCase):
    def _sample_db_rows(self):
        return [
            ("a", "politics", "Senate passes bill", "Details A", NOW, 0.0, 0.0, [{"text": "vote"}, {"text": "senate"}], True),
            ("b", "politics", "Senate vote reaction", "Details B", NOW, 0.0, 0.0, [{"text": "vote"}, {"text": "senate"}], True),
            ("c", "politics", "Lawmakers debate vote", "Details C", NOW, 0.0, 0.0, [{"text": "vote"}, {"text": "senate"}], True),
        ]

    def test_hypothesis_and_verification_retry_on_503_with_backoff_and_jitter(self):
        news_a = {**story("a", ["vote", "senate"]), "title": "Senate passes bill", "summary": "A"}
        news_b = {**story("b", ["vote", "senate"]), "title": "Senate vote reaction", "summary": "B"}
        hyp = {
            "article_id": "b",
            "plausibility": 0.9,
            "type": "SAME_EVENT",
            "mechanism": "Both stories report the same senate vote.",
            "causal_chain": ["a", "b"],
        }

        def run_flaky_verify(rng_frac: float):
            sleeps = []

            def flaky(attempt, args, kwargs):
                if attempt <= 2:
                    raise _high_demand_503()
                contents = str(kwargs.get("contents") or (args[1] if len(args) > 1 else ""))
                return _smart_link_reply(contents or "verify confidence_overall")

            client = _FakeGeminiClient(flaky)
            patches = [
                patch.object(links.time, "sleep", side_effect=sleeps.append),
                patch("random.uniform", side_effect=lambda a, b: a + (b - a) * rng_frac),
                patch("random.random", return_value=rng_frac),
            ]
            if hasattr(retry, "time"):
                patches.append(patch.object(retry.time, "sleep", side_effect=sleeps.append))
            if hasattr(retry, "uniform"):
                patches.append(patch.object(retry, "uniform", side_effect=lambda a, b: a + (b - a) * rng_frac))
            if hasattr(retry, "random") and callable(retry.random):
                patches.append(patch.object(retry, "random", return_value=rng_frac))
            for p in patches:
                p.start()
            try:
                out = links._verify_hypothesis(client, hyp, news_a, news_b)
            finally:
                for p in reversed(patches):
                    p.stop()
            return out, client.call_count, sleeps

        out_mid, calls_mid, sleeps_mid = run_flaky_verify(0.5)
        self.assertEqual(calls_mid, 3)
        self.assertEqual(len(sleeps_mid), 2)
        self.assertTrue(0 < sleeps_mid[0] < sleeps_mid[1], f"expected exponential backoff growth: {sleeps_mid}")
        verdict = out_mid[0] if isinstance(out_mid, tuple) else out_mid
        self.assertTrue(verdict["accept"])

        _, _, sleeps_low = run_flaky_verify(0.1)
        _, _, sleeps_high = run_flaky_verify(0.9)
        self.assertNotEqual(sleeps_low, sleeps_high, "retry backoff must apply jitter")

        # Hypothesis generation also retries on 503 high demand and recovers.
        hyp_sleeps = []

        def flaky_hyp(attempt, args, kwargs):
            if attempt <= 2:
                raise _high_demand_503()
            contents = str(kwargs.get("contents") or (args[1] if len(args) > 1 else ""))
            return _smart_link_reply(contents)

        hyp_client = _FakeGeminiClient(flaky_hyp)
        with patch.object(links.time, "sleep", side_effect=hyp_sleeps.append), \
                patch.object(retry.time, "sleep", side_effect=hyp_sleeps.append):
            hyp_out = links._generate_hypotheses_batch(hyp_client, news_a, [news_b])
        self.assertEqual(hyp_client.call_count, 3)
        self.assertEqual(len(hyp_sleeps), 2)
        hyp_list = hyp_out[0] if isinstance(hyp_out, tuple) else hyp_out
        self.assertTrue(isinstance(hyp_list, list) and len(hyp_list) >= 1)

    def test_retry_attempts_are_counted_against_max_calls_budget(self):
        # Case 1: Persistent 503 cannot exceed max_calls=3 even with retries.
        tracker1 = _LinkDbTracker(self._sample_db_rows())
        conn = tracker1.connect()
        sleeps = []
        client_503 = _FakeGeminiClient(lambda *_a: (_ for _ in ()).throw(_high_demand_503()))
        with patch.object(links.time, "sleep", side_effect=sleeps.append), \
                patch.object(retry.time, "sleep", side_effect=sleeps.append):
            links.link_news_to_news(conn, client=client_503, max_calls=3)
        self.assertLessEqual(client_503.call_count, 3, "retries must count against max_calls budget")

        # Case 2: First call fails twice with 503 and succeeds on attempt 3, exhausting max_calls=3 -> no 4th call!
        tracker2 = _LinkDbTracker(self._sample_db_rows())
        conn2 = tracker2.connect()
        sleeps2 = []

        def recover_on_third(attempt, args, kwargs):
            if attempt <= 2:
                raise _high_demand_503()
            contents = str(kwargs.get("contents") or (args[1] if len(args) > 1 else ""))
            return _smart_link_reply(contents)

        client_exact = _FakeGeminiClient(recover_on_third)
        with patch.object(links.time, "sleep", side_effect=sleeps2.append), \
                patch.object(retry.time, "sleep", side_effect=sleeps2.append):
            links.link_news_to_news(conn2, client=client_exact, max_calls=3)
        self.assertEqual(client_exact.call_count, 3, "after 3 calls (including 2 retries), budget of 3 is exhausted")

    def test_persistent_503_leaves_story_unmarked_and_stops_loop_cleanly(self):
        # Subtest A: end-to-end with FakeGeminiClient always raising 503 high demand (generous budget max_calls=50).
        tracker = _LinkDbTracker(self._sample_db_rows())
        conn = tracker.connect()
        sleeps = []
        client = _FakeGeminiClient(lambda *_a: (_ for _ in ()).throw(_high_demand_503()))
        with patch.object(links.time, "sleep", side_effect=sleeps.append), \
                patch.object(retry.time, "sleep", side_effect=sleeps.append):
            result = links.link_news_to_news(conn, client=client, max_calls=50)

        self.assertEqual(result.get("links_created", 0), 0)
        marked_ids = [
            eid
            for sql, params in tracker.executed
            if "linked_at" in sql.lower() and "update" in sql.lower()
            for eid in (params[0] if params and isinstance(params[0], list) else [])
        ]
        self.assertNotIn("a", marked_ids, "story 'a' hitting persistent 503 must NOT be marked linked_at = now()")
        self.assertNotIn("b", marked_ids, "unanalyzed story 'b' after stopping must NOT be marked linked_at = now()")
        self.assertLess(
            client.call_count,
            10,
            "loop must stop cleanly after GeminiTransientError instead of hammering Gemini for every story",
        )

        # Subtest B: _link_one raises GeminiTransientError directly -> stops immediately without marking story.
        tracker2 = _LinkDbTracker(self._sample_db_rows())
        conn2 = tracker2.connect()
        attempted = []

        def raise_transient(*_args, **_kwargs):
            attempted.append(1)
            raise retry.GeminiTransientError("503 high demand")

        with patch.object(links, "_link_one", side_effect=raise_transient):
            links.link_news_to_news(conn2, client=object(), max_calls=50)

        self.assertEqual(len(attempted), 1, "must stop loop cleanly after first GeminiTransientError")
        marked_ids2 = [
            eid
            for sql, params in tracker2.executed
            if "linked_at" in sql.lower() and "update" in sql.lower()
            for eid in (params[0] if params and isinstance(params[0], list) else [])
        ]
        self.assertNotIn("a", marked_ids2, "story raising GeminiTransientError must stay pending (no linked_at update)")
        self.assertNotIn("b", marked_ids2, "subsequent pending stories must stay pending after stopping cleanly")

    def test_link_news_to_news_holds_no_db_connection_open_during_gemini_calls(self):
        tracker = _LinkDbTracker(self._sample_db_rows())
        open_during_gemini = []
        sleeps = []

        def tracked_gemini(_attempt, args, kwargs):
            open_during_gemini.append(tracker.open_count)
            contents = str(kwargs.get("contents") or (args[1] if len(args) > 1 else ""))
            return _smart_link_reply(contents)

        client = _FakeGeminiClient(tracked_gemini)
        sig = inspect.signature(links.link_news_to_news)
        kwargs = {"client": client, "max_calls": 20}
        if "connect_fn" in sig.parameters:
            kwargs["connect_fn"] = tracker.connect

        with patch.object(links.time, "sleep", side_effect=sleeps.append), \
                patch.object(retry.time, "sleep", side_effect=sleeps.append):
            result = links.link_news_to_news(None, **kwargs)

        self.assertGreaterEqual(len(open_during_gemini), 1, "Gemini must have been called")
        self.assertTrue(
            all(count == 0 for count in open_during_gemini),
            f"0 DB connections may be held open while Gemini calls execute, saw: {open_during_gemini}",
        )
        self.assertEqual(tracker.open_count, 0, "all DB connections must be closed after link_news_to_news")
        self.assertGreaterEqual(len(tracker.opened_conns), 2, "read connection + fresh write connection(s)")
        self.assertGreaterEqual(result.get("links_created", 0), 1)
        self.assertTrue(
            any("linked_at" in sql.lower() for sql, _ in tracker.executed),
            "successfully linked stories must be marked linked_at on a fresh DB connection",
        )


if __name__ == "__main__":
    unittest.main()
