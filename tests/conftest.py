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


@pytest.fixture(autouse=True, scope="session")
def _guard_real_memory_file():
    """The legacy machine-wide memory.json holds the user's own data: the suite must never touch it.

    Only stat() is used (never the contents). Each test also gets a temp MEMORY_FILE below.
    """
    from resume_agent.storage import memory

    real = memory.MEMORY_FILE

    def _stamp():
        try:
            st = os.stat(real)
            return (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None

    before = _stamp()
    yield
    assert _stamp() == before, f"the test suite modified the real memory file {real}"


@pytest.fixture(autouse=True)
def _temp_memory_file(monkeypatch, tmp_path):
    from resume_agent.storage import memory

    monkeypatch.setattr(memory, "MEMORY_FILE", str(tmp_path / "memory.json"))


@pytest.fixture(autouse=True)
def _isolated_saved_resume(monkeypatch, tmp_path):
    # The MCP server keeps ONE saved resume on disk. Tests must never read or
    # write the real one: every test gets its own empty directory.
    monkeypatch.setenv("NORTHSTAR_RESUME_DIR", str(tmp_path / "northstar_resume"))
    monkeypatch.setenv("NORTHSTAR_EXPORT_DIR", str(tmp_path / "northstar_exports"))
    # ...and never the developer's own MCP user selection.
    monkeypatch.delenv("RESUME_AGENT_USER_EMAIL", raising=False)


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
