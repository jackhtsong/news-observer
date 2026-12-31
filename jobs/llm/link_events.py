"""
Event linking for Eye of Horus.

Links news stories using mechanism-first AI reasoning: related stories, the same event
reported twice, and causal relationships.

Architecture: Smart candidate generation + batch AI reasoning + quality filtering
"""

import contextvars
import json
import os
import sys
import time
from dataclasses import dataclass
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
API_DIR = REPO_ROOT / "apps" / "api"

for path in (API_DIR, REPO_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from db import database_configured, load_repo_env  # noqa: E402
from jobs.news.sources import NEWS_SOURCES  # noqa: E402
from jobs.retry import (  # noqa: E402
    GeminiQuotaError,
    GeminiTransientError,
    call_gemini_with_retry,
    run_db_with_retry,
    safe_rollback,
)

# Configuration
MODEL = "gemini-3.5-flash-lite"
MIN_CONFIDENCE = 0.3  # Lower threshold for exploratory linking (was 0.7)
MIN_PLAUSIBILITY = 0.5  # Minimum plausibility to run verification stage
BATCH_SIZE_NEWS = 3  # Reduced for two-stage processing (hypothesis + verify)
RATE_LIMIT_DELAY = 4.5  # Seconds between API calls (15 per minute limit = 4 second minimum)
# Daily runs: only stories from the last WINDOW_DAYS are compared, each new story against at
# most MAX_CANDIDATES others, and a run stops after MAX_CALLS Gemini calls. Stories it did not
# reach keep linked_at NULL and are picked up by the next run.
WINDOW_DAYS = 3
MAX_CANDIDATES = 6
MAX_CALLS = 250


@dataclass
class _CallBudget:
    max_calls: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_calls - self.used)

    def record(self, attempts: int) -> None:
        self.used += attempts


_CALL_BUDGET: contextvars.ContextVar[_CallBudget | None] = contextvars.ContextVar("_CALL_BUDGET", default=None)

_LINK_UPSERT = """
INSERT INTO mart.event_link (
    link_id, source_id, target_id, relation,
    confidence, rationale, citations, model
) VALUES (
    %(link_id)s, %(source_id)s, %(target_id)s, %(relation)s,
    %(confidence)s, %(rationale)s, %(citations)s::jsonb, %(model)s
)
ON CONFLICT (link_id) DO UPDATE SET
    relation = EXCLUDED.relation,
    confidence = EXCLUDED.confidence,
    rationale = EXCLUDED.rationale,
    citations = EXCLUDED.citations,
    model = EXCLUDED.model
"""
_RECENT_NEWS_SQL = """
SELECT
    event_id, category, title, summary,
    occurred_at, lat, lng, keywords, linked_at IS NULL
FROM mart.event
WHERE source = ANY(%s)
  AND occurred_at >= now() - make_interval(days => %s)
  AND keywords IS NOT NULL
  AND jsonb_array_length(keywords) > 0
ORDER BY occurred_at DESC
"""
_MARK_LINKED_SQL = "UPDATE mart.event SET linked_at = now() WHERE event_id = ANY(%s)"

# =============================================================================
# SHARED UTILITIES
# =============================================================================

def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate distance between two points in kilometers."""
    R = 6371  # Earth radius in km
    lat1, lng1, lat2, lng2 = map(radians, [lat1, lng1, lat2, lng2])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlng / 2) ** 2
    return 2 * R * asin(sqrt(a))


def _keyword_overlap(keywords_a: list[dict], keywords_b: list[dict]) -> float:
    """
    Calculate keyword overlap between two events.

    Returns: 0.0-1.0 score based on matching keywords
    """
    if not keywords_a or not keywords_b:
        return 0.0

    # Extract keyword text (lowercase)
    terms_a = {kw.get('text', '').lower() for kw in keywords_a}
    terms_b = {kw.get('text', '').lower() for kw in keywords_b}

    # Calculate Jaccard similarity
    intersection = len(terms_a & terms_b)
    union = len(terms_a | terms_b)

    return intersection / union if union > 0 else 0.0


_SCORE_WORDS = {"very high": 0.95, "high": 0.8, "medium": 0.6, "moderate": 0.6, "low": 0.3, "very low": 0.1}


def _score(value) -> float:
    """A model-reported score as a number in 0–1. Gemini usually sends 0.85, but sometimes
    "0.85", "85%", 85, or "high"; anything unreadable counts as 0."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _SCORE_WORDS:
            return _SCORE_WORDS[text]
        percent = text.endswith("%")
        try:
            value = float(text.rstrip("%").strip()) / (100 if percent else 1)
        except ValueError:
            return 0.0
    if not isinstance(value, (int, float)) or value != value:  # not a number, or NaN
        return 0.0
    if 2 < value <= 100:
        value /= 100  # a percentage written as a number (a slightly-over 1.4 is just clamped)
    return max(0.0, min(1.0, float(value)))


def _strings(value) -> list[str]:
    """A model-reported list as strings (a lone string becomes a one-item list)."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in value] if isinstance(value, list) else []


def _has_causal_chain(hypothesis: dict) -> bool:
    """Check if hypothesis contains a causal chain."""
    return len(_strings(hypothesis.get('causal_chain'))) >= 2


def _has_evidence(verification: dict) -> bool:
    """Check if verification has supporting evidence."""
    # The verifier's reply names it explicit_evidence; the link data built from it, evidence.
    return any(_strings(verification.get(key)) for key in ('explicit_evidence', 'evidence', 'world_knowledge'))


def _insert_link(cursor, link: dict):
    """Insert link into mart.event_link table."""
    cursor.execute(_LINK_UPSERT, link)


# =============================================================================
# NEWS ↔ NEWS LINKING
# =============================================================================

def _find_news_news_candidates(news_events: list[dict], pending: set[str],
                                max_candidates: int = MAX_CANDIDATES) -> dict[str, list[dict]]:
    """
    Candidate pairs for each story not yet linked (id in `pending`), against every other
    story in the window. A pair of two pending stories is considered once, from the first.
    Each story keeps its `max_candidates` best candidates, by keyword overlap then recency.

    Returns: Dict mapping news_id → list of candidate news events
    """
    candidates_by_news = {}

    for i, news_a in enumerate(news_events):
        if news_a['id'] not in pending:
            continue
        scored = []

        for j, news_b in enumerate(news_events):
            if i == j or (news_b['id'] in pending and j < i):  # self, or a pair already considered
                continue

            # Strategy 1: Keyword overlap (semantic similarity)
            kw_overlap = _keyword_overlap(
                news_a.get('keywords', []),
                news_b.get('keywords', [])
            )
            time_diff_hours = abs(
                (news_a['occurred_at'] - news_b['occurred_at']).total_seconds() / 3600
            )

            if kw_overlap >= 0.4:  # 40% keyword overlap
                scored.append((kw_overlap, -time_diff_hours, news_b))
                continue

            # Strategy 2: Geographic clustering
            distance = _haversine_km(
                news_a['lat'], news_a['lng'],
                news_b['lat'], news_b['lng']
            )
            if distance < 200 and time_diff_hours < 48:  # Same region, recent
                scored.append((kw_overlap, -time_diff_hours, news_b))
                continue

            # Strategy 3: Same category + recent
            if (news_a.get('category') == news_b.get('category') and
                time_diff_hours < 72):  # Same topic, within 3 days
                scored.append((kw_overlap, -time_diff_hours, news_b))

        scored.sort(key=lambda entry: entry[:2], reverse=True)
        if scored:
            candidates_by_news[news_a['id']] = [entry[2] for entry in scored[:max_candidates]]

    return candidates_by_news


def _build_news_news_hypothesis_prompt(news_a: dict, candidates: list[dict]) -> str:
    """
    STAGE 1: Generate hypotheses about potential connections (liberal, exploratory).
    """
    candidates_text = ""
    for idx, news_b in enumerate(candidates, 1):
        candidates_text += f"""
Article {idx}:
  ID: {news_b['id']}
  Title: {news_b['title']}
  Summary: {(news_b.get('summary') or 'N/A')[:200]}...
  Category: {news_b['category']}
  Published: {news_b['occurred_at']}
  Location: {news_b['lat']}, {news_b['lng']}
  Keywords: {', '.join([kw['text'] for kw in news_b.get('keywords', [])[:5]])}
"""

    return f"""You are an expert at finding connections between news events.

Your task: Find ANY potential relationship between the source article and these candidates, including INDIRECT causal connections.

THINK BROADLY AND EXPLORATIVELY:
- Could one event influence the other through economic channels (markets, supply chains, commodities)?
- Could they share a common underlying cause or be part of the same broader trend?
- Could one trigger policy/market responses mentioned in the other?
- Could they be connected through multi-step causal chains? (A → B → C → D)

TRANSMISSION MECHANISMS TO CONSIDER:
- Economic: Market reactions, commodity prices, supply chain effects, financial impacts
- Political: Policy responses, diplomatic reactions, regulatory changes
- Social: Public sentiment shifts, behavior changes, migration patterns
- Temporal: One event enables, triggers, or sets the stage for another

RELATIONSHIP TYPES:

DIRECT:
- SAME_EVENT: Same story from different sources/angles
- SAME_TOPIC: Related stories on same specific subject

CAUSAL:
- CAUSES: Event A directly led to event B
- CONTRIBUTES_TO: Event A is one contributing factor to B
- ENABLES: Event A makes B possible or likely

INDIRECT:
- AFFECTS_MARKET: Economic transmission (conflict → commodity prices → market reaction)
- AFFECTS_POLICY: Political response chain (event → government action → policy impact)
- SHARES_CONTEXT: Common underlying cause or trend
- TEMPORAL_CORRELATION: Happened around same time with plausible causal mechanism

IMPORTANT:
- Be CREATIVE and EXPLORATORY - we verify facts later
- Consider indirect effects and multi-hop causal chains
- Include "could lead to" reasoning
- Think about world knowledge (e.g., which countries produce what commodities)
- Don't reject connections yet - that happens in verification

SOURCE ARTICLE:
Title: {news_a['title']}
Summary: {(news_a.get('summary') or 'N/A')[:300]}...
Category: {news_a['category']}
Published: {news_a['occurred_at']}
Location: {news_a['lat']}, {news_a['lng']}
Keywords: {', '.join([kw['text'] for kw in news_a.get('keywords', [])[:8]])}

CANDIDATE ARTICLES:
{candidates_text}

RESPOND WITH JSON ARRAY of hypotheses:

[
  {{
    "article_id": "...",
    "type": "SAME_EVENT|CAUSES|AFFECTS_MARKET|AFFECTS_POLICY|SHARES_CONTEXT|etc",
    "causal_chain": ["step 1", "step 2", "step 3", "..."],
    "mechanism": "One-sentence description of the connection",
    "plausibility": 0.0-1.0,
    "reasoning": "Why this connection makes sense, including world knowledge"
  }}
]

If no plausible connections exist, return empty array: []
"""


def _record_budget_error(budget: _CallBudget | None, exc: GeminiTransientError | GeminiQuotaError) -> None:
    if budget is not None and not getattr(exc, "_budget_recorded", False):
        budget.record(exc.attempts)
        exc._budget_recorded = True  # type: ignore[attr-defined]


def _generate_hypotheses_batch(client, news_a: dict, candidates: list[dict]) -> list[dict]:
    """
    STAGE 1: Generate hypotheses about potential connections (liberal).

    Returns: List of hypothesis dicts with plausibility scores
    """
    budget = _CALL_BUDGET.get()
    prompt = _build_news_news_hypothesis_prompt(news_a, candidates)
    try:
        response, attempts = call_gemini_with_retry(
            lambda: client.models.generate_content(
                model=MODEL,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            ),
            budget_remaining=budget.remaining if budget is not None else None,
        )
        if budget is not None:
            budget.record(attempts)
    except (GeminiTransientError, GeminiQuotaError) as exc:
        _record_budget_error(budget, exc)
        raise
    except Exception as e:
        if budget is not None:
            budget.record(1)
        print(f"Error in hypothesis generation: {e}")
        return []

    try:
        data = json.loads(response.text.strip())
    except Exception as e:
        print(f"Error parsing hypothesis response: {e}")
        return []

    if not isinstance(data, list):
        print(f"Warning: Expected list response, got {type(data)}")
        return []

    return data


def _verify_hypothesis(client, hypothesis: dict, news_a: dict, news_b: dict) -> dict | None:
    """
    STAGE 2: Verify a single hypothesis with factual evidence.

    Returns: Verification dict or None if verification fails
    """
    budget = _CALL_BUDGET.get()
    sys.path.insert(0, str(Path(__file__).parent))
    from _verify_news_hypothesis import build_verification_prompt

    try:
        prompt = build_verification_prompt(hypothesis, news_a, news_b)
    except Exception as e:
        print(f"Error building verification prompt: {e}")
        return None

    try:
        response, attempts = call_gemini_with_retry(
            lambda: client.models.generate_content(
                model=MODEL,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            ),
            budget_remaining=budget.remaining if budget is not None else None,
        )
        if budget is not None:
            budget.record(attempts)
    except (GeminiTransientError, GeminiQuotaError) as exc:
        _record_budget_error(budget, exc)
        raise
    except Exception as e:
        if budget is not None:
            budget.record(1)
        print(f"Error in hypothesis verification: {e}")
        return None

    try:
        data = json.loads(response.text.strip())
    except Exception as e:
        print(f"Error parsing verification response: {e}")
        return None

    if not isinstance(data, dict):
        print(f"Warning: Expected dict response, got {type(data)}")
        return None

    return data


def _verify_news_news_batch(client, news_a: dict, candidates: list[dict]) -> tuple[list[dict], int]:
    """
    Two-stage verification: Generate hypotheses → Verify with evidence.

    Returns: (verified link dicts with two-dimensional confidence, verification API calls made)
    """
    budget = _CALL_BUDGET.get()

    # STAGE 1: Generate hypotheses (1 API call, plus any transient retries)
    hypotheses = _generate_hypotheses_batch(client, news_a, candidates)

    if not hypotheses:
        return [], 0

    print(f"    Generated {len(hypotheses)} hypotheses")

    # Filter to high-plausibility hypotheses
    high_plausibility = [h for h in hypotheses if isinstance(h, dict) and _score(h.get('plausibility')) >= MIN_PLAUSIBILITY]

    if not high_plausibility:
        print(f"    No hypotheses above plausibility threshold ({MIN_PLAUSIBILITY})")
        return [], 0

    print(f"    {len(high_plausibility)} hypotheses above plausibility threshold")

    verified_links = []
    verify_calls_fallback = 0
    verify_budget_start = budget.used if budget is not None else 0

    # STAGE 2: Verify each high-plausibility hypothesis
    for hypothesis in high_plausibility:
        article_id = hypothesis.get('article_id')
        # Only accept IDs from this batch; drops hallucinated or out-of-batch IDs
        news_b = next((n for n in candidates if n['id'] == article_id), None)

        if not news_b:
            print(f"    Skipping unknown article_id from model: {article_id}")
            continue

        # Verify with evidence (1 API call per hypothesis, plus any transient retries)
        verification = _verify_hypothesis(client, hypothesis, news_a, news_b)
        verify_calls_fallback += 1
        time.sleep(RATE_LIMIT_DELAY)  # Rate limit

        if not verification or not verification.get('accept'):
            continue

        # Combine hypothesis + verification into link data
        link_data = {
            'article_id': article_id,
            'relationship': True,
            'type': str(hypothesis.get('type') or 'related'),
            'confidence': _score(verification.get('confidence_overall')),
            'confidence_plausibility': _score(verification.get('confidence_plausibility')),
            'confidence_evidence': _score(verification.get('confidence_evidence')),
            'mechanism': str(verification.get('reasoning_chain') or ''),
            'causal_chain': _strings(hypothesis.get('causal_chain')),
            'evidence': _strings(verification.get('explicit_evidence')),
            'world_knowledge': _strings(verification.get('world_knowledge')),
            'verdict': str(verification.get('verdict') or 'UNKNOWN'),
        }

        verified_links.append(link_data)

    verify_budget_delta = (budget.used - verify_budget_start) if budget is not None else 0
    verify_calls = verify_budget_delta if verify_budget_delta > 0 else verify_calls_fallback
    return verified_links, verify_calls


def _rows_to_news_events(rows) -> tuple[list[dict], set[str]]:
    news_events = []
    pending = set()
    for row in rows:
        if row[8]:
            pending.add(row[0])
        news_events.append({
            'id': row[0],
            'category': row[1],
            'title': row[2],
            'summary': row[3],
            'occurred_at': row[4],
            'lat': row[5],
            'lng': row[6],
            'keywords': row[7] or [],
        })
    return news_events, pending


def link_news_to_news(conn, client, max_calls: int = MAX_CALLS, *, connect_fn=None) -> dict:
    """
    Link news articles to each other.

    Uses mechanism-first AI reasoning with batch processing. When `conn is None`, opens
    short-lived retried DB connections only to read candidates and persist each story's
    links, keeping no DB connection open across Gemini calls.

    Returns: Summary dict with counts and statistics
    """
    print("\n=== LINKING NEWS ↔ NEWS ===")

    cursor = None
    if conn is None:
        def _load_and_mark_empty(db_conn):
            with db_conn.cursor() as cur:
                cur.execute(_RECENT_NEWS_SQL, (list(NEWS_SOURCES), WINDOW_DAYS))
                rows = cur.fetchall()
            events, pend = _rows_to_news_events(rows)
            cands = _find_news_news_candidates(events, pend)
            if client is not None:
                empty_ids = list(pend - set(cands))
                if empty_ids:
                    with db_conn.transaction():
                        with db_conn.cursor() as cur:
                            cur.execute(_MARK_LINKED_SQL, (empty_ids,))
            return events, pend, cands

        news_events, pending, candidates_by_news = run_db_with_retry(_load_and_mark_empty, connect_fn=connect_fn)
    else:
        cursor = conn.cursor()
        cursor.execute(_RECENT_NEWS_SQL, (list(NEWS_SOURCES), WINDOW_DAYS))
        news_events, pending = _rows_to_news_events(cursor.fetchall())
        candidates_by_news = _find_news_news_candidates(news_events, pending)

    print(f"Found {len(news_events)} news events in the last {WINDOW_DAYS} days, {len(pending)} not yet linked")
    print("\nGenerating candidates...")
    total_candidates = sum(len(cands) for cands in candidates_by_news.values())
    print(f"Found {total_candidates} candidate pairs across {len(candidates_by_news)} news articles")

    if client is None:  # Dry run: report candidates only, no API calls or writes
        if cursor is not None:
            cursor.close()
        return {
            'type': 'news_news',
            'dry_run': True,
            'news_count': len(news_events),
            'candidates_evaluated': total_candidates,
        }

    def mark_linked(event_ids):
        cursor.execute(_MARK_LINKED_SQL, (list(event_ids),))

    if conn is not None:
        # New stories with nothing to compare against are done already.
        mark_linked(pending - set(candidates_by_news))
        conn.commit()

    def persist_story(news_id: str, links_to_insert: list[dict]) -> None:
        if conn is None:
            def _write_story(db_conn) -> None:
                with db_conn.transaction():
                    with db_conn.cursor() as cur:
                        if links_to_insert:
                            cur.executemany(_LINK_UPSERT, links_to_insert)
                        cur.execute(_MARK_LINKED_SQL, ([news_id],))

            run_db_with_retry(_write_story, connect_fn=connect_fn)
        else:
            mark_linked([news_id])
            conn.commit()

    # Verify relationships with Gemini (batched)
    links_created = 0
    links_rejected = 0
    stopped_early = False
    budget = _CallBudget(max_calls=max_calls)
    token = _CALL_BUDGET.set(budget)

    print("\nVerifying relationships with AI (two-stage)...")

    try:
        for news_id, candidates in candidates_by_news.items():
            if budget.used >= max_calls:
                stopped_early = True
                print(f"\n  Reached the {max_calls}-call budget; the remaining stories wait for the next run.")
                break
            news_a = next(n for n in news_events if n['id'] == news_id)

            print(f"\n  Analyzing: {news_a['id'][:40]}...")
            used_before = budget.used
            collected_links: list[dict] = []
            target = collected_links if conn is None else cursor
            try:
                calls_used, created, rejected = _link_one(target, client, news_a, candidates)
                if budget.used == used_before:
                    budget.record(calls_used)
            except GeminiQuotaError as error:
                _record_budget_error(budget, error)
                if conn is not None:
                    safe_rollback(conn)
                stopped_early = True
                print(f"    Gemini daily quota reached ({str(error)[:160]}); leaving story pending and stopping.")
                break
            except GeminiTransientError as error:
                _record_budget_error(budget, error)
                if conn is not None:
                    safe_rollback(conn)
                stopped_early = True
                detail = str(error.cause or error)[:160]
                print(
                    f"    Gemini transient failure after {error.attempts} attempts ({detail}); "
                    f"leaving story pending and stopping ({budget.used}/{max_calls} calls)."
                )
                break
            except Exception as error:  # noqa: BLE001 — an unexpected model reply skips this story, not the run
                if conn is not None:
                    safe_rollback(conn)
                print(f"    Skipped: {type(error).__name__}: {str(error)[:160]}")
                if budget.used == used_before:
                    budget.record(1)
                collected_links = []
                created, rejected = 0, 0

            links_created += created
            links_rejected += rejected

            # Persist per source article so a crash only loses the article in progress;
            # a skipped non-transient story is marked too, so a bad reply is not retried daily.
            persist_story(news_id, collected_links)
    finally:
        _CALL_BUDGET.reset(token)
        if cursor is not None:
            cursor.close()

    return {
        'type': 'news_news',
        'news_count': len(news_events),
        'candidates_evaluated': total_candidates,
        'api_calls': budget.used,
        'links_created': links_created,
        'links_rejected': links_rejected,
        'stopped_early': stopped_early,
        'avg_confidence': 0.0,  # TODO: calculate from created links
    }


def _build_story_links(client, news_a: dict, candidates: list[dict]) -> tuple[int, list[dict], int]:
    """Verify one story's candidates without touching the DB. Returns (API calls, links, rejected)."""
    budget = _CALL_BUDGET.get()
    api_calls = links_rejected = 0
    links_to_insert: list[dict] = []

    for batch_start in range(0, len(candidates), BATCH_SIZE_NEWS):
        batch = candidates[batch_start:batch_start + BATCH_SIZE_NEWS]
        batch_budget_start = budget.used if budget is not None else 0

        # Two-stage verification (hypothesis generation + verification calls)
        verified, verify_calls = _verify_news_news_batch(client, news_a, batch)
        batch_delta = (budget.used - batch_budget_start) if budget is not None else 0
        api_calls += batch_delta if batch_delta > 0 else (1 + verify_calls)

        # Rate limiting for hypothesis call
        time.sleep(RATE_LIMIT_DELAY)

        # Process verified links
        for link_data in verified:
            if not link_data.get('relationship'):
                links_rejected += 1
                continue

            confidence = _score(link_data.get('confidence'))
            mechanism = link_data.get('mechanism', '')

            # Quality filtering (relaxed for exploratory linking)
            if (confidence < MIN_CONFIDENCE or
                not _has_causal_chain(link_data) or
                not _has_evidence(link_data)):
                links_rejected += 1
                continue

            # Build detailed rationale with causal chain
            causal_chain_text = " → ".join(link_data.get('causal_chain', []))
            full_rationale = f"{mechanism}\n\nCausal chain: {causal_chain_text}\n\nEvidence: " + \
                            "; ".join(link_data.get('evidence', [])[:3])

            # Create link with two-dimensional confidence
            link = {
                'link_id': f"link:{news_a['id']}:{link_data['article_id']}",
                'source_id': news_a['id'],
                'target_id': link_data['article_id'],
                'relation': link_data['type'].lower().replace('_', '-'),
                'confidence': confidence,
                'rationale': full_rationale,
                'citations': json.dumps({
                    'plausibility': link_data.get('confidence_plausibility', 0),
                    'evidence': link_data.get('confidence_evidence', 0),
                    'verdict': link_data.get('verdict', ''),
                    'world_knowledge': link_data.get('world_knowledge', []),
                }),
                'model': MODEL,
            }

            links_to_insert.append(link)

            # Show results with two-dimensional confidence
            plaus = link_data.get('confidence_plausibility', 0)
            evid = link_data.get('confidence_evidence', 0)
            print(f"    ✓ {link_data['article_id'][:30]:30} "
                  f"({link['relation']:20} conf={confidence:.2f} p={plaus:.2f} e={evid:.2f})")

    return api_calls, links_to_insert, links_rejected


def _link_one(cursor, client, news_a: dict, candidates: list[dict]) -> tuple[int, int, int]:
    """Verify one story's candidates and insert (or collect) its links. Returns (API calls, created, rejected)."""
    api_calls, links_to_insert, links_rejected = _build_story_links(client, news_a, candidates)
    if isinstance(cursor, list):
        cursor.extend(links_to_insert)
    elif cursor is not None:
        for link in links_to_insert:
            _insert_link(cursor, link)
    return api_calls, len(links_to_insert), links_rejected


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================

def link_all_events(dry_run: bool = False, max_calls: int = MAX_CALLS) -> dict:
    """
    Generate links between news events.

    Args:
        dry_run: Count candidates only; no Gemini calls or database writes
        max_calls: Stop after this many Gemini calls; unreached stories wait for the next run

    Returns:
        Summary dict with results from each linking type
    """
    load_repo_env()

    if not database_configured():
        return {
            "ok": False,
            "status": "needs_database_url",
            "detail": "DATABASE_URL not set",
        }

    client = None
    if not dry_run:
        api_key = os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            return {
                "ok": False,
                "status": "needs_google_api_key",
                "detail": "GOOGLE_API_KEY not set for Gemini",
            }

        from google import genai  # type: ignore

        client = genai.Client(api_key=api_key)

    results = {
        "ok": True,
        "status": "dry_run" if dry_run else "complete",
    }
    results['news_news'] = link_news_to_news(None, client, max_calls)
    return results


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Link related news events")
    parser.add_argument("--dry-run", action="store_true",
                        help="Count candidates only; no Gemini calls or database writes")
    parser.add_argument("--max-calls", type=int, default=MAX_CALLS,
                        help="Stop after this many Gemini calls (default: %(default)s)")

    args = parser.parse_args()

    print("=" * 80)
    print("EVENT LINKING" + (" (DRY RUN)" if args.dry_run else ""))
    print("=" * 80)

    result = link_all_events(dry_run=args.dry_run, max_calls=args.max_calls)

    print("\n" + "=" * 80)
    print("LINKING COMPLETE")
    print("=" * 80)
    print(json.dumps(result, indent=2, default=str))

    if not result.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
