-- Indexes for keyset-paged event reads and per-event link lookups in the API.
-- Safe to re-run (idempotent). Applied automatically by
-- `python -m jobs.ingest.apply_schema` in the daily workflow.

CREATE INDEX IF NOT EXISTS event_occurred_id
  ON mart.event (occurred_at DESC, event_id ASC);

CREATE INDEX IF NOT EXISTS event_link_source_id
  ON mart.event_link (source_id);

CREATE INDEX IF NOT EXISTS event_link_target_id
  ON mart.event_link (target_id);
