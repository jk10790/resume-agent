"""Re-classify archetypes on roles already in the inbox.

Archetype used to be read first-match from the whole posting body, which
labelled most of the catalog `software_engineering` -- nearly every engineering
posting mentions the phrase somewhere. Classification now reads the title
first. Existing rows keep their old label until a later search happens to
rediscover them, so this reclassifies them in place. Title and stored body
only: no network, no provider calls.

    python -m scripts.backfill_discovered_archetypes [--dry-run]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from resume_agent.services.discovery.role_families import classify_archetype  # noqa: E402
from resume_agent.storage.user_store import get_db_connection  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report the changes without writing them")
    args = parser.parse_args()

    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT id, job_title, raw_text, archetype FROM discovered_roles").fetchall()
        moves: Counter = Counter()
        updates = []
        for row in rows:
            fresh = classify_archetype(row["job_title"] or "", row["raw_text"] or "")
            if fresh != row["archetype"]:
                moves[f'{row["archetype"]} -> {fresh}'] += 1
                updates.append((fresh, row["id"]))

        for line, count in moves.most_common():
            print(f"{count:5d}  {line}")
        print(f"\n{len(updates)} of {len(rows)} roles reclassified")

        if updates and not args.dry_run:
            conn.executemany("UPDATE discovered_roles SET archetype = ? WHERE id = ?", updates)
            conn.commit()
            print("written")
        elif args.dry_run:
            print("dry run: nothing written")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
