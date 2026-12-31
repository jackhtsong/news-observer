"""Load data/backup_csvs/finalconflictCSV.csv without calling live feeds."""

from __future__ import annotations

import json

from jobs.ingest.run import _write_conflict_batches, database_configured, load_repo_env
from jobs.retry import default_connect


def main() -> None:
    load_repo_env()
    if not database_configured():
        print("DATABASE_URL is empty. Paste the Postgres (Neon) connection string into .env, then run this again.")
        raise SystemExit(1)

    result = _write_conflict_batches(connect_fn=lambda: default_connect(timeout=30))
    if result.get("status") == "ok":
        # Each row links to a news article; fill thumbnails after write connections are closed.
        from jobs.ingest.images import fill_missing_images

        result["images"] = fill_missing_images(sources=("conflict_csv",), limit=200, log=lambda _line: None)
    print(json.dumps(result, indent=2))
    if result.get("status") != "ok":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
