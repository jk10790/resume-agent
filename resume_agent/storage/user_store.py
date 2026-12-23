"""
SQLite-backed local user/profile store.

This module is the first step in moving user-scoped state out of local JSON
files and into a durable, authenticated local data store.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from ..config import settings


DB_PATH = settings.resolved_application_db_path


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dumps(value: Any) -> str:
    return json.dumps(value or [])


def _json_loads(value: Optional[str], fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def get_db_connection() -> sqlite3.Connection:
    """Get a SQLite connection and ensure user/profile tables exist."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    _initialize_schema(conn)
    return conn


def _initialize_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            google_sub TEXT UNIQUE,
            email TEXT,
            name TEXT,
            picture_url TEXT,
            preferred_resume_doc_id TEXT,
            preferred_resume_name TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(users)").fetchall()
    }
    if "preferred_resume_doc_id" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN preferred_resume_doc_id TEXT")
    if "preferred_resume_name" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN preferred_resume_name TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_skill_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            canonical_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            category TEXT DEFAULT 'general',
            state TEXT DEFAULT 'confirmed',
            source TEXT DEFAULT 'user_manual',
            confidence REAL DEFAULT 1.0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, canonical_name, state),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_metric_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            raw_value TEXT NOT NULL,
            normalized_value TEXT NOT NULL,
            category TEXT DEFAULT 'number',
            evidence_line TEXT,
            source TEXT DEFAULT 'user_confirmed',
            state TEXT DEFAULT 'confirmed',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, normalized_value, state),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_improved_resumes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            doc_id TEXT NOT NULL,
            resume_text TEXT NOT NULL,
            score INTEGER DEFAULT 0,
            metadata_json TEXT DEFAULT '{}',
            version INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, doc_id),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_strategy_briefs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            company TEXT NOT NULL,
            job_title TEXT NOT NULL,
            job_url TEXT,
            archetype TEXT DEFAULT 'general',
            status TEXT DEFAULT 'pending',
            strategy_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_strategy_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            strategy_brief_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            event_payload_json TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id),
            FOREIGN KEY(strategy_brief_id) REFERENCES job_strategy_briefs(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_target_archetypes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            archetype TEXT NOT NULL,
            tier TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, archetype),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )

    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_skills_user_id ON user_skill_inventory(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_metrics_user_id ON user_metric_inventory(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_improved_resumes_user_doc ON user_improved_resumes(user_id, doc_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_briefs_user_job ON job_strategy_briefs(user_id, company, job_title)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_events_brief ON job_strategy_events(strategy_brief_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_target_archetypes_user ON user_target_archetypes(user_id, tier)")
    conn.commit()


def upsert_google_user(*, google_sub: str, email: str, name: Optional[str], picture_url: Optional[str]) -> Dict[str, Any]:
    """Create or update a local user record from Google identity data."""
    now = _utcnow()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
        if row:
            conn.execute(
                """
                UPDATE users
                SET email = ?, name = ?, picture_url = ?, updated_at = ?
                WHERE google_sub = ?
                """,
                (email, name, picture_url, now, google_sub),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (google_sub, email, name, picture_url, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (google_sub, email, name, picture_url, now, now),
            )
        conn.commit()
        updated = conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
        return dict(updated) if updated else {}
    finally:
        conn.close()


def create_local_user() -> Dict[str, Any]:
    """A user row with no Google identity (google_sub and email stay NULL), for installs that never sign in."""
    now = _utcnow()
    conn = get_db_connection()
    try:
        cursor = conn.execute("INSERT INTO users (created_at, updated_at) VALUES (?, ?)", (now, now))
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_user_preferred_resume(user_id: int, doc_id: str, name: Optional[str]) -> Optional[Dict[str, Any]]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE users
            SET preferred_resume_doc_id = ?, preferred_resume_name = ?, updated_at = ?
            WHERE id = ?
            """,
            (doc_id, name, now, user_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _normalize_skill(skill: str) -> tuple[str, str]:
    display_name = (skill or "").strip()
    canonical_name = " ".join(display_name.lower().split())
    return canonical_name, display_name


def get_user_skills(user_id: int, state: str = "confirmed") -> List[str]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT display_name
            FROM user_skill_inventory
            WHERE user_id = ? AND state = ?
            ORDER BY LOWER(display_name)
            """,
            (user_id, state),
        ).fetchall()
        return [row["display_name"] for row in rows]
    finally:
        conn.close()


def get_user_skill_records(user_id: int, state: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        if state is None:
            rows = conn.execute(
                """
                SELECT display_name, canonical_name, category, state, source, confidence
                FROM user_skill_inventory
                WHERE user_id = ?
                ORDER BY state, LOWER(display_name)
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT display_name, canonical_name, category, state, source, confidence
                FROM user_skill_inventory
                WHERE user_id = ? AND state = ?
                ORDER BY LOWER(display_name)
                """,
                (user_id, state),
            ).fetchall()
        return [
            {
                "name": row["display_name"],
                "canonical_name": row["canonical_name"],
                "category": row["category"],
                "state": row["state"],
                "source": row["source"],
                "confidence": row["confidence"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def update_user_skill(user_id: int, old_skill: str, new_skill: str, *, state: str = "confirmed") -> bool:
    old_canonical, _ = _normalize_skill(old_skill)
    new_canonical, new_display = _normalize_skill(new_skill)
    if not new_display:
        return False
    now = _utcnow()
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id FROM user_skill_inventory WHERE user_id = ? AND canonical_name = ? AND state = ?",
            (user_id, old_canonical, state),
        ).fetchone()
        if not row:
            return False
        conn.execute(
            """
            UPDATE user_skill_inventory
            SET canonical_name = ?, display_name = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_canonical, new_display, now, row["id"]),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def replace_user_skills(user_id: int, skills: List[str], *, state: str = "confirmed", source: str = "user_manual") -> List[str]:
    now = _utcnow()
    deduped: List[tuple[str, str]] = []
    seen = set()
    for raw_skill in skills:
        canonical_name, display_name = _normalize_skill(raw_skill)
        if not display_name or canonical_name in seen:
            continue
        seen.add(canonical_name)
        deduped.append((canonical_name, display_name))

    conn = get_db_connection()
    try:
        conn.execute(
            "DELETE FROM user_skill_inventory WHERE user_id = ? AND state = ?",
            (user_id, state),
        )
        conn.executemany(
            """
            INSERT INTO user_skill_inventory (
                user_id, canonical_name, display_name, category, state, source, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, 'general', ?, ?, 1.0, ?, ?)
            """,
            [(user_id, canonical, display, state, source, now, now) for canonical, display in deduped],
        )
        conn.commit()
    finally:
        conn.close()
    return [display for _, display in deduped]


def replace_user_skill_records(
    user_id: int,
    records: Sequence[Dict[str, Any]],
    *,
    state: str,
    source: str,
) -> List[Dict[str, Any]]:
    now = _utcnow()
    prepared: List[tuple[str, str, str, str, float]] = []
    seen = set()
    for record in records:
        canonical_name, display_name = _normalize_skill(str(record.get("name", "")))
        if not display_name or canonical_name in seen:
            continue
        seen.add(canonical_name)
        prepared.append(
            (
                canonical_name,
                display_name,
                str(record.get("category") or "general"),
                str(record.get("source") or source),
                float(record.get("confidence") or 0.5),
            )
        )

    conn = get_db_connection()
    try:
        conn.execute(
            "DELETE FROM user_skill_inventory WHERE user_id = ? AND state = ?",
            (user_id, state),
        )
        conn.executemany(
            """
            INSERT INTO user_skill_inventory (
                user_id, canonical_name, display_name, category, state, source, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (user_id, canonical, display, category, state, item_source, confidence, now, now)
                for canonical, display, category, item_source, confidence in prepared
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return get_user_skill_records(user_id, state=state)


def get_user_metric_records(user_id: int, state: str = "confirmed") -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT raw_value, normalized_value, category, evidence_line, source, state
            FROM user_metric_inventory
            WHERE user_id = ? AND state = ?
            ORDER BY LOWER(raw_value)
            """,
            (user_id, state),
        ).fetchall()
        return [
            {
                "raw": row["raw_value"],
                "normalized": row["normalized_value"],
                "category": row["category"],
                "line": row["evidence_line"],
                "source": row["source"],
                "state": row["state"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def replace_user_metric_records(
    user_id: int,
    records: Sequence[Dict[str, Any]],
    *,
    state: str = "confirmed",
    source: str = "user_confirmed",
) -> List[Dict[str, Any]]:
    now = _utcnow()
    prepared: List[tuple[str, str, str, Optional[str], str]] = []
    seen = set()
    for record in records:
        raw_value = str(record.get("raw") or "").strip()
        normalized = str(record.get("normalized") or "").strip()
        if not raw_value or not normalized or normalized in seen:
            continue
        seen.add(normalized)
        prepared.append(
            (
                raw_value,
                normalized,
                str(record.get("category") or "number"),
                record.get("line"),
                str(record.get("source") or source),
            )
        )

    conn = get_db_connection()
    try:
        conn.execute(
            "DELETE FROM user_metric_inventory WHERE user_id = ? AND state = ?",
            (user_id, state),
        )
        conn.executemany(
            """
            INSERT INTO user_metric_inventory (
                user_id, raw_value, normalized_value, category, evidence_line, source, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (user_id, raw_value, normalized, category, line, metric_source, state, now, now)
                for raw_value, normalized, category, line, metric_source in prepared
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return get_user_metric_records(user_id, state=state)


def save_improved_resume_for_user(
    user_id: int,
    resume_text: str,
    *,
    original_doc_id: Optional[str] = None,
    score: int = 0,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    key = original_doc_id or "latest"
    now = _utcnow()
    metadata = metadata or {}
    conn = get_db_connection()
    try:
        existing = conn.execute(
            "SELECT version FROM user_improved_resumes WHERE user_id = ? AND doc_id = ?",
            (user_id, key),
        ).fetchone()
        version = (existing["version"] if existing else 0) + 1
        for row_key in {key, "latest"}:
            conn.execute(
                """
                INSERT INTO user_improved_resumes (
                    user_id, doc_id, resume_text, score, metadata_json, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, doc_id)
                DO UPDATE SET
                    resume_text = excluded.resume_text,
                    score = excluded.score,
                    metadata_json = excluded.metadata_json,
                    version = excluded.version,
                    updated_at = excluded.updated_at
                """,
                (user_id, row_key, resume_text, score, json.dumps(metadata), version, now, now),
            )
        conn.commit()
        return {
            "text": resume_text,
            "score": score,
            "original_doc_id": original_doc_id,
            "metadata": metadata,
            "updated_at": now,
            "version": version,
        }
    finally:
        conn.close()


def get_improved_resume_for_user(user_id: int, doc_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    key = doc_id or "latest"
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT resume_text, score, metadata_json, version, updated_at
            FROM user_improved_resumes
            WHERE user_id = ? AND doc_id = ?
            """,
            (user_id, key),
        ).fetchone()
        if not row:
            return None
        return {
            "text": row["resume_text"],
            "score": row["score"],
            "original_doc_id": doc_id,
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "updated_at": row["updated_at"],
            "version": row["version"],
        }
    finally:
        conn.close()


def save_job_strategy_brief_for_user(
    user_id: int,
    brief: Dict[str, Any],
    *,
    brief_id: Optional[int] = None,
) -> Dict[str, Any]:
    now = _utcnow()
    payload = dict(brief)
    payload["updated_at"] = now
    payload.setdefault("created_at", now)
    conn = get_db_connection()
    try:
        if brief_id:
            conn.execute(
                """
                UPDATE job_strategy_briefs
                SET company = ?, job_title = ?, job_url = ?, archetype = ?, status = ?, strategy_json = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    str(payload.get("company") or ""),
                    str(payload.get("job_title") or ""),
                    payload.get("job_url"),
                    str(payload.get("archetype") or "general"),
                    str(payload.get("approval_status") or payload.get("status") or "pending"),
                    json.dumps(payload),
                    now,
                    brief_id,
                    user_id,
                ),
            )
            stored_id = brief_id
        else:
            cursor = conn.execute(
                """
                INSERT INTO job_strategy_briefs (
                    user_id, company, job_title, job_url, archetype, status, strategy_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    str(payload.get("company") or ""),
                    str(payload.get("job_title") or ""),
                    payload.get("job_url"),
                    str(payload.get("archetype") or "general"),
                    str(payload.get("approval_status") or payload.get("status") or "pending"),
                    json.dumps(payload),
                    now,
                    now,
                ),
            )
            stored_id = cursor.lastrowid
        conn.commit()
        payload["id"] = stored_id
        return payload
    finally:
        conn.close()


def get_job_strategy_brief_for_user(user_id: int, brief_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT strategy_json, created_at, updated_at
            FROM job_strategy_briefs
            WHERE user_id = ? AND id = ?
            """,
            (user_id, brief_id),
        ).fetchone()
        if not row:
            return None
        payload = json.loads(row["strategy_json"])
        payload["id"] = brief_id
        payload.setdefault("created_at", row["created_at"])
        payload.setdefault("updated_at", row["updated_at"])
        return payload
    finally:
        conn.close()


def find_job_strategy_brief_for_user(
    user_id: int,
    *,
    company: str,
    job_title: str,
) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT id, strategy_json, created_at, updated_at
            FROM job_strategy_briefs
            WHERE user_id = ? AND LOWER(company) = LOWER(?) AND LOWER(job_title) = LOWER(?)
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (user_id, company.strip(), job_title.strip()),
        ).fetchone()
        if not row:
            return None
        payload = json.loads(row["strategy_json"])
        payload["id"] = row["id"]
        payload.setdefault("created_at", row["created_at"])
        payload.setdefault("updated_at", row["updated_at"])
        return payload
    finally:
        conn.close()


def list_job_strategy_briefs_for_user(user_id: int, *, limit: int = 50) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, strategy_json, created_at, updated_at
            FROM job_strategy_briefs
            WHERE user_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        results: List[Dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["strategy_json"])
            payload["id"] = row["id"]
            payload.setdefault("created_at", row["created_at"])
            payload.setdefault("updated_at", row["updated_at"])
            results.append(payload)
        return results
    finally:
        conn.close()


def update_job_strategy_brief_status_for_user(user_id: int, brief_id: int, status: str) -> Optional[Dict[str, Any]]:
    brief = get_job_strategy_brief_for_user(user_id, brief_id)
    if not brief:
        return None
    brief["approval_status"] = status
    return save_job_strategy_brief_for_user(user_id, brief, brief_id=brief_id)


def add_job_strategy_event_for_user(
    user_id: int,
    *,
    strategy_brief_id: int,
    event_type: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    now = _utcnow()
    payload_json = json.dumps(payload or {})
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO job_strategy_events (
                user_id, strategy_brief_id, event_type, event_payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, strategy_brief_id, event_type, payload_json, now),
        )
        conn.commit()
        return {
            "id": cursor.lastrowid,
            "strategy_brief_id": strategy_brief_id,
            "event_type": event_type,
            "payload": payload or {},
            "created_at": now,
        }
    finally:
        conn.close()


def list_job_strategy_events_for_user(user_id: int, strategy_brief_id: int) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, event_type, event_payload_json, created_at
            FROM job_strategy_events
            WHERE user_id = ? AND strategy_brief_id = ?
            ORDER BY id ASC
            """,
            (user_id, strategy_brief_id),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "strategy_brief_id": strategy_brief_id,
                "event_type": row["event_type"],
                "payload": json.loads(row["event_payload_json"] or "{}"),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def replace_user_target_archetypes(user_id: int, records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM user_target_archetypes WHERE user_id = ?", (user_id,))
        prepared = []
        seen: set[str] = set()
        for record in records:
            archetype = str(record.get("archetype") or "").strip()
            tier = str(record.get("tier") or "").strip().lower()
            if not archetype or tier not in {"primary", "secondary", "adjacent"} or archetype in seen:
                continue
            prepared.append((user_id, archetype, tier, now, now))
            seen.add(archetype)
        conn.executemany(
            """
            INSERT INTO user_target_archetypes (user_id, archetype, tier, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            prepared,
        )
        conn.commit()
    finally:
        conn.close()
    return get_user_target_archetypes(user_id)


def get_user_target_archetypes(user_id: int) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, archetype, tier, created_at, updated_at
            FROM user_target_archetypes
            WHERE user_id = ?
            ORDER BY
                CASE tier
                    WHEN 'primary' THEN 0
                    WHEN 'secondary' THEN 1
                    WHEN 'adjacent' THEN 2
                    ELSE 3
                END,
                archetype ASC
            """,
            (user_id,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "archetype": row["archetype"],
                "tier": row["tier"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]
    finally:
        conn.close()
