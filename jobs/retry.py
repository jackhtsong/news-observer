"""Shared retry, backoff, and safe connection helpers for daily data jobs."""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

REPO_ROOT = Path(__file__).resolve().parents[1]
API_DIR = REPO_ROOT / "apps" / "api"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

T = TypeVar("T")

_DAILY_QUOTA_MARKERS = (
    "exceeded your current quota",
    "quota exceeded",
    "daily",
    "per_day",
    "per day",
    "requestsperday",
)
# Per-minute limits use the same "exceeded your current quota" wording but clear within a minute.
_MINUTE_QUOTA_MARKERS = ("perminute", "per_minute", "per minute")
_DAY_QUOTA_MARKERS = ("perday", "per_day", "per day", "daily")
_TRANSIENT_GEMINI_MARKERS = (
    "503",
    "500",
    "502",
    "504",
    "high demand",
    "unavailable",
    "overloaded",
    "try again",
    "temporarily",
    "deadline exceeded",
    "connection reset",
    "timed out",
    "429",
    "rate limit",
    "too many requests",
)
_CONNECTION_ERROR_NAMES = frozenset({"OperationalError", "InterfaceError"})
_CONNECTION_ERROR_MARKERS = (
    "ssl connection has been closed",
    "connection is lost",
    "server closed the connection",
    "consuming input failed",
)


class GeminiTransientError(RuntimeError):
    """Raised when a transient Gemini failure persists across retries or exhausts the budget."""

    def __init__(
        self,
        message: str,
        *,
        attempts: int = 1,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.cause = cause


class GeminiQuotaError(RuntimeError):
    """Raised on explicit daily or hard Gemini quota exhaustion (non-retryable)."""

    def __init__(self, message: str, *, attempts: int = 0, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.cause = cause


def _error_text(exc: BaseException) -> str:
    parts = [str(exc)]
    for attr in ("status", "message"):
        value = getattr(exc, attr, None)
        if value:
            parts.append(str(value))
    return " ".join(parts).lower()


def _status_code(exc: BaseException) -> int | None:
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def is_daily_quota_error(exc: BaseException) -> bool:
    """True when Gemini explicitly reports daily or hard quota exhaustion."""
    if isinstance(exc, GeminiQuotaError):
        return True
    text = _error_text(exc)
    if any(marker in text for marker in _MINUTE_QUOTA_MARKERS) and not any(marker in text for marker in _DAY_QUOTA_MARKERS):
        return False
    return any(marker in text for marker in _DAILY_QUOTA_MARKERS)


def is_transient_gemini_error(exc: BaseException) -> bool:
    """True for retryable Gemini failures (5xx, high demand, network, transient 429)."""
    if is_daily_quota_error(exc):
        return False
    status = _status_code(exc)
    if status in (500, 502, 503, 504, 429):
        return True
    if status in (400, 401, 403, 404):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    text = _error_text(exc)
    return any(marker in text for marker in _TRANSIENT_GEMINI_MARKERS)


def call_gemini_with_retry(
    fn: Callable[[], T],
    *,
    max_retries: int = 4,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
    budget_remaining: int | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    rand_fn: Callable[[], float] | None = None,
) -> tuple[T, int]:
    """Call `fn()` with bounded exponential backoff + jitter on transient Gemini errors.

    Returns `(result, attempts_used)`. Raises `GeminiQuotaError` on daily quota errors,
    `GeminiTransientError` when transient retries or `budget_remaining` are exhausted, and
    re-raises non-transient exceptions immediately.
    """
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    rng = random.random if rand_fn is None else rand_fn
    max_attempts = 1 + max(0, max_retries)
    if budget_remaining is not None:
        if budget_remaining <= 0:
            raise GeminiTransientError(
                "Gemini call budget exhausted",
                attempts=0,
                cause=RuntimeError("budget exhausted"),
            )
        max_attempts = min(max_attempts, budget_remaining)

    for attempts in range(1, max_attempts + 1):
        try:
            return fn(), attempts
        except Exception as exc:
            if is_daily_quota_error(exc):
                raise GeminiQuotaError(str(exc), attempts=attempts, cause=exc) from exc
            if not is_transient_gemini_error(exc):
                raise
            if attempts >= max_attempts:
                raise GeminiTransientError(
                    f"Gemini transient failure after {attempts} attempts: {exc}",
                    attempts=attempts,
                    cause=exc,
                ) from exc
            delay = min(max_delay, base_delay * (2 ** (attempts - 1))) * (0.5 + 0.5 * rng())
            sleeper(delay)

    raise RuntimeError("unreachable")  # pragma: no cover


def is_connection_error(exc: BaseException) -> bool:
    """True for transient Postgres/Neon socket and connection errors."""
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if any(cls.__name__ in _CONNECTION_ERROR_NAMES for cls in type(exc).__mro__):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _CONNECTION_ERROR_MARKERS)


def safe_close(conn: Any) -> None:
    """Close a database connection without raising if it is already closed or dead."""
    if conn is None:
        return
    try:
        conn.close()
    except Exception:  # noqa: BLE001 — dead sockets can fail on close
        pass


def safe_rollback(conn: Any) -> None:
    """Roll back a database connection without raising if it is already closed or dead."""
    if conn is None or getattr(conn, "closed", False):
        return
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 — dead sockets raise OperationalError on rollback
        pass


def default_connect(timeout: int = 20):
    """Open a fresh Postgres connection using DATABASE_URL."""
    import psycopg

    from db import database_url

    return psycopg.connect(database_url(), connect_timeout=timeout)


def run_db_with_retry(
    fn: Callable[[Any], T],
    *,
    connect_fn: Callable[[], Any] | None = None,
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 15.0,
    sleep_fn: Callable[[float], Any] | None = None,
    rand_fn: Callable[[], float] | None = None,
) -> T:
    """Run `fn(conn)` on a short-lived connection, retrying on transient connection errors."""
    opener = connect_fn or default_connect
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    rng = random.random if rand_fn is None else rand_fn
    max_attempts = 1 + max(0, max_retries)
    for attempt in range(max_attempts):
        conn = None
        try:
            conn = opener()
            return fn(conn)
        except Exception as exc:
            is_conn_err = is_connection_error(exc)
            if not is_conn_err:
                safe_rollback(conn)
            if not is_conn_err or attempt >= max_attempts - 1:
                raise
            delay = min(max_delay, base_delay * (2 ** attempt)) * (0.5 + 0.5 * rng())
            sleeper(delay)
        finally:
            safe_close(conn)

    raise RuntimeError("unreachable")  # pragma: no cover
