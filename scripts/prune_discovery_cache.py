"""Drop expired cache entries and shrink the database file.

The discovery feed cache is the bulk of `applications.db`: whole ATS boards
stored as JSON, several megabytes each. Searches sweep expired rows as they
run, but SQLite keeps the freed pages, so the file only shrinks when something
runs VACUUM. That takes a write lock, so it lives here rather than in a request.

    python -m scripts.prune_discovery_cache [--vacuum]
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from resume_agent.config import settings  # noqa: E402
from resume_agent.storage.cache_store import get_cache_store  # noqa: E402


def _size_mb(path: str) -> float:
    try:
        return os.path.getsize(path) / (1024 * 1024)
    except OSError:
        return 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vacuum", action="store_true", help="rewrite the database to reclaim freed pages")
    parser.add_argument("--namespace", default=None, help="sweep a single cache namespace")
    args = parser.parse_args()

    db_path = settings.resolved_application_db_path
    before = _size_mb(db_path)
    removed = get_cache_store().sweep_expired(args.namespace)
    print(f"swept {removed} expired cache entries")

    if args.vacuum:
        if get_cache_store().reclaim_space(min_free_pages=0):
            print(f"vacuumed: {before:.1f} MB -> {_size_mb(db_path):.1f} MB")
        else:
            print("nothing to reclaim")
    elif removed:
        print("run again with --vacuum to shrink the database file")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
