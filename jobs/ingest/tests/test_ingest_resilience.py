"""Ingest DB resilience, connection-lifecycle isolation, and workflow contract checks. No network."""

import contextlib
import inspect
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from jobs import retry  # noqa: E402
from jobs.ingest import gdelt, images, run as ingest_run  # noqa: E402

try:
    import psycopg
    OperationalError = psycopg.OperationalError
except ImportError:
    class OperationalError(Exception):
        """Fallback OperationalError when psycopg is not installed in the test interpreter."""


class _Col(tuple):
    def __new__(cls, name: str):
        obj = super().__new__(cls, (name,))
        obj.name = name
        return obj


def _sample_gdelt_rows(count: int = 4) -> list[dict]:
    """Generate schema-valid GDELT row dicts using gdelt.daily_rows with zero network."""
    raw_rows = []
    texts = {}
    for i in range(1, count + 1):
        cells = [""] * gdelt.COLUMN_COUNT
        url = f"https://news.example/{i}"
        cells[gdelt.SQLDATE] = "20261005"
        cells[gdelt.IS_ROOT] = "1"
        cells[gdelt.EVENT_CODE] = "190"
        cells[gdelt.ROOT_CODE] = "19"
        cells[gdelt.NUM_ARTICLES] = str(90 - i * 5)
        cells[gdelt.GEO_TYPE] = "4"
        cells[gdelt.GEO_COUNTRY] = "IS" if i <= 2 else "US"
        cells[gdelt.GEO_LAT] = str(31.5 + i * 0.1)
        cells[gdelt.GEO_LNG] = str(34.4 + i * 0.1)
        cells[gdelt.SOURCE_URL] = url
        cells[gdelt.GEO_NAME] = f"City {i}"
        cells[gdelt.GOLDSTEIN] = "-8"
        cells[gdelt.ACTOR1_NAME] = "MILITANT"
        raw_rows.append(cells)
        texts[url] = {"title": f"Clashes reported in City {i}", "description": f"Summary {i}."}

    with patch.object(gdelt, "fetch_day", return_value=raw_rows):
        _day, rows = gdelt.daily_rows("20261005", fetch_text=texts.get)
    return rows


def _call_run_db_with_retry(connect_fn, fn, *, max_retries: int = 3, sleep_fn=None):
    """Call jobs.retry.run_db_with_retry adapting to parameter order/names in the contract."""
    sig = inspect.signature(retry.run_db_with_retry)
    params = list(sig.parameters.values())
    names = [p.name for p in params]
    kwargs = {}

    for key in ("max_retries", "retries", "max_attempts"):
        if key in names:
            kwargs[key] = max_retries if key != "max_attempts" else max_retries + 1
            break

    sleep_param = None
    if sleep_fn is not None:
        for key in ("sleep_fn", "sleep"):
            if key in names:
                kwargs[key] = sleep_fn
                sleep_param = key
                break

    connect_names = {"connect_fn", "connect", "connector", "get_conn", "open_conn", "conn_factory"}
    fn_names = {"fn", "op", "operation", "work", "work_fn", "callback", "func", "action"}
    p0 = names[0] if len(names) > 0 else ""
    p1 = names[1] if len(names) > 1 else ""
    if p0 in connect_names or p1 in fn_names:
        ordered = (connect_fn, fn)
    elif p0 in fn_names or p1 in connect_names:
        ordered = (fn, connect_fn)
    else:
        ordered = (connect_fn, fn)

    pos_args = []
    for i, val in enumerate(ordered):
        p = params[i]
        if p.kind == inspect.Parameter.KEYWORD_ONLY:
            kwargs[p.name] = val
        else:
            pos_args.append(val)

    if sleep_fn is not None and sleep_param is None:
        target = retry.time if hasattr(retry, "time") else None
        ctx = patch.object(target, "sleep", side_effect=sleep_fn) if target is not None else patch("time.sleep", side_effect=sleep_fn)
        with ctx:
            return retry.run_db_with_retry(*pos_args, **kwargs)
    return retry.run_db_with_retry(*pos_args, **kwargs)


class ConnectionTracker:
    """Tracks live DB connections, SQL statements, commits, rollbacks, and injected drops."""

    def __init__(
        self,
        *,
        missing_image_rows: list[tuple[str, str]] | None = None,
        fail_first_event_insert: int = 0,
        fail_first_image_update: int = 0,
        forbid_rollback_on_closed: bool = False,
    ):
        self.missing_image_rows = list(missing_image_rows or [])
        self.fail_first_event_insert = fail_first_event_insert
        self.fail_first_image_update = fail_first_image_update
        self.forbid_rollback_on_closed = forbid_rollback_on_closed
        self.open_count = 0
        self.opened_conns: list[TrackedConn] = []
        self.executed: list[tuple[int, str, object]] = []
        self.event_inserts: list[tuple[int, object]] = []
        self.image_updates: list[tuple[int, object]] = []
        self.rollback_on_closed_calls = 0
        self._event_insert_failures = 0
        self._image_update_failures = 0

    def connect(self, *_args, **_kwargs) -> "TrackedConn":
        conn = TrackedConn(self, len(self.opened_conns) + 1)
        self.opened_conns.append(conn)
        self.open_count += 1
        return conn


class TrackedCursor:
    def __init__(self, conn: "TrackedConn"):
        self.conn = conn
        self.tracker = conn.tracker
        self.description: list[_Col] = []
        self._rows: list[tuple] = []
        self._idx = 0
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql: str, params=None):
        self.tracker.executed.append((self.conn.idx, sql, params))
        low = " ".join(sql.lower().split())
        self._idx = 0
        self._rows = []
        self.description = []

        if re.search(r"\binsert\s+into\s+mart\.event\b(?!_)", low):
            if self.tracker._event_insert_failures < self.tracker.fail_first_event_insert:
                self.tracker._event_insert_failures += 1
                self.conn.dead = True
                raise OperationalError("consuming input failed: SSL connection has been closed unexpectedly")
            self.tracker.event_inserts.append((self.conn.idx, params))
            self.rowcount = 1
            return

        if re.search(r"\bupdate\s+mart\.event\b(?!_)", low) and "image_url" in low:
            if self.tracker._image_update_failures < self.tracker.fail_first_image_update:
                self.tracker._image_update_failures += 1
                self.conn.dead = True
                raise OperationalError("consuming input failed: SSL connection has been closed unexpectedly")
            self.tracker.image_updates.append((self.conn.idx, params))
            self.rowcount = 1
            return

        if "insert into raw.ingest_batch" in low or "returning" in low:
            self.description = [_Col("batch_id")]
            self._rows = [(1,)]
            self.rowcount = 1
            return

        if "select" in low and "mart.event" in low and "image_url" in low:
            self.description = [_Col("event_id"), _Col("source"), _Col("source_event_id"), _Col("info_url")]
            self._rows = list(self.tracker.missing_image_rows)
            return

        self.rowcount = 1

    def executemany(self, sql: str, seq_of_params):
        for params in seq_of_params:
            self.execute(sql, params)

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


class TrackedConn:
    def __init__(self, tracker: ConnectionTracker, idx: int):
        self.tracker = tracker
        self.idx = idx
        self.closed = False
        self.dead = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self, *_args, **_kwargs):
        return TrackedCursor(self)

    def execute(self, sql: str, params=None):
        cur = TrackedCursor(self)
        cur.execute(sql, params)
        return cur

    def commit(self):
        if self.dead or self.closed:
            raise OperationalError("cannot commit on closed/dead connection")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
        if self.closed or self.dead:
            self.tracker.rollback_on_closed_calls += 1
            if self.tracker.forbid_rollback_on_closed:
                raise AssertionError("rollback() must not be called on a closed or dead connection")
            raise OperationalError("connection already closed")

    @contextlib.contextmanager
    def transaction(self):
        try:
            yield self
        except BaseException:
            if not self.dead and not self.closed:
                self.rollback()
            raise
        else:
            self.commit()

    def close(self):
        was_closed = self.closed
        self.closed = True
        if not was_closed:
            self.tracker.open_count -= 1
        if self.dead:
            raise OperationalError("close failed on dead socket")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_args):
        if exc_type is not None and not self.dead and not self.closed:
            self.rollback()
        try:
            self.close()
        except OperationalError:
            pass
        return False


def _parse_workflow_steps(path: Path) -> list[dict]:
    """Parse GitHub Actions steps using yaml.safe_load (with stdlib fallback if PyYAML is absent)."""
    text = path.read_text(encoding="utf-8")
    try:
        import yaml
        doc = yaml.safe_load(text)
        steps: list[dict] = []
        for job in (doc.get("jobs") or {}).values():
            steps.extend(job.get("steps") or [])
        return steps
    except ImportError:
        pass

    # Minimal stdlib YAML parser for GitHub Actions `steps:` list items.
    lines = text.splitlines()
    steps = []
    in_steps = False
    steps_indent = -1
    current: dict | None = None
    i = 0

    def _strip_quotes(val: str) -> str:
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            return val[1:-1]
        return val

    def _coerce(val: str):
        val = val.strip()
        if val.lower() == "true":
            return True
        if val.lower() == "false":
            return False
        return _strip_quotes(val)

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if stripped == "steps:":
            in_steps = True
            steps_indent = indent
            i += 1
            continue
        if in_steps and indent <= steps_indent and not stripped.startswith("-"):
            in_steps = False
            current = None
        if not in_steps:
            i += 1
            continue

        m_item = re.match(r"^(\s*)-\s+([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m_item and len(m_item.group(1)) >= steps_indent:
            current = {}
            steps.append(current)
            item_indent = len(m_item.group(1))
            key, rest = m_item.group(2), m_item.group(3).strip()
            if rest in ("|", ">", "|-", ">-"):
                block_lines = []
                i += 1
                while i < len(lines):
                    nxt = lines[i]
                    if nxt.strip() and (len(nxt) - len(nxt.lstrip(" "))) <= item_indent + 2:
                        break
                    block_lines.append(nxt)
                    i += 1
                current[key] = "\n".join(block_lines)
                continue
            current[key] = _coerce(rest)
            i += 1
            continue

        if current is not None:
            m_kv = re.match(r"^(\s*)([A-Za-z0-9_-]+):\s*(.*)$", line)
            if m_kv:
                kv_indent = len(m_kv.group(1))
                key, rest = m_kv.group(2), m_kv.group(3).strip()
                if rest in ("|", ">", "|-", ">-"):
                    block_lines = []
                    i += 1
                    while i < len(lines):
                        nxt = lines[i]
                        if nxt.strip() and (len(nxt) - len(nxt.lstrip(" "))) <= kv_indent:
                            break
                        block_lines.append(nxt)
                        i += 1
                    current[key] = "\n".join(block_lines)
                    continue
                if rest == "":
                    # Nested mapping (e.g. env:/with:) — skip indented children
                    nested = {}
                    i += 1
                    while i < len(lines):
                        nxt = lines[i]
                        if nxt.strip() and (len(nxt) - len(nxt.lstrip(" "))) <= kv_indent:
                            break
                        if ":" in nxt:
                            nk, nv = nxt.strip().split(":", 1)
                            nested[nk.strip()] = _coerce(nv)
                        i += 1
                    current[key] = nested
                    continue
                current[key] = _coerce(rest)
        i += 1
    return steps


class DbRetryTests(unittest.TestCase):
    def test_run_db_with_retry_recovers_after_two_lost_connections(self):
        opened = []
        sleeps = []

        class DeadOnCleanupConn:
            def __init__(self, attempt: int, fail_cleanup: bool):
                self.attempt = attempt
                self.fail_cleanup = fail_cleanup
                self.closed = False
                self.rolled_back = False

            def rollback(self):
                self.rolled_back = True
                if self.fail_cleanup:
                    raise OperationalError("rollback failed: SSL connection closed")

            def close(self):
                self.closed = True
                if self.fail_cleanup:
                    raise OperationalError("close failed: broken pipe")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()
                return False

        def connect_fn():
            attempt = len(opened) + 1
            conn = DeadOnCleanupConn(attempt, fail_cleanup=(attempt < 3))
            opened.append(conn)
            return conn

        seen_conns = []

        def work(conn):
            seen_conns.append(conn)
            if len(seen_conns) < 3:
                raise OperationalError("consuming input failed: SSL connection has been closed unexpectedly")
            return {"ok": True, "attempt": conn.attempt}

        result = _call_run_db_with_retry(connect_fn, work, max_retries=3, sleep_fn=sleeps.append)

        self.assertEqual(result, {"ok": True, "attempt": 3})
        self.assertEqual(len(opened), 3, "must open a fresh connection for each attempt")
        self.assertEqual(len({id(c) for c in seen_conns}), 3)
        self.assertTrue(all(c.closed for c in opened), "every connection (including dead ones) must be closed")
        self.assertEqual(len(sleeps), 2, "must sleep before retry 1 and retry 2")
        self.assertTrue(all(0 < s <= 60 for s in sleeps), f"backoff sleeps must be positive and bounded: {sleeps}")

    def test_run_db_with_retry_is_bounded_on_persistent_operational_error(self):
        attempts = 0
        sleeps = []

        class SimpleConn:
            def __init__(self):
                self.closed = False

            def rollback(self):
                pass

            def close(self):
                self.closed = True

        conns = []

        def connect_fn():
            c = SimpleConn()
            conns.append(c)
            return c

        def work(_conn):
            nonlocal attempts
            attempts += 1
            raise OperationalError("consuming input failed: SSL connection has been closed unexpectedly")

        with self.assertRaises(OperationalError):
            _call_run_db_with_retry(connect_fn, work, max_retries=2, sleep_fn=sleeps.append)

        self.assertEqual(attempts, 3, "must stop after exactly 1 + max_retries attempts")
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(c.closed for c in conns))

    def test_run_db_with_retry_does_not_retry_non_connection_errors(self):
        attempts = 0
        sleeps = []

        class SimpleConn:
            def __init__(self):
                self.closed = False

            def rollback(self):
                pass

            def close(self):
                self.closed = True

        def work(_conn):
            nonlocal attempts
            attempts += 1
            raise ValueError("invalid payload")

        with self.assertRaises(ValueError):
            _call_run_db_with_retry(SimpleConn, work, max_retries=3, sleep_fn=sleeps.append)

        self.assertEqual(attempts, 1, "non-connection errors must not be retried")
        self.assertEqual(sleeps, [])


class IngestConnectionLifecycleTests(unittest.TestCase):
    def _invoke_run_ingest(self, tracker: ConnectionTracker, *, sleeps: list):
        sig = inspect.signature(ingest_run.run_ingest)
        kwargs = {}
        if "connect_fn" in sig.parameters:
            kwargs["connect_fn"] = tracker.connect
        if "batch_size" in sig.parameters:
            kwargs["batch_size"] = 2
        if "sleep_fn" in sig.parameters:
            kwargs["sleep_fn"] = sleeps.append

        patches = []
        for mod in (ingest_run, images):
            for attr in ("connect", "connect_db", "_connect", "get_connection"):
                if hasattr(mod, attr):
                    patches.append(patch.object(mod, attr, side_effect=tracker.connect))
        if hasattr(retry, "time"):
            patches.append(patch.object(retry.time, "sleep", side_effect=sleeps.append))
        try:
            import psycopg as _pg
            patches.append(patch.object(_pg, "connect", side_effect=tracker.connect))
        except ImportError:
            pass

        with patch.dict("os.environ", {"DATABASE_URL": "postgresql://test.invalid/db"}):
            for p in patches:
                p.start()
            try:
                return ingest_run.run_ingest(**kwargs)
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_run_ingest_holds_no_db_connection_during_gdelt_or_image_http_fetches(self):
        sample_rows = _sample_gdelt_rows(4)
        missing = [
            (f"conflict-csv:{r['SOURCEURL']}", "conflict_csv", r["SOURCEURL"], r["SOURCEURL"])
            for r in sample_rows
        ]
        tracker = ConnectionTracker(missing_image_rows=missing)
        open_during_gdelt = []
        open_during_images = []
        sleeps = []

        def fake_daily_rows(*_args, **_kwargs):
            open_during_gdelt.append(tracker.open_count)
            return "20261005", sample_rows

        def fake_candidate(_source, _source_event_id, info_url, **_kwargs):
            open_during_images.append(tracker.open_count)
            return f"https://cdn.example/img/{info_url.rsplit('/', 1)[-1]}.jpg"

        def fake_usable(img_url, **_kwargs):
            open_during_images.append(tracker.open_count)
            return img_url

        gdelt_patches = [patch.object(gdelt, "daily_rows", side_effect=fake_daily_rows)]
        if hasattr(ingest_run, "daily_rows"):
            gdelt_patches.append(patch.object(ingest_run, "daily_rows", side_effect=fake_daily_rows))

        with patch.object(images, "candidate_image", side_effect=fake_candidate), \
                patch.object(images, "usable_image", side_effect=fake_usable):
            for p in gdelt_patches:
                p.start()
            try:
                self._invoke_run_ingest(tracker, sleeps=sleeps)
            finally:
                for p in reversed(gdelt_patches):
                    p.stop()

        self.assertEqual(open_during_gdelt, [0], "0 DB connections must be open during GDELT network fetch")
        if open_during_images:
            self.assertTrue(
                all(c == 0 for c in open_during_images),
                f"0 DB connections must be open during image HTTP lookups, saw: {open_during_images}",
            )
        self.assertEqual(tracker.open_count, 0, "all DB connections must be closed after run_ingest")
        inserts_repr = repr(tracker.event_inserts)
        for row in sample_rows:
            self.assertIn(row["SOURCEURL"], inserts_repr)

    def test_run_ingest_retries_mid_batch_connection_drop_and_survives_thumbnail_error(self):
        sample_rows = _sample_gdelt_rows(4)
        tracker = ConnectionTracker(
            missing_image_rows=[
                ("conflict-csv:https://news.example/1", "conflict_csv", "https://news.example/1", "https://news.example/1")
            ],
            fail_first_event_insert=1,
            forbid_rollback_on_closed=True,
        )
        sleeps = []

        def failing_thumbnails(*_args, **_kwargs):
            raise RuntimeError("simulated thumbnail outage")

        extra_patches = [
            patch.object(gdelt, "daily_rows", return_value=("20261005", sample_rows)),
            patch.object(images, "fill_missing_images", side_effect=failing_thumbnails),
        ]
        if hasattr(ingest_run, "daily_rows"):
            extra_patches.append(patch.object(ingest_run, "daily_rows", return_value=("20261005", sample_rows)))
        if hasattr(ingest_run, "fill_missing_images"):
            extra_patches.append(patch.object(ingest_run, "fill_missing_images", side_effect=failing_thumbnails))

        for p in extra_patches:
            p.start()
        try:
            self._invoke_run_ingest(tracker, sleeps=sleeps)
        finally:
            for p in reversed(extra_patches):
                p.stop()

        self.assertGreaterEqual(len(tracker.opened_conns), 2, "mid-batch drop must reconnect on a fresh connection")
        inserts_repr = repr(tracker.event_inserts)
        for row in sample_rows:
            self.assertIn(row["SOURCEURL"], inserts_repr)
        self.assertEqual(tracker.rollback_on_closed_calls, 0, "must never call rollback() on a closed/dead connection")
        self.assertEqual(tracker.open_count, 0)

    def test_fill_missing_images_closes_read_conn_before_http_and_retries_batched_writes(self):
        missing = [(f"ev:{i}", "conflict_csv", f"src:{i}", f"https://news.example/{i}") for i in range(1, 5)]
        tracker = ConnectionTracker(missing_image_rows=missing, fail_first_image_update=1)
        sleeps = []
        open_during_http = []
        read_conn_closed_during_http = []

        def fake_candidate(_source, _source_event_id, info_url, **_kwargs):
            open_during_http.append(tracker.open_count)
            read_conn_closed_during_http.append(tracker.opened_conns[0].closed)
            if info_url.endswith("/4"):
                return None  # simulate one story without a thumbnail
            return f"https://cdn.example/{info_url.rsplit('/', 1)[-1]}.jpg"

        def fake_usable(img_url, **_kwargs):
            open_during_http.append(tracker.open_count)
            read_conn_closed_during_http.append(tracker.opened_conns[0].closed)
            return img_url

        sig = inspect.signature(images.fill_missing_images)
        kwargs = {}
        if "connect_fn" in sig.parameters:
            kwargs["connect_fn"] = tracker.connect
        if "batch_size" in sig.parameters:
            kwargs["batch_size"] = 2
        if "sleep_fn" in sig.parameters:
            kwargs["sleep_fn"] = sleeps.append

        patches = [
            patch.object(images, "candidate_image", side_effect=fake_candidate),
            patch.object(images, "usable_image", side_effect=fake_usable),
            patch.object(retry.time, "sleep", side_effect=sleeps.append) if hasattr(retry, "time") else patch("time.sleep", side_effect=sleeps.append),
        ]
        for attr in ("connect", "connect_db", "_connect", "get_connection"):
            if hasattr(images, attr):
                patches.append(patch.object(images, attr, side_effect=tracker.connect))
        try:
            import psycopg as _pg
            patches.append(patch.object(_pg, "connect", side_effect=tracker.connect))
        except ImportError:
            pass

        for p in patches:
            p.start()
        try:
            updated = images.fill_missing_images(conn=None, **kwargs)
        finally:
            for p in reversed(patches):
                p.stop()

        self.assertTrue(open_during_http, "HTTP lookup functions must have been called")
        self.assertTrue(all(c == 0 for c in open_during_http), f"0 DB conns allowed during HTTP: {open_during_http}")
        self.assertTrue(all(read_conn_closed_during_http), "read connection must be CLOSED before any HTTP lookup")
        self.assertGreaterEqual(len(tracker.opened_conns), 3, "read conn + failed write conn + retried write conn")
        updates_repr = repr(tracker.image_updates)
        for i in (1, 2, 3):
            self.assertIn(f"https://cdn.example/{i}.jpg", updates_repr)
        self.assertNotIn("https://cdn.example/4.jpg", updates_repr)
        if isinstance(updated, int):
            self.assertEqual(updated, 3)
        self.assertEqual(tracker.open_count, 0)


class DailyIngestWorkflowTests(unittest.TestCase):
    def test_daily_ingest_workflow_isolates_gdelt_runs_prune_always_and_fails_on_error(self):
        workflow_path = REPO_ROOT / ".github/workflows/daily-ingest.yml"
        self.assertTrue(workflow_path.is_file(), f"missing workflow file: {workflow_path}")
        steps = _parse_workflow_steps(workflow_path)
        self.assertTrue(steps, "workflow must define job steps")

        by_name = {step.get("name"): (idx, step) for idx, step in enumerate(steps) if step.get("name")}

        # 1. Load GDELT conflict events has continue-on-error: true and an id.
        self.assertIn("Load GDELT conflict events", by_name)
        gdelt_idx, gdelt_step = by_name["Load GDELT conflict events"]
        self.assertIs(gdelt_step.get("continue-on-error"), True)
        gdelt_id = gdelt_step.get("id")
        self.assertTrue(isinstance(gdelt_id, str) and gdelt_id.strip(), "GDELT step must define an id")

        # 2. Fill missing thumbnails and Link related stories come after GDELT and do not depend on GDELT succeeding.
        for name in ("Fill missing thumbnails", "Link related stories"):
            self.assertIn(name, by_name)
            idx, step = by_name[name]
            self.assertGreater(idx, gdelt_idx, f"{name} must run after Load GDELT conflict events")
            cond = str(step.get("if", ""))
            self.assertNotIn(
                f"steps.{gdelt_id}.outcome",
                cond,
                f"{name} must not depend on GDELT succeeding",
            )

        # 3. Drop data older than 90 days has if: always().
        self.assertIn("Drop data older than 90 days", by_name)
        _prune_idx, prune_step = by_name["Drop data older than 90 days"]
        prune_if = str(prune_step.get("if", "")).strip()
        self.assertRegex(
            prune_if,
            r"^(\$\{\{\s*)?always\(\)(\s*\}\})?$",
            f"Drop data older than 90 days must have if: always(), got {prune_if!r}",
        )

        # 4. Final step checks step outcomes (including GDELT's id) and exits non-zero so workflow ends RED.
        final_step = steps[-1]
        final_text = f"{final_step.get('if', '')}\n{final_step.get('env', '')}\n{final_step.get('run', '')}"
        self.assertIn(f"steps.{gdelt_id}.outcome", final_text, "final step must check GDELT step outcome")
        self.assertIn("outcome", final_text)
        self.assertIn("exit 1", str(final_step.get("run", "")), "final step must fail the workflow with exit 1")
        for step in steps[:-1]:
            if step.get("continue-on-error") is True and step.get("id"):
                self.assertIn(
                    f"steps.{step['id']}.outcome",
                    final_text,
                    f"final step must check continue-on-error step {step['id']!r}",
                )


class GeminiQuotaKindTests(unittest.TestCase):
    MESSAGE = "429 RESOURCE_EXHAUSTED. You exceeded your current quota. quotaId: GenerateRequestsPer{}PerProjectPerModel-FreeTier"

    def _call(self, period):
        from jobs.retry import call_gemini_with_retry

        replies = [RuntimeError(self.MESSAGE.format(period)), "ok"]

        def reply():
            item = replies.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        return call_gemini_with_retry(reply, sleep_fn=lambda _seconds: None)

    def test_per_minute_limit_is_retried(self):
        self.assertEqual(self._call("Minute"), ("ok", 2))

    def test_daily_limit_stops_without_retry(self):
        from jobs.retry import GeminiQuotaError

        with self.assertRaises(GeminiQuotaError) as caught:
            self._call("Day")
        self.assertEqual(caught.exception.attempts, 1)


if __name__ == "__main__":
    unittest.main()
