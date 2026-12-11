"""Relative age labels for postings ("51 days ago"), computed from a timestamp.

Lives in utils so both the extractor and the storage layer can use it without
the store importing from services.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def relative_posted_label(posted_at: str | None, *, now: datetime | None = None) -> str | None:
    """Age of `posted_at` as of now, or None when it is absent or unparseable.

    Timestamps without an offset, and date-only strings ("2026-08-05"), are
    UTC: `astimezone` on a naive datetime would otherwise assume local time.
    """
    if not posted_at:
        return None
    try:
        dt = datetime.fromisoformat(str(posted_at).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    age = (now or datetime.now(timezone.utc)) - dt
    if age < timedelta(days=1):
        hours = max(1, int(age.total_seconds() // 3600))
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = max(1, age.days)
    return f"{days} day{'s' if days != 1 else ''} ago"
