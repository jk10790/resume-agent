"""
SQLite-backed local user/profile store.

This module is the first step in moving user-scoped state out of local JSON
files and into a durable, authenticated local data store.
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from ..config import settings
from ..utils.logger import logger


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
            updated_at TEXT NOT NULL,
            last_login_at TEXT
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
            evidence_snippet TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, canonical_name, state),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_quality_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            doc_id TEXT NOT NULL,
            report_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, doc_id),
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
        CREATE TABLE IF NOT EXISTS user_evidence_inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            tags_json TEXT DEFAULT '[]',
            source TEXT DEFAULT 'user_manual',
            state TEXT DEFAULT 'confirmed',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovered_roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            canonical_url TEXT NOT NULL,
            source_urls_json TEXT NOT NULL DEFAULT '[]',
            source_domain TEXT NOT NULL,
            company TEXT NOT NULL,
            job_title TEXT NOT NULL,
            matched_title_variant TEXT,
            location TEXT,
            remote_mode TEXT NOT NULL DEFAULT 'unknown',
            employment_type TEXT NOT NULL DEFAULT 'unknown',
            apply_url TEXT,
            posted_at TEXT,
            posted_label TEXT,
            date_confidence TEXT NOT NULL DEFAULT 'unknown',
            archetype TEXT NOT NULL DEFAULT 'unknown',
            extraction_confidence REAL NOT NULL DEFAULT 0.0,
            raw_text TEXT NOT NULL DEFAULT '',
            raw_text_hash TEXT,
            short_tldr TEXT NOT NULL DEFAULT '',
            matched_filters_json TEXT NOT NULL DEFAULT '[]',
            possible_blockers_json TEXT NOT NULL DEFAULT '[]',
            compensation TEXT,
            fit_score REAL,
            fit_should_apply INTEGER,
            fit_evaluation_json TEXT,
            fit_evaluated_at TEXT,
            rank_score REAL NOT NULL DEFAULT 0.0,
            triage_verdict TEXT,
            triage_reason TEXT,
            triage_quote TEXT,
            brief_version INTEGER,
            freshness_json TEXT,
            inbox_state TEXT NOT NULL DEFAULT 'discovered',
            opened_in_tailor_at TEXT,
            opened_strategy_brief_id INTEGER,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            last_scraped_at TEXT,
            last_ranked_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, canonical_url),
            FOREIGN KEY(user_id) REFERENCES users(id),
            FOREIGN KEY(opened_strategy_brief_id) REFERENCES job_strategy_briefs(id)
        )
        """
    )
    discovered_role_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(discovered_roles)").fetchall()
    }
    if "compensation" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN compensation TEXT")
    if "fit_score" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN fit_score REAL")
    if "fit_should_apply" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN fit_should_apply INTEGER")
    if "fit_evaluation_json" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN fit_evaluation_json TEXT")
    if "fit_evaluated_at" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN fit_evaluated_at TEXT")
    if "triage_verdict" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN triage_verdict TEXT")
    if "triage_reason" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN triage_reason TEXT")
    if "triage_quote" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN triage_quote TEXT")
    if "brief_version" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN brief_version INTEGER")
    if "freshness_json" not in discovered_role_columns:
        conn.execute("ALTER TABLE discovered_roles ADD COLUMN freshness_json TEXT")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovered_role_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            discovered_role_id INTEGER NOT NULL,
            decision TEXT NOT NULL,
            reasons_json TEXT NOT NULL DEFAULT '[]',
            comment TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id),
            FOREIGN KEY(discovered_role_id) REFERENCES discovered_roles(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_saved_searches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            criteria_json TEXT NOT NULL DEFAULT '{}',
            is_default INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_used_at TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_user_preferences (
            user_id INTEGER PRIMARY KEY,
            defaults_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_suggestion_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            suggestion_key TEXT NOT NULL,
            action TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS north_star_briefs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            version INTEGER NOT NULL,
            body_yaml TEXT NOT NULL,
            derived_criteria_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            accepted_at TEXT,
            UNIQUE(user_id, version),
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS brief_edit_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            brief_id INTEGER NOT NULL,
            diff_yaml TEXT NOT NULL,
            rationale TEXT NOT NULL,
            evidence_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'proposed',
            created_at TEXT NOT NULL,
            decided_at TEXT,
            FOREIGN KEY(brief_id) REFERENCES north_star_briefs(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL DEFAULT 1,
            provider TEXT,
            careers_url TEXT,
            api_url TEXT,
            tags_json TEXT NOT NULL DEFAULT '[]',
            sponsorship_policy TEXT NOT NULL DEFAULT 'unknown',
            cap_exempt INTEGER,
            added_by TEXT NOT NULL DEFAULT 'catalog',
            added_at TEXT NOT NULL,
            last_polled_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS company_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            source_url TEXT NOT NULL,
            quote TEXT,
            confidence REAL NOT NULL DEFAULT 0.0,
            captured_at TEXT NOT NULL,
            FOREIGN KEY(company_id) REFERENCES companies(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS role_sightings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role_id INTEGER NOT NULL,
            seen_at TEXT NOT NULL,
            source TEXT NOT NULL,
            body_hash TEXT,
            req_id TEXT,
            FOREIGN KEY(role_id) REFERENCES discovered_roles(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pipeline_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL UNIQUE,
            user_id INTEGER,
            pipeline TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'awaiting_completion',
            context_json TEXT NOT NULL,
            completed_steps_json TEXT NOT NULL DEFAULT '[]',
            tape_json TEXT NOT NULL DEFAULT '[]',
            pending_task_json TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_skills_user_id ON user_skill_inventory(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_metrics_user_id ON user_metric_inventory(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_quality_reports_user_doc ON user_quality_reports(user_id, doc_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_improved_resumes_user_doc ON user_improved_resumes(user_id, doc_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_briefs_user_job ON job_strategy_briefs(user_id, company, job_title)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_strategy_events_brief ON job_strategy_events(strategy_brief_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_evidence_user_state ON user_evidence_inventory(user_id, state, kind)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_target_archetypes_user ON user_target_archetypes(user_id, tier)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered_roles_user_state ON discovered_roles(user_id, inbox_state)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered_roles_user_rank ON discovered_roles(user_id, rank_score DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered_roles_user_seen ON discovered_roles(user_id, last_seen_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered_roles_user_posted ON discovered_roles(user_id, posted_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered_roles_hash ON discovered_roles(raw_text_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovered_feedback_user_role ON discovered_role_feedback(user_id, discovered_role_id, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovery_saved_searches_user ON discovery_saved_searches(user_id, updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discovery_suggestions_user_key ON discovery_suggestion_events(user_id, suggestion_key, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_north_star_briefs_user_version ON north_star_briefs(user_id, version DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_brief_edit_proposals_user_status ON brief_edit_proposals(user_id, status, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_brief_edit_proposals_brief ON brief_edit_proposals(brief_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_companies_added_by ON companies(added_by)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_company_evidence_company_question ON company_evidence(company_id, question)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_role_sightings_role ON role_sightings(role_id, seen_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pipeline_runs_user ON pipeline_runs(user_id, status)")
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
                SET email = ?, name = ?, picture_url = ?, updated_at = ?, last_login_at = ?
                WHERE google_sub = ?
                """,
                (email, name, picture_url, now, now, google_sub),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (google_sub, email, name, picture_url, created_at, updated_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (google_sub, email, name, picture_url, now, now, now),
            )
        conn.commit()
        updated = conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
        return dict(updated) if updated else {}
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
                SELECT display_name, canonical_name, category, state, source, confidence, evidence_snippet
                FROM user_skill_inventory
                WHERE user_id = ?
                ORDER BY state, LOWER(display_name)
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT display_name, canonical_name, category, state, source, confidence, evidence_snippet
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
                "evidence_snippet": row["evidence_snippet"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def add_user_skill(user_id: int, skill: str, *, state: str = "confirmed", source: str = "user_manual") -> List[str]:
    canonical_name, display_name = _normalize_skill(skill)
    if not display_name:
        return get_user_skills(user_id, state=state)
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO user_skill_inventory (
                user_id, canonical_name, display_name, category, state, source, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, 'general', ?, ?, 1.0, ?, ?)
            ON CONFLICT(user_id, canonical_name, state)
            DO UPDATE SET display_name = excluded.display_name, source = excluded.source, updated_at = excluded.updated_at
            """,
            (user_id, canonical_name, display_name, state, source, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return get_user_skills(user_id, state=state)


def remove_user_skill(user_id: int, skill: str, *, state: str = "confirmed") -> bool:
    canonical_name, _ = _normalize_skill(skill)
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM user_skill_inventory WHERE user_id = ? AND canonical_name = ? AND state = ?",
            (user_id, canonical_name, state),
        )
        conn.commit()
        return cursor.rowcount > 0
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
    prepared: List[tuple[str, str, str, str, float, Optional[str]]] = []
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
                record.get("evidence_snippet"),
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
                user_id, canonical_name, display_name, category, state, source, confidence, evidence_snippet, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (user_id, canonical, display, category, state, item_source, confidence, evidence, now, now)
                for canonical, display, category, item_source, confidence, evidence in prepared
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


def save_quality_report_for_user(user_id: int, doc_id: Optional[str], report: Dict[str, Any]) -> Dict[str, Any]:
    key = doc_id or "latest"
    now = _utcnow()
    payload = json.dumps(report)
    conn = get_db_connection()
    try:
        for row_key in {key, "latest"}:
            conn.execute(
                """
                INSERT INTO user_quality_reports (user_id, doc_id, report_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, doc_id)
                DO UPDATE SET report_json = excluded.report_json, updated_at = excluded.updated_at
                """,
                (user_id, row_key, payload, now, now),
            )
        conn.commit()
        return {"report": report, "doc_id": doc_id, "updated_at": now}
    finally:
        conn.close()


def get_quality_report_for_user(user_id: int, doc_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    key = doc_id or "latest"
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT report_json, updated_at FROM user_quality_reports WHERE user_id = ? AND doc_id = ?",
            (user_id, key),
        ).fetchone()
        if not row:
            return None
        return {
            "report": json.loads(row["report_json"]),
            "doc_id": doc_id,
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()


def clear_quality_report_for_user(user_id: int, doc_id: Optional[str] = None) -> None:
    conn = get_db_connection()
    try:
        if doc_id:
            conn.execute(
                "DELETE FROM user_quality_reports WHERE user_id = ? AND doc_id IN (?, 'latest')",
                (user_id, doc_id),
            )
        else:
            conn.execute(
                "DELETE FROM user_quality_reports WHERE user_id = ?",
                (user_id,),
            )
        conn.commit()
    finally:
        conn.close()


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


def clear_improved_resume_for_user(user_id: int, doc_id: Optional[str] = None) -> None:
    conn = get_db_connection()
    try:
        if doc_id:
            conn.execute(
                "DELETE FROM user_improved_resumes WHERE user_id = ? AND doc_id IN (?, 'latest')",
                (user_id, doc_id),
            )
        else:
            conn.execute(
                "DELETE FROM user_improved_resumes WHERE user_id = ?",
                (user_id,),
            )
        conn.commit()
    finally:
        conn.close()


DISCOVERED_ROLE_INBOX_STATES = {"discovered", "shortlisted", "dismissed"}
DISCOVERED_ROLE_SORTS = {"default", "fit"}


# Columns the inbox list view needs. raw_text is deliberately excluded: it holds the
# whole posting body, and shipping it for every row makes a list response that renders
# only short_tldr many megabytes wide. The detail endpoint serves the body instead.
DISCOVERED_ROLE_LIST_COLUMNS = (
    "id, user_id, canonical_url, source_urls_json, source_domain, company, job_title, "
    "matched_title_variant, location, remote_mode, employment_type, apply_url, posted_at, "
    "posted_label, date_confidence, archetype, extraction_confidence, raw_text_hash, "
    "short_tldr, matched_filters_json, possible_blockers_json, compensation, fit_score, "
    "fit_should_apply, fit_evaluated_at, rank_score, inbox_state, opened_in_tailor_at, "
    "opened_strategy_brief_id, first_seen_at, last_seen_at, last_scraped_at, last_ranked_at, "
    "created_at, updated_at"
)


def _normalize_discovered_role_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["source_urls"] = _json_loads(payload.pop("source_urls_json", "[]"), [])
    payload["matched_filters"] = _json_loads(payload.pop("matched_filters_json", "[]"), [])
    payload["possible_blockers"] = _json_loads(payload.pop("possible_blockers_json", "[]"), [])
    if "fit_evaluation_json" in payload:
        payload["fit_evaluation"] = _json_loads(payload.pop("fit_evaluation_json") or "null", None)
    if payload.get("fit_should_apply") is not None:
        payload["fit_should_apply"] = bool(payload["fit_should_apply"])
    return payload


def _normalize_discovered_feedback_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["reasons"] = _json_loads(payload.pop("reasons_json", "[]"), [])
    return payload


def save_or_merge_discovered_role_for_user(user_id: int, role_payload: Dict[str, Any]) -> Dict[str, Any]:
    now = _utcnow()
    canonical_url = str(role_payload.get("canonical_url") or "").strip()
    if not canonical_url:
        raise ValueError("canonical_url is required")

    source_urls = sorted({str(url).strip() for url in (role_payload.get("source_urls") or []) if str(url).strip()})
    if canonical_url not in source_urls:
        source_urls.append(canonical_url)

    raw_text = str(role_payload.get("raw_text") or "")
    raw_text_hash = role_payload.get("raw_text_hash") or (sha256(raw_text.encode("utf-8")).hexdigest() if raw_text else None)

    conn = get_db_connection()
    try:
        existing = conn.execute(
            """
            SELECT id, inbox_state, source_urls_json, first_seen_at, opened_in_tailor_at, opened_strategy_brief_id
            FROM discovered_roles
            WHERE user_id = ? AND canonical_url = ?
            """,
            (user_id, canonical_url),
        ).fetchone()

        if existing:
            merged_source_urls = sorted(
                {
                    *(_json_loads(existing["source_urls_json"], []) or []),
                    *source_urls,
                }
            )
            conn.execute(
                """
                UPDATE discovered_roles
                SET source_urls_json = ?, source_domain = ?, company = ?, job_title = ?, matched_title_variant = ?,
                    location = ?, remote_mode = ?, employment_type = ?, apply_url = ?, posted_at = ?, posted_label = ?,
                    date_confidence = ?, archetype = ?, extraction_confidence = ?, raw_text = ?, raw_text_hash = ?,
                    short_tldr = ?, matched_filters_json = ?, possible_blockers_json = ?, rank_score = ?,
                    compensation = ?,
                    last_seen_at = ?, last_scraped_at = ?, last_ranked_at = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    _json_dumps(merged_source_urls),
                    str(role_payload.get("source_domain") or ""),
                    str(role_payload.get("company") or ""),
                    str(role_payload.get("job_title") or ""),
                    role_payload.get("matched_title_variant"),
                    role_payload.get("location"),
                    str(role_payload.get("remote_mode") or "unknown"),
                    str(role_payload.get("employment_type") or "unknown"),
                    role_payload.get("apply_url"),
                    role_payload.get("posted_at"),
                    role_payload.get("posted_label"),
                    str(role_payload.get("date_confidence") or "unknown"),
                    str(role_payload.get("archetype") or "unknown"),
                    float(role_payload.get("extraction_confidence") or 0.0),
                    raw_text,
                    raw_text_hash,
                    str(role_payload.get("short_tldr") or ""),
                    _json_dumps(role_payload.get("matched_filters") or []),
                    _json_dumps(role_payload.get("possible_blockers") or []),
                    float(role_payload.get("rank_score") or 0.0),
                    role_payload.get("compensation"),
                    now,
                    role_payload.get("last_scraped_at") or now,
                    role_payload.get("last_ranked_at") or now,
                    now,
                    existing["id"],
                    user_id,
                ),
            )
            role_id = existing["id"]
        else:
            cursor = conn.execute(
                """
                INSERT INTO discovered_roles (
                    user_id, canonical_url, source_urls_json, source_domain, company, job_title, matched_title_variant,
                    location, remote_mode, employment_type, apply_url, posted_at, posted_label, date_confidence,
                    archetype, extraction_confidence, raw_text, raw_text_hash, short_tldr, matched_filters_json,
                    possible_blockers_json, rank_score, compensation, inbox_state, opened_in_tailor_at, opened_strategy_brief_id,
                    first_seen_at, last_seen_at, last_scraped_at, last_ranked_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', NULL, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    canonical_url,
                    _json_dumps(source_urls),
                    str(role_payload.get("source_domain") or ""),
                    str(role_payload.get("company") or ""),
                    str(role_payload.get("job_title") or ""),
                    role_payload.get("matched_title_variant"),
                    role_payload.get("location"),
                    str(role_payload.get("remote_mode") or "unknown"),
                    str(role_payload.get("employment_type") or "unknown"),
                    role_payload.get("apply_url"),
                    role_payload.get("posted_at"),
                    role_payload.get("posted_label"),
                    str(role_payload.get("date_confidence") or "unknown"),
                    str(role_payload.get("archetype") or "unknown"),
                    float(role_payload.get("extraction_confidence") or 0.0),
                    raw_text,
                    raw_text_hash,
                    str(role_payload.get("short_tldr") or ""),
                    _json_dumps(role_payload.get("matched_filters") or []),
                    _json_dumps(role_payload.get("possible_blockers") or []),
                    float(role_payload.get("rank_score") or 0.0),
                    role_payload.get("compensation"),
                    now,
                    now,
                    role_payload.get("last_scraped_at") or now,
                    role_payload.get("last_ranked_at") or now,
                    now,
                    now,
                ),
            )
            role_id = cursor.lastrowid

        conn.commit()
        row = conn.execute("SELECT * FROM discovered_roles WHERE user_id = ? AND id = ?", (user_id, role_id)).fetchone()
        return _normalize_discovered_role_row(row) if row else {}
    finally:
        conn.close()


def get_discovered_role_for_user(user_id: int, role_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM discovered_roles WHERE user_id = ? AND id = ?",
            (user_id, role_id),
        ).fetchone()
        return _normalize_discovered_role_row(row) if row else None
    finally:
        conn.close()


def list_discovered_roles_for_user(
    user_id: int,
    inbox_state: str = "active",
    search: Optional[str] = None,
    limit: int = 50,
    sort: str = "default",
    evaluated_only: bool = False,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """List a user's discovered roles, newest/highest-ranked first within `inbox_state`.

    `offset` (default 0, so every pre-existing caller that never passed it is
    unaffected) skips this many matching rows before `limit` is applied, via a
    real SQL `OFFSET` -- this is what lets a caller reach the 101st+ row of a
    large inbox; previously this function had no way to express that at all
    (a bare `LIMIT` with no offset), so `discover_list` could never page past
    the top 100 rows no matter what it passed for `offset` upstream. See
    `resume_agent.agent.mcp_discovery.discover_list` for the caller that
    threads a session's `offset` argument through to this parameter.
    """
    limit = max(1, min(int(limit or 50), 100))
    offset = max(0, int(offset or 0))
    normalized_state = (inbox_state or "active").strip().lower()
    normalized_sort = (sort or "default").strip().lower()
    if normalized_sort not in DISCOVERED_ROLE_SORTS:
        raise ValueError("Unsupported sort")
    clauses = ["user_id = ?"]
    params: List[Any] = [user_id]

    if normalized_state == "active":
        clauses.append("inbox_state IN ('discovered', 'shortlisted')")
        order_by = "CASE WHEN inbox_state = 'shortlisted' THEN 0 ELSE 1 END, rank_score DESC, posted_at DESC, last_seen_at DESC"
    elif normalized_state == "all":
        order_by = "CASE WHEN inbox_state = 'shortlisted' THEN 0 WHEN inbox_state = 'discovered' THEN 1 ELSE 2 END, rank_score DESC, posted_at DESC, last_seen_at DESC"
    elif normalized_state == "dismissed":
        clauses.append("inbox_state = 'dismissed'")
        order_by = """
            (
                SELECT MAX(created_at)
                FROM discovered_role_feedback feedback
                WHERE feedback.user_id = discovered_roles.user_id
                  AND feedback.discovered_role_id = discovered_roles.id
            ) DESC,
            updated_at DESC
        """
    elif normalized_state in {"discovered", "shortlisted"}:
        clauses.append("inbox_state = ?")
        params.append(normalized_state)
        order_by = "rank_score DESC, posted_at DESC, last_seen_at DESC"
    else:
        raise ValueError("Unsupported inbox_state")

    if search and search.strip():
        token = f"%{search.strip().lower()}%"
        clauses.append(
            "(LOWER(company) LIKE ? OR LOWER(job_title) LIKE ? OR LOWER(location) LIKE ? OR LOWER(short_tldr) LIKE ?)"
        )
        params.extend([token, token, token, token])

    if evaluated_only:
        clauses.append("fit_score IS NOT NULL")

    if normalized_sort == "fit":
        # Unevaluated roles keep their relative order but sink below scored ones,
        # so "sort by fit" never buries a role the user simply has not checked yet.
        order_by = f"CASE WHEN fit_score IS NULL THEN 1 ELSE 0 END, fit_score DESC, {order_by}"

    conn = get_db_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT {DISCOVERED_ROLE_LIST_COLUMNS}
            FROM discovered_roles
            WHERE {' AND '.join(clauses)}
            ORDER BY {order_by}
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return [_normalize_discovered_role_row(row) for row in rows]
    finally:
        conn.close()


def record_discovered_role_feedback_for_user(
    user_id: int,
    role_id: int,
    decision: str,
    reasons: Optional[Sequence[str]],
    comment: Optional[str],
) -> Dict[str, Any]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO discovered_role_feedback (
                user_id, discovered_role_id, decision, reasons_json, comment, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, role_id, decision, _json_dumps(list(reasons or [])), (comment or None), now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM discovered_role_feedback WHERE id = ? AND user_id = ?",
            (cursor.lastrowid, user_id),
        ).fetchone()
        return _normalize_discovered_feedback_row(row) if row else {}
    finally:
        conn.close()


def list_discovered_role_feedback_for_user(user_id: int, role_id: int, limit: int = 5) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT *
            FROM discovered_role_feedback
            WHERE user_id = ? AND discovered_role_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, role_id, limit),
        ).fetchall()
        return [_normalize_discovered_feedback_row(row) for row in rows]
    finally:
        conn.close()


def update_discovered_role_inbox_state_for_user(user_id: int, role_id: int, inbox_state: str) -> Dict[str, Any]:
    normalized_state = (inbox_state or "").strip().lower()
    if normalized_state not in DISCOVERED_ROLE_INBOX_STATES:
        raise ValueError("Unsupported inbox_state")
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE discovered_roles
            SET inbox_state = ?, updated_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (normalized_state, now, user_id, role_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM discovered_roles WHERE user_id = ? AND id = ?", (user_id, role_id)).fetchone()
        return _normalize_discovered_role_row(row) if row else {}
    finally:
        conn.close()


def save_discovered_role_fit_for_user(
    user_id: int,
    role_id: int,
    evaluation: Dict[str, Any],
) -> Dict[str, Any]:
    """Persist a fit evaluation on a discovered role so the inbox can show and sort by it."""
    now = _utcnow()
    score = evaluation.get("score")
    should_apply = evaluation.get("should_apply")
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE discovered_roles
            SET fit_score = ?,
                fit_should_apply = ?,
                fit_evaluation_json = ?,
                fit_evaluated_at = ?,
                updated_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (
                float(score) if score is not None else None,
                int(bool(should_apply)) if should_apply is not None else None,
                _json_dumps(evaluation),
                now,
                now,
                user_id,
                role_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM discovered_roles WHERE user_id = ? AND id = ?", (user_id, role_id)).fetchone()
        return _normalize_discovered_role_row(row) if row else {}
    finally:
        conn.close()


def mark_discovered_role_opened_in_tailor_for_user(user_id: int, role_id: int) -> Dict[str, Any]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE discovered_roles
            SET opened_in_tailor_at = ?, updated_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (now, now, user_id, role_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM discovered_roles WHERE user_id = ? AND id = ?", (user_id, role_id)).fetchone()
        return _normalize_discovered_role_row(row) if row else {}
    finally:
        conn.close()


def link_discovered_role_strategy_brief_for_user(user_id: int, role_id: int, strategy_brief_id: int) -> None:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE discovered_roles
            SET opened_strategy_brief_id = ?, updated_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (strategy_brief_id, now, user_id, role_id),
        )
        conn.commit()
    finally:
        conn.close()


def _normalize_saved_search_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["criteria"] = _json_loads(payload.pop("criteria_json", "{}"), {})
    payload["is_default"] = bool(payload.get("is_default"))
    return payload


def save_discovery_saved_search_for_user(
    user_id: int,
    *,
    name: str,
    criteria: Dict[str, Any],
    search_id: Optional[int] = None,
    is_default: bool = False,
) -> Dict[str, Any]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        if is_default:
            conn.execute("UPDATE discovery_saved_searches SET is_default = 0 WHERE user_id = ?", (user_id,))
        if search_id:
            conn.execute(
                """
                UPDATE discovery_saved_searches
                SET name = ?, criteria_json = ?, is_default = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (name.strip(), json.dumps(criteria or {}), 1 if is_default else 0, now, search_id, user_id),
            )
            saved_id = search_id
        else:
            cursor = conn.execute(
                """
                INSERT INTO discovery_saved_searches (
                    user_id, name, criteria_json, is_default, created_at, updated_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, name.strip(), json.dumps(criteria or {}), 1 if is_default else 0, now, now, None),
            )
            saved_id = cursor.lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM discovery_saved_searches WHERE user_id = ? AND id = ?", (user_id, saved_id)).fetchone()
        return _normalize_saved_search_row(row) if row else {}
    finally:
        conn.close()


def list_discovery_saved_searches_for_user(user_id: int) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT *
            FROM discovery_saved_searches
            WHERE user_id = ?
            ORDER BY is_default DESC, updated_at DESC, id DESC
            """,
            (user_id,),
        ).fetchall()
        return [_normalize_saved_search_row(row) for row in rows]
    finally:
        conn.close()


def get_discovery_saved_search_for_user(user_id: int, search_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM discovery_saved_searches WHERE user_id = ? AND id = ?",
            (user_id, search_id),
        ).fetchone()
        return _normalize_saved_search_row(row) if row else None
    finally:
        conn.close()


def delete_discovery_saved_search_for_user(user_id: int, search_id: int) -> bool:
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM discovery_saved_searches WHERE user_id = ? AND id = ?",
            (user_id, search_id),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def mark_discovery_saved_search_used_for_user(user_id: int, search_id: int) -> None:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE discovery_saved_searches
            SET last_used_at = ?, updated_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (now, now, user_id, search_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_discovery_user_preferences_for_user(user_id: int) -> Dict[str, Any]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT defaults_json, created_at, updated_at FROM discovery_user_preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return {"defaults": {}, "created_at": None, "updated_at": None}
        return {
            "defaults": _json_loads(row["defaults_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()


def save_discovery_user_preferences_for_user(user_id: int, defaults: Dict[str, Any]) -> Dict[str, Any]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO discovery_user_preferences (user_id, defaults_json, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET defaults_json = excluded.defaults_json, updated_at = excluded.updated_at
            """,
            (user_id, json.dumps(defaults or {}), now, now),
        )
        conn.commit()
        return get_discovery_user_preferences_for_user(user_id)
    finally:
        conn.close()


def record_discovery_suggestion_event_for_user(
    user_id: int,
    *,
    suggestion_key: str,
    action: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO discovery_suggestion_events (
                user_id, suggestion_key, action, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, suggestion_key, action, json.dumps(payload or {}), now),
        )
        conn.commit()
        return {
            "id": cursor.lastrowid,
            "suggestion_key": suggestion_key,
            "action": action,
            "payload": payload or {},
            "created_at": now,
        }
    finally:
        conn.close()


def get_latest_discovery_suggestion_event_for_user(user_id: int, suggestion_key: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT id, suggestion_key, action, payload_json, created_at
            FROM discovery_suggestion_events
            WHERE user_id = ? AND suggestion_key = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (user_id, suggestion_key),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "suggestion_key": row["suggestion_key"],
            "action": row["action"],
            "payload": _json_loads(row["payload_json"], {}),
            "created_at": row["created_at"],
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


def replace_user_evidence_records(
    user_id: int,
    records: Sequence[Dict[str, Any]],
    *,
    state: str = "confirmed",
    source: str = "user_manual",
) -> List[Dict[str, Any]]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            "DELETE FROM user_evidence_inventory WHERE user_id = ? AND state = ?",
            (user_id, state),
        )
        prepared = []
        for record in records:
            kind = str(record.get("kind") or "").strip()
            title = str(record.get("title") or "").strip()
            content = str(record.get("content") or "").strip()
            if not kind or not title or not content:
                continue
            tags = [str(tag).strip() for tag in record.get("tags", []) if str(tag).strip()]
            prepared.append(
                (
                    user_id,
                    kind,
                    title,
                    content,
                    json.dumps(tags),
                    str(record.get("source") or source),
                    state,
                    now,
                    now,
                )
            )
        conn.executemany(
            """
            INSERT INTO user_evidence_inventory (
                user_id, kind, title, content, tags_json, source, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            prepared,
        )
        conn.commit()
    finally:
        conn.close()
    return get_user_evidence_records(user_id, state=state)


def get_user_evidence_records(user_id: int, *, state: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        if state is None:
            rows = conn.execute(
                """
                SELECT id, kind, title, content, tags_json, source, state, created_at, updated_at
                FROM user_evidence_inventory
                WHERE user_id = ?
                ORDER BY updated_at DESC, id DESC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, kind, title, content, tags_json, source, state, created_at, updated_at
                FROM user_evidence_inventory
                WHERE user_id = ? AND state = ?
                ORDER BY updated_at DESC, id DESC
                """,
                (user_id, state),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "kind": row["kind"],
                "title": row["title"],
                "content": row["content"],
                "tags": json.loads(row["tags_json"] or "[]"),
                "source": row["source"],
                "state": row["state"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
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


def migrate_legacy_skills_to_user(user_id: int, skills: List[str]) -> None:
    """Import legacy file-backed skills into SQLite if the user has no stored skills yet."""
    existing = get_user_skills(user_id)
    if existing or not skills:
        return
    replace_user_skills(user_id, skills, state="confirmed", source="legacy_memory")
    logger.info("Migrated legacy skills into SQLite user profile", user_id=user_id, skill_count=len(skills))


# ---------------------------------------------------------------------------
# North Star Briefs (WP3)
# ---------------------------------------------------------------------------

BRIEF_PROPOSAL_STATUSES = {"proposed", "accepted", "rejected"}
BRIEF_PROPOSAL_DECISIONS = {"accepted", "rejected"}


def _normalize_brief_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["derived_criteria"] = _json_loads(payload.pop("derived_criteria_json", "{}"), {})
    return payload


def _normalize_brief_proposal_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["evidence"] = _json_loads(payload.pop("evidence_json", "[]"), [])
    return payload


def save_brief(user_id: int, body_yaml: str, derived_criteria: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Create a new, immutable brief version. The first version is 1; each call after

    that creates max(existing version) + 1. This never rewrites an existing version --
    edits always create a new row, per the plan's "accepted brief is immutable" rule.
    """
    now = _utcnow()
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT MAX(version) AS max_version FROM north_star_briefs WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        next_version = (row["max_version"] or 0) + 1
        cursor = conn.execute(
            """
            INSERT INTO north_star_briefs (
                user_id, version, body_yaml, derived_criteria_json, created_at, accepted_at
            ) VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (user_id, next_version, body_yaml, json.dumps(derived_criteria or {}), now),
        )
        conn.commit()
        saved = conn.execute("SELECT * FROM north_star_briefs WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return _normalize_brief_row(saved)
    finally:
        conn.close()


def accept_brief(user_id: int, version: int) -> Dict[str, Any]:
    """Stamp `accepted_at` on a brief version, making it immutable and eligible to

    become the active brief. Raises ValueError if the version does not exist.
    """
    now = _utcnow()
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id FROM north_star_briefs WHERE user_id = ? AND version = ?",
            (user_id, version),
        ).fetchone()
        if not row:
            raise ValueError(f"Unknown brief version {version} for user {user_id}")
        conn.execute(
            "UPDATE north_star_briefs SET accepted_at = ? WHERE id = ?",
            (now, row["id"]),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM north_star_briefs WHERE id = ?", (row["id"],)).fetchone()
        return _normalize_brief_row(updated)
    finally:
        conn.close()


def set_brief_criteria(user_id: int, version: int, derived_criteria: Dict[str, Any]) -> Dict[str, Any]:
    """Store compiled search criteria on an existing brief version.

    Raises ValueError if the version does not exist, or if it is already accepted --
    an accepted brief version is immutable, full stop.
    """
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id, accepted_at FROM north_star_briefs WHERE user_id = ? AND version = ?",
            (user_id, version),
        ).fetchone()
        if not row:
            raise ValueError(f"Unknown brief version {version} for user {user_id}")
        if row["accepted_at"]:
            raise ValueError(f"Brief version {version} for user {user_id} is accepted and immutable")
        conn.execute(
            "UPDATE north_star_briefs SET derived_criteria_json = ? WHERE id = ?",
            (json.dumps(derived_criteria or {}), row["id"]),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM north_star_briefs WHERE id = ?", (row["id"],)).fetchone()
        return _normalize_brief_row(updated)
    finally:
        conn.close()


def get_active_brief(user_id: int) -> Optional[Dict[str, Any]]:
    """Return the highest-version accepted brief, or None if the user has never accepted one."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT * FROM north_star_briefs
            WHERE user_id = ? AND accepted_at IS NOT NULL
            ORDER BY version DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        return _normalize_brief_row(row) if row else None
    finally:
        conn.close()


def get_brief_version(user_id: int, version: int) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM north_star_briefs WHERE user_id = ? AND version = ?",
            (user_id, version),
        ).fetchone()
        return _normalize_brief_row(row) if row else None
    finally:
        conn.close()


def list_brief_versions(user_id: int) -> List[Dict[str, Any]]:
    """Return every brief version for the user, newest first."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM north_star_briefs WHERE user_id = ? ORDER BY version DESC",
            (user_id,),
        ).fetchall()
        return [_normalize_brief_row(row) for row in rows]
    finally:
        conn.close()


def create_brief_proposal(
    user_id: int,
    brief_id: int,
    diff_yaml: str,
    rationale: str,
    evidence: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    now = _utcnow()
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO brief_edit_proposals (
                user_id, brief_id, diff_yaml, rationale, evidence_json, status, created_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, 'proposed', ?, NULL)
            """,
            (user_id, brief_id, diff_yaml, rationale, _json_dumps(evidence), now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM brief_edit_proposals WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return _normalize_brief_proposal_row(row)
    finally:
        conn.close()


def list_brief_proposals(user_id: int, status: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        if status:
            rows = conn.execute(
                """
                SELECT * FROM brief_edit_proposals
                WHERE user_id = ? AND status = ?
                ORDER BY created_at DESC, id DESC
                """,
                (user_id, status),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM brief_edit_proposals WHERE user_id = ? ORDER BY created_at DESC, id DESC",
                (user_id,),
            ).fetchall()
        return [_normalize_brief_proposal_row(row) for row in rows]
    finally:
        conn.close()


def decide_brief_proposal(proposal_id: int, status: str) -> Dict[str, Any]:
    """Accept or reject a brief edit proposal. Raises ValueError for any status other

    than 'accepted' or 'rejected', or for an unknown proposal id.
    """
    normalized = (status or "").strip().lower()
    if normalized not in BRIEF_PROPOSAL_DECISIONS:
        raise ValueError(f"Unsupported proposal decision: {status!r}")
    now = _utcnow()
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT id FROM brief_edit_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not row:
            raise ValueError(f"Unknown brief proposal {proposal_id}")
        conn.execute(
            "UPDATE brief_edit_proposals SET status = ?, decided_at = ? WHERE id = ?",
            (normalized, now, proposal_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM brief_edit_proposals WHERE id = ?", (proposal_id,)).fetchone()
        return _normalize_brief_proposal_row(updated)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Companies and company evidence (WP4)
# ---------------------------------------------------------------------------

# Rank companies.added_by so a re-seed from config/discovery_sources.yml (added_by=
# 'catalog') can never clobber a company a script curated or a session deliberately
# added. upsert_company only ever moves this value "up".
COMPANY_ADDED_BY_RANK = {"catalog": 0, "script": 1, "session": 2}


def _normalize_company_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["tags"] = _json_loads(payload.pop("tags_json", "[]"), [])
    payload["enabled"] = bool(payload.get("enabled"))
    if payload.get("cap_exempt") is not None:
        payload["cap_exempt"] = bool(payload["cap_exempt"])
    return payload


def upsert_company(
    name: str,
    *,
    provider: Optional[str] = None,
    careers_url: Optional[str] = None,
    api_url: Optional[str] = None,
    tags: Optional[Sequence[str]] = None,
    sponsorship_policy: Optional[str] = None,
    cap_exempt: Optional[bool] = None,
    enabled: Optional[bool] = None,
    added_by: str = "catalog",
) -> Dict[str, Any]:
    """Insert a company on a new name; on an existing name (case-insensitive), update

    only the fields explicitly passed (None means "leave alone"). Calling this twice
    with the same arguments leaves exactly one row -- this is the idempotency the
    catalog seeding step and `company_add` both depend on.
    """
    normalized_name = (name or "").strip()
    if not normalized_name:
        raise ValueError("company name is required")
    now = _utcnow()
    conn = get_db_connection()
    try:
        existing = conn.execute(
            "SELECT * FROM companies WHERE LOWER(name) = LOWER(?)",
            (normalized_name,),
        ).fetchone()
        if existing:
            updates: List[str] = []
            params: List[Any] = []
            if provider is not None:
                updates.append("provider = ?")
                params.append(provider)
            if careers_url is not None:
                updates.append("careers_url = ?")
                params.append(careers_url)
            if api_url is not None:
                updates.append("api_url = ?")
                params.append(api_url)
            if tags is not None:
                updates.append("tags_json = ?")
                params.append(_json_dumps(list(tags)))
            if sponsorship_policy is not None:
                updates.append("sponsorship_policy = ?")
                params.append(sponsorship_policy)
            if cap_exempt is not None:
                updates.append("cap_exempt = ?")
                params.append(int(bool(cap_exempt)))
            if enabled is not None:
                updates.append("enabled = ?")
                params.append(int(bool(enabled)))
            existing_rank = COMPANY_ADDED_BY_RANK.get(existing["added_by"], 0)
            incoming_rank = COMPANY_ADDED_BY_RANK.get(added_by, 0)
            if incoming_rank > existing_rank:
                updates.append("added_by = ?")
                params.append(added_by)
            if updates:
                params.append(existing["id"])
                conn.execute(f"UPDATE companies SET {', '.join(updates)} WHERE id = ?", params)
                conn.commit()
            row = conn.execute("SELECT * FROM companies WHERE id = ?", (existing["id"],)).fetchone()
        else:
            cursor = conn.execute(
                """
                INSERT INTO companies (
                    name, enabled, provider, careers_url, api_url, tags_json,
                    sponsorship_policy, cap_exempt, added_by, added_at, last_polled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    normalized_name,
                    int(bool(enabled)) if enabled is not None else 1,
                    provider,
                    careers_url,
                    api_url,
                    _json_dumps(list(tags) if tags is not None else []),
                    sponsorship_policy or "unknown",
                    int(bool(cap_exempt)) if cap_exempt is not None else None,
                    added_by,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM companies WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return _normalize_company_row(row)
    finally:
        conn.close()


def get_company(name: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM companies WHERE LOWER(name) = LOWER(?)",
            ((name or "").strip(),),
        ).fetchone()
        return _normalize_company_row(row) if row else None
    finally:
        conn.close()


def list_companies(*, enabled: Optional[bool] = None, added_by: Optional[str] = None) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if enabled is not None:
        clauses.append("enabled = ?")
        params.append(int(bool(enabled)))
    if added_by is not None:
        clauses.append("added_by = ?")
        params.append(added_by)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            f"SELECT * FROM companies {where} ORDER BY LOWER(name)",
            params,
        ).fetchall()
        return [_normalize_company_row(row) for row in rows]
    finally:
        conn.close()


def set_company_polled(name: str, when: Optional[str] = None) -> None:
    timestamp = when or _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            "UPDATE companies SET last_polled_at = ? WHERE LOWER(name) = LOWER(?)",
            (timestamp, (name or "").strip()),
        )
        conn.commit()
    finally:
        conn.close()


def record_company_evidence(
    company_id: int,
    question: str,
    answer: str,
    source_url: str,
    *,
    quote: Optional[str] = None,
    confidence: float = 0.0,
    captured_at: Optional[str] = None,
) -> Dict[str, Any]:
    now = captured_at or _utcnow()
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO company_evidence (
                company_id, question, answer, source_url, quote, confidence, captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (company_id, question, answer, source_url, quote, float(confidence or 0.0), now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM company_evidence WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def list_company_evidence(
    company_id: int,
    *,
    question: Optional[str] = None,
    stale_after_days: int = 180,
) -> List[Dict[str, Any]]:
    """Return evidence rows for a company. Rows are never dropped for being old --

    each returned dict carries `stale: True` when `captured_at` is older than
    `stale_after_days`, so the caller can display and discount it rather than the
    store silently hiding it.
    """
    conn = get_db_connection()
    try:
        if question:
            rows = conn.execute(
                """
                SELECT * FROM company_evidence
                WHERE company_id = ? AND question = ?
                ORDER BY captured_at DESC, id DESC
                """,
                (company_id, question),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM company_evidence WHERE company_id = ? ORDER BY captured_at DESC, id DESC",
                (company_id,),
            ).fetchall()
        cutoff = datetime.now(timezone.utc) - timedelta(days=stale_after_days)
        results: List[Dict[str, Any]] = []
        for row in rows:
            payload = dict(row)
            captured_at = payload.get("captured_at")
            is_stale = False
            if captured_at:
                try:
                    captured_dt = datetime.fromisoformat(captured_at)
                    if captured_dt.tzinfo is None:
                        captured_dt = captured_dt.replace(tzinfo=timezone.utc)
                    is_stale = captured_dt < cutoff
                except ValueError:
                    # An unparseable captured_at is not evidence of freshness -- the
                    # whole point of the marker is that the caller discounts what it
                    # cannot date, so a garbage timestamp must read as stale, not as
                    # newer than a readable 200-day-old one.
                    is_stale = True
            payload["stale"] = is_stale
            results.append(payload)
        return results
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Role sightings (WP5)
# ---------------------------------------------------------------------------


def record_role_sighting(
    role_id: int,
    source: str,
    *,
    body_hash: Optional[str] = None,
    req_id: Optional[str] = None,
    seen_at: Optional[str] = None,
) -> Dict[str, Any]:
    now = seen_at or _utcnow()
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO role_sightings (role_id, seen_at, source, body_hash, req_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (role_id, now, source, body_hash, req_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM role_sightings WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def list_role_sightings(role_id: int) -> List[Dict[str, Any]]:
    """Return every sighting for a role, oldest first."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM role_sightings WHERE role_id = ? ORDER BY seen_at ASC, id ASC",
            (role_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def list_sightings_for_roles(role_ids: Sequence[int]) -> Dict[int, List[Dict[str, Any]]]:
    """Batch form of list_role_sightings, so a freshness sweep over many roles does not

    issue one query per role. Every requested id is present in the result, mapped to
    an empty list when it has no sightings.
    """
    ids = [int(role_id) for role_id in role_ids]
    if not ids:
        return {}
    conn = get_db_connection()
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"""
            SELECT * FROM role_sightings
            WHERE role_id IN ({placeholders})
            ORDER BY role_id ASC, seen_at ASC, id ASC
            """,
            ids,
        ).fetchall()
        results: Dict[int, List[Dict[str, Any]]] = {role_id: [] for role_id in ids}
        for row in rows:
            payload = dict(row)
            results.setdefault(payload["role_id"], []).append(payload)
        return results
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Role triage and freshness (WP6)
# ---------------------------------------------------------------------------

DISCOVERED_ROLE_TRIAGE_VERDICTS = {"core", "adjacent", "unrelated", "unclear"}


def set_role_triage(
    user_id: int,
    role_id: int,
    verdict: str,
    reason: str,
    *,
    quote: Optional[str] = None,
    brief_version: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Record a session-produced triage verdict on a discovered role.

    The plan's WP6 lists four new discovered_roles columns as a floor, not a cap.
    `triage_quote` is a fifth: the quote is evidence backing the verdict (see
    discover.triage.md rule 3 and the "no supporting quote" rejection rule), and
    evidence must round-trip intact rather than being folded into a text field it
    could corrupt or hide inside.
    """
    normalized_verdict = (verdict or "").strip().lower()
    if normalized_verdict not in DISCOVERED_ROLE_TRIAGE_VERDICTS:
        raise ValueError(f"Unsupported triage verdict: {verdict!r}")
    now = _utcnow()
    stored_reason = (reason or "").strip()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE discovered_roles
            SET triage_verdict = ?, triage_reason = ?, triage_quote = ?, brief_version = ?, updated_at = ?
            WHERE user_id = ? AND id = ?
            """,
            (normalized_verdict, stored_reason, quote, brief_version, now, user_id, role_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM discovered_roles WHERE user_id = ? AND id = ?",
            (user_id, role_id),
        ).fetchone()
        return _normalize_discovered_role_row(row) if row else None
    finally:
        conn.close()


def set_role_freshness(role_id: int, freshness: Dict[str, Any]) -> None:
    """Store freshness evidence (age, repost count, etc. -- see freshness.py) on a role.

    Not user-scoped: a role's sighting history is a property of the posting, not of
    the viewing user.
    """
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            "UPDATE discovered_roles SET freshness_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(freshness or {}), now, role_id),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Pipeline runs (WP1b)
# ---------------------------------------------------------------------------

PIPELINE_RUN_STATUSES = {"awaiting_completion", "running", "completed", "failed"}
PIPELINE_RUN_UPDATABLE_FIELDS = {"status", "context", "completed_steps", "tape", "pending_task", "error"}


def _normalize_pipeline_run_row(row: sqlite3.Row) -> Dict[str, Any]:
    payload = dict(row)
    payload["context"] = _json_loads(payload.pop("context_json", "{}"), {})
    payload["completed_steps"] = _json_loads(payload.pop("completed_steps_json", "[]"), [])
    payload["tape"] = _json_loads(payload.pop("tape_json", "[]"), [])
    payload["pending_task"] = _json_loads(payload.pop("pending_task_json", None), None)
    return payload


def create_pipeline_run(
    run_id: str,
    pipeline: str,
    *,
    user_id: Optional[int] = None,
    context: Dict[str, Any],
    completed_steps: Optional[List[Any]] = None,
    tape: Optional[List[Any]] = None,
    pending_task: Optional[Dict[str, Any]] = None,
    status: str = "awaiting_completion",
) -> Dict[str, Any]:
    if status not in PIPELINE_RUN_STATUSES:
        raise ValueError(f"Unsupported pipeline run status: {status!r}")
    now = _utcnow()
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO pipeline_runs (
                run_id, user_id, pipeline, status, context_json, completed_steps_json,
                tape_json, pending_task_json, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                run_id,
                user_id,
                pipeline,
                status,
                json.dumps(context or {}),
                _json_dumps(completed_steps),
                _json_dumps(tape),
                json.dumps(pending_task) if pending_task is not None else None,
                now,
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _normalize_pipeline_run_row(row)
    finally:
        conn.close()


def get_pipeline_run(run_id: str) -> Optional[Dict[str, Any]]:
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _normalize_pipeline_run_row(row) if row else None
    finally:
        conn.close()


def update_pipeline_run(run_id: str, **fields: Any) -> Dict[str, Any]:
    """Update a pipeline run in place. Accepts any of status, context, completed_steps,

    tape, pending_task, error as keyword arguments; stamps updated_at unconditionally.
    Raises ValueError for an unrecognised field name or an unknown run_id.
    """
    unknown = set(fields) - PIPELINE_RUN_UPDATABLE_FIELDS
    if unknown:
        raise ValueError(f"Unknown pipeline_runs field(s): {', '.join(sorted(unknown))}")
    if "status" in fields and fields["status"] not in PIPELINE_RUN_STATUSES:
        raise ValueError(f"Unsupported pipeline run status: {fields['status']!r}")
    now = _utcnow()
    conn = get_db_connection()
    try:
        existing = conn.execute("SELECT id FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not existing:
            raise ValueError(f"Unknown pipeline run {run_id!r}")
        updates: List[str] = ["updated_at = ?"]
        params: List[Any] = [now]
        if "status" in fields:
            updates.append("status = ?")
            params.append(fields["status"])
        if "context" in fields:
            updates.append("context_json = ?")
            params.append(json.dumps(fields["context"] or {}))
        if "completed_steps" in fields:
            updates.append("completed_steps_json = ?")
            params.append(_json_dumps(fields["completed_steps"]))
        if "tape" in fields:
            updates.append("tape_json = ?")
            params.append(_json_dumps(fields["tape"]))
        if "pending_task" in fields:
            pending_task = fields["pending_task"]
            updates.append("pending_task_json = ?")
            params.append(json.dumps(pending_task) if pending_task is not None else None)
        if "error" in fields:
            updates.append("error = ?")
            params.append(fields["error"])
        params.append(run_id)
        conn.execute(f"UPDATE pipeline_runs SET {', '.join(updates)} WHERE run_id = ?", params)
        conn.commit()
        row = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _normalize_pipeline_run_row(row)
    finally:
        conn.close()


def list_pipeline_runs(
    user_id: Optional[int] = None,
    *,
    status: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(user_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            f"SELECT * FROM pipeline_runs {where} ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, max(1, int(limit or 50))),
        ).fetchall()
        return [_normalize_pipeline_run_row(row) for row in rows]
    finally:
        conn.close()
