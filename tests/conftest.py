from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def _test_db_path(tmp_path_factory: pytest.TempPathFactory) -> str:
    db_dir = tmp_path_factory.mktemp("db")
    return str(Path(db_dir) / "test_applications.db")


@pytest.fixture(autouse=True, scope="session")
def _patch_global_db_path(_test_db_path: str):
    # Patch the module-level DB_PATH used by get_db_connection() so tests don't
    # mutate the repo's real applications.db.
    from resume_agent.tracking import application_tracker
    from resume_agent.storage import user_store

    application_tracker.DB_PATH = _test_db_path
    user_store.DB_PATH = _test_db_path

    # Some code paths read this env var directly; keep it consistent.
    os.environ.setdefault("APPLICATION_DB_PATH", _test_db_path)


@pytest.fixture(autouse=True)
def _clear_sqlite_state():
    # Clear persisted state between tests for deterministic results.
    from resume_agent.storage.user_store import get_db_connection

    conn = get_db_connection()
    try:
        for table in (
            "users",
            "user_skill_inventory",
            "user_metric_inventory",
            "user_improved_resumes",
            "applications",
            "job_strategy_events",
            "job_strategy_briefs",
            "discovered_role_feedback",
            "discovered_roles",
            # `companies` now feeds every search (company_add rows are merged
            # into the catalog), so a row left behind would leak into the next
            # test's sweep. Evidence first: it references companies.
            "company_evidence",
            "companies",
            "cache_entries",
        ):
            try:
                conn.execute(f"DELETE FROM {table}")
            except Exception:
                # Some tables (e.g. cache_entries) may not be created until first use.
                continue
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _no_real_google_login(monkeypatch, tmp_path):
    # The MCP server signs in to Google through a browser when a fit/tailor run
    # needs the resume. Tests must never open a browser or read the real saved
    # token: behave as the server did before sign-in existed (no services).
    from resume_agent.agent import google_login

    monkeypatch.setattr(google_login, "TOKEN_PATH", tmp_path / "google_token.json")
    monkeypatch.setattr(google_login, "get_google_services", lambda *a, **k: None)


@pytest.fixture
def list_role_sightings():
    """Read every sighting row for one role, oldest first (test-only helper)."""
    from resume_agent.storage.user_store import get_db_connection

    def _list(role_id: int):
        conn = get_db_connection()
        try:
            rows = conn.execute(
                "SELECT * FROM role_sightings WHERE role_id = ? ORDER BY seen_at ASC, id ASC",
                (role_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    return _list
