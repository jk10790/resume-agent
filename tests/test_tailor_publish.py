"""The chat workflow that finishes tailoring: tailor_draft shows the draft, tailor_publish writes it.

Runs are driven to completion through the real MCP functions (`tailor_start` /
`tailor_record`) with the canned session answers from test_northstar_e2e.py.
Google is faked at the Drive/Docs helper functions `save_to_google` imports --
nothing here reaches a real Google API, opens a browser, or reads a real token.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any, List

import pytest

from resume_agent.agent import google_login, mcp_discovery
from resume_agent.pipelines import resumable
from resume_agent.pipelines.context import PipelineServices, TailorRequest
from resume_agent.services.discover_roles_service import DiscoverRolesService
from resume_agent.storage import user_store
from resume_agent.storage.cache_store import get_cache_store
from tests.test_northstar_e2e import (
    HUMANIZED_RESUME_TEXT,
    JD_TEXT,
    RESUME_TEXT,
    FakeATSProvider,
    _text_for,
)

WRITE = list(google_login.PUBLISH_SCOPES)
READ = list(google_login.SCOPES)


# ------------------------------------------------------------------ fixtures


@pytest.fixture(autouse=True)
def _clear_cache():
    get_cache_store().clear_all()
    yield


@pytest.fixture(autouse=True)
def _stub_resume_loading(monkeypatch):
    monkeypatch.setattr("resume_agent.services.resume_source.load_resume_text", lambda *_a, **_k: RESUME_TEXT)


def _user(sub: str) -> int:
    return user_store.upsert_google_user(google_sub=sub, email=f"{sub}@example.com", name="U", picture_url=None)["id"]


_CURRENT = [0]


@pytest.fixture
def me(monkeypatch):
    uid = _user("publish-me")
    _CURRENT[0] = uid
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: _CURRENT[0])
    monkeypatch.setattr(mcp_discovery.settings, "resume_doc_id", None)
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: DiscoverRolesService(provider=FakeATSProvider([]), llm_service=mcp_discovery._prepare_only_llm()),
    )
    return uid


def _role(uid: int, n: int = 1) -> int:
    return user_store.save_or_merge_discovered_role_for_user(
        uid,
        {
            "canonical_url": f"https://boards.example.com/publish/{n}",
            "source_urls": [f"https://boards.example.com/publish/{n}"],
            "source_domain": "boards.example.com",
            "company": "Acme Corp",
            "job_title": "Staff Backend Engineer",
            "raw_text": JD_TEXT,
        },
    )["id"]


def _complete(role_id: int, overrides: dict | None = None) -> str:
    """Drive tailor_start/tailor_record to the end with canned answers; returns the run_id."""
    overrides = overrides or {}
    response = mcp_discovery.tailor_start(role_id)
    for _ in range(12):
        if response.startswith("tailor run") and "finished" in response:
            return re.search(r"tailor run (\S+) finished", response).group(1)
        task = re.search(r"task: (\S+)", response).group(1)
        run_id = re.search(r"run_id: (\S+)", response).group(1)
        token = re.search(r"prepare_token: (\S+)", response).group(1)
        answer = overrides.get(task) or overrides.get(task.split(".")[0] + ".*") or _text_for(task)
        response = mcp_discovery.tailor_record(run_id, token, answer)
    raise AssertionError(f"did not finish: {response[:300]}")


def _complete_as_other() -> str:
    mine = _CURRENT[0]
    other = _user("publish-other")
    _CURRENT[0] = other
    try:
        return _complete(_role(other, 9))
    finally:
        _CURRENT[0] = mine


class FakeGoogle:
    """Patches the Drive/Docs helpers `save_to_google` imports; records every call."""

    def __init__(self, monkeypatch):
        from resume_agent import config

        self.calls: List[tuple] = []
        self.writes: dict[str, str] = {}
        self.copies = 0
        self.fail_write = False
        monkeypatch.setattr(config, "GOOGLE_FOLDER_ID", "BASEFOLDER")
        monkeypatch.setattr(config, "RESUME_DOC_ID", "SOURCEDOC")
        monkeypatch.setattr("resume_agent.storage.google_drive.get_subfolder_id_for_job", self.subfolder)
        monkeypatch.setattr("resume_agent.storage.google_drive.copy_doc_to_folder", self.copy)
        monkeypatch.setattr("resume_agent.storage.google_docs.write_to_google_doc", self.write)
        monkeypatch.setattr("resume_agent.storage.google_docs.create_google_doc_in_folder", self.create)
        monkeypatch.setattr(
            "resume_agent.storage.google_drive_utils.get_file_metadata",
            lambda drive, fid: self._meta(fid),
        )

    def _meta(self, fid):
        self.calls.append(("meta", fid))
        return {"id": fid, "mimeType": "application/vnd.google-apps.document"}

    def subfolder(self, parent, job, company, drive_service=None):
        self.calls.append(("subfolder", parent))
        return "SUBFOLDER"

    def copy(self, source, folder, name, drive_service=None):
        self.calls.append(("copy", source, folder))
        self.copies += 1
        return f"COPY{self.copies}"

    def write(self, doc_id, content, docs_service=None):
        self.calls.append(("write", doc_id))
        if self.fail_write:
            raise RuntimeError("Docs API 403 insufficient permissions")
        self.writes[doc_id] = content

    def create(self, *a, **k):
        self.calls.append(("create",))
        return "CREATED"


def _save_token(scopes_granted: list[str] | None, scopes_requested: list[str] | None = None) -> None:
    saved: dict[str, Any] = {
        "token": "t", "refresh_token": "r", "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "c", "client_secret": "s", "scopes": scopes_requested or scopes_granted or READ,
        "expiry": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).replace(tzinfo=None).isoformat() + "Z",
    }
    if scopes_granted is not None:
        saved["granted_scopes"] = scopes_granted
    google_login.TOKEN_PATH.write_text(json.dumps(saved))


@pytest.fixture
def write_login(monkeypatch):
    """A saved login granted the write scopes; get_google_services hands out sentinels."""
    _save_token(WRITE)
    monkeypatch.setattr(google_login, "get_google_services", lambda *a, **k: ("DRIVE", "DOCS"))
    monkeypatch.setattr(google_login.webbrowser, "open", lambda *a, **k: pytest.fail("browser opened"))


@pytest.fixture(autouse=True)
def no_diff_file(monkeypatch):
    """generate_diff would write into the repo's change_logs/ -- never in tests."""
    monkeypatch.setattr("resume_agent.utils.diff.generate_diff_markdown", lambda *a, **k: "diff-path.md")


def _draft_id(draft: str) -> str:
    return re.search(r"draft_id: (\w+)", draft).group(1)


def _app_count() -> int:
    from resume_agent.tracking import application_tracker

    conn = application_tracker.get_db_connection()
    try:
        return conn.execute("SELECT count(*) FROM applications").fetchone()[0]
    except Exception:  # table is created on first use
        return 0
    finally:
        conn.close()


# ------------------------------------------------------------------ tailor_draft


def test_draft_shows_the_actual_tailored_text_after_a_real_run(me):
    run_id = _complete(_role(me))
    out = mcp_discovery.tailor_draft(run_id)
    assert HUMANIZED_RESUME_TEXT.strip() in out
    assert "Staff Backend Engineer at Acme Corp" in out
    assert "ATS score:" in out and "validation:" in out
    assert f"tailor_publish(run_id='{run_id}'" in out
    assert "/tailor/run/" not in out
    assert "published: no" in out


def test_draft_pages_join_to_the_full_text_for_a_long_draft(me, monkeypatch):
    long_text = "\n".join(
        f"- Led workstream {chr(65 + i % 26)}{chr(65 + i // 26 % 26)} building Python services on Kafka and AWS"
        for i in range(400)
    )
    run_id = _complete(_role(me), {"resume.humanize": long_text})
    stored = resumable.get_run(run_id)["context"]["fields"]["tailored_resume"]
    monkeypatch.setattr(mcp_discovery, "TOKEN_CAP", 1500)

    pages, offset = [], 0
    while True:
        out = mcp_discovery.tailor_draft(run_id, offset=offset)
        body = out.split("---\n", 1)[1].rsplit("\n--- end of page ---", 1)[0]
        pages.append(body)
        more = re.search(r"offset=(\d+)\)", out)
        if "more line(s)" not in out:
            break
        offset = int(more.group(1))
    assert len(pages) > 2
    assert "\n".join(pages) == stored


def test_draft_surfaces_validation_issues_and_unverified_numbers(me):
    run_id = _complete(_role(me))
    row = resumable.get_run(run_id)
    validation = row["context"]["fields"]["validation"]
    validation["is_valid"] = False
    validation["issues"] = [
        {"severity": "error", "category": "content", "message": "Invented employer", "suggestion": "Remove it"},
        {"severity": "warning", "category": "format", "message": "Too long"},
    ]
    validation["metric_provenance"] = {"flagged": ["99.9% uptime"]}
    user_store.update_pipeline_run(run_id, context=row["context"])

    out = mcp_discovery.tailor_draft(run_id)
    assert "NOT valid" in out
    assert "ERROR [content] Invented employer" in out and "Remove it" in out
    assert "warning [format] Too long" in out
    assert "UNVERIFIED NUMBERS" in out and "99.9% uptime" in out


def test_draft_refusals(me, monkeypatch):
    their_run = _complete_as_other()
    assert mcp_discovery.tailor_draft(their_run).startswith("No tailor run")
    assert mcp_discovery.tailor_draft("nope").startswith("No tailor run")

    started = mcp_discovery.tailor_start(_role(me, 2))
    unfinished = re.search(r"run_id: (\S+)", started).group(1)
    assert "not finished" in mcp_discovery.tailor_draft(unfinished)

    preview = mcp_discovery.tailor_dry_run(_role(me, 3))
    preview_id = re.search(r"run_id: (\S+)", preview).group(1)
    assert "preview" in mcp_discovery.tailor_draft(preview_id)


# ------------------------------------------------------------------ tailor_publish


class _SpyLLM:
    def __init__(self):
        self.calls = []

    def __bool__(self):
        return False

    def __getattr__(self, name):
        def _call(*a, **k):
            self.calls.append(name)
        return _call


def test_publish_writes_exactly_the_tailored_text_to_the_copy(me, monkeypatch, write_login, no_diff_file):
    google = FakeGoogle(monkeypatch)
    run_id = _complete(_role(me))
    spy = _SpyLLM()  # installed after tailoring: only publish is under test
    monkeypatch.setattr(mcp_discovery, "_prepare_only_llm", lambda: spy)
    draft = mcp_discovery.tailor_draft(run_id)
    tailored = resumable.get_run(run_id)["context"]["fields"]["tailored_resume"]

    out = mcp_discovery.tailor_publish(run_id, _draft_id(draft))

    assert "https://docs.google.com/document/d/COPY1" in out
    assert google.writes == {"COPY1": tailored}  # the copy, and only the copy
    assert "SOURCEDOC" not in [c[1] for c in google.calls if c[0] == "write"]
    assert ("copy", "SOURCEDOC", "SUBFOLDER") in google.calls
    assert not spy.calls, f"model called during publish: {spy.calls}"
    stored = resumable.get_run(run_id)["context"]["fields"]
    assert stored["tailored_doc_id"] == "COPY1"
    assert stored["doc_url"] == "https://docs.google.com/document/d/COPY1"
    assert stored["diff_path"] == "diff-path.md"
    assert "published: https://docs.google.com/document/d/COPY1" in mcp_discovery.tailor_draft(run_id)


def test_publish_refuses_a_wrong_draft_id_with_zero_google_calls(me, monkeypatch, write_login):
    google = FakeGoogle(monkeypatch)
    run_id = _complete(_role(me))
    out = mcp_discovery.tailor_publish(run_id, "deadbeef0000")
    assert "does not match" in out
    assert google.calls == []
    assert resumable.get_run(run_id)["context"]["fields"]["doc_url"] is None


def test_publish_refusals_make_no_google_calls(me, monkeypatch, write_login):
    google = FakeGoogle(monkeypatch)
    their_run = _complete_as_other()
    their_draft = _draft_id_for(their_run)
    assert mcp_discovery.tailor_publish(their_run, their_draft).startswith("No tailor run")

    unfinished = re.search(r"run_id: (\S+)", mcp_discovery.tailor_start(_role(me, 2))).group(1)
    assert "not finished" in mcp_discovery.tailor_publish(unfinished, "x")

    preview = re.search(r"run_id: (\S+)", mcp_discovery.tailor_dry_run(_role(me, 3))).group(1)
    assert "preview" in mcp_discovery.tailor_publish(preview, "x")
    assert google.calls == []


def _draft_id_for(run_id: str) -> str:
    return mcp_discovery._draft_id(resumable.get_run(run_id)["context"]["fields"]["tailored_resume"])


def test_second_publish_makes_no_second_doc(me, monkeypatch, write_login, no_diff_file):
    google = FakeGoogle(monkeypatch)
    run_id = _complete(_role(me))
    did = _draft_id_for(run_id)
    first = mcp_discovery.tailor_publish(run_id, did)
    calls_after_first = len(google.calls)
    second = mcp_discovery.tailor_publish(run_id, did)
    assert "Already published" in second and "COPY1" in second
    assert google.copies == 1 and len(google.calls) == calls_after_first
    assert "COPY1" in first


def test_a_failure_after_the_doc_exists_does_not_lose_the_url(me, monkeypatch, write_login, no_diff_file):
    google = FakeGoogle(monkeypatch)
    run_id = _complete(_role(me))
    did = _draft_id_for(run_id)

    from resume_agent.tracking import application_tracker

    real_track = application_tracker.add_or_update_application

    def boom(*a, **k):
        raise RuntimeError("tracker exploded")

    monkeypatch.setattr(application_tracker, "add_or_update_application", boom)
    monkeypatch.setattr("resume_agent.utils.diff.generate_diff_markdown", boom)
    out = mcp_discovery.tailor_publish(run_id, did, mark_applied=True)

    assert "COPY1" in out and "NOT recorded as applied" in out and "tracker exploded" in out
    assert resumable.get_run(run_id)["context"]["fields"]["doc_url"].endswith("/COPY1")
    # Retrying never creates a second doc; once the tracker works it records only the application.
    monkeypatch.setattr(application_tracker, "add_or_update_application", real_track)
    retry = mcp_discovery.tailor_publish(run_id, did, mark_applied=True)
    assert "Recorded as applied" in retry
    assert google.copies == 1


def test_a_failed_write_reports_the_google_error_and_records_no_doc(me, monkeypatch, write_login):
    google = FakeGoogle(monkeypatch)
    google.fail_write = True
    run_id = _complete(_role(me))
    out = mcp_discovery.tailor_publish(run_id, _draft_id_for(run_id))
    assert "Publishing failed" in out and "403" in out and "Traceback" not in out
    assert resumable.get_run(run_id)["context"]["fields"]["doc_url"] is None


@pytest.mark.parametrize(
    "missing, code_text",
    [("GOOGLE_FOLDER_ID", "GOOGLE_FOLDER_ID"), ("RESUME_DOC_ID", "RESUME_DOC_ID")],
)
def test_missing_configuration_is_a_readable_message(me, monkeypatch, write_login, missing, code_text):
    from resume_agent import config

    FakeGoogle(monkeypatch)
    monkeypatch.setattr(config, missing, None)
    run_id = _complete(_role(me))
    out = mcp_discovery.tailor_publish(run_id, _draft_id_for(run_id))
    assert code_text in out and "Traceback" not in out


def test_mark_applied_false_leaves_the_tracker_empty_and_true_adds_one_row(me, monkeypatch, write_login, no_diff_file):
    FakeGoogle(monkeypatch)
    run_id = _complete(_role(me))
    did = _draft_id_for(run_id)

    out = mcp_discovery.tailor_publish(run_id, did)
    assert _app_count() == 0 and "Not marked as applied" in out

    out = mcp_discovery.tailor_publish(run_id, did, mark_applied=True)
    assert "Recorded as applied" in out
    assert _app_count() == 1
    from resume_agent.tracking import application_tracker

    conn = application_tracker.get_db_connection()
    assert conn.execute("SELECT status FROM applications").fetchone()["status"] == "applied"
    conn.close()
    # asking again neither duplicates the row nor the doc
    mcp_discovery.tailor_publish(run_id, did, mark_applied=True)
    assert _app_count() == 1


def test_read_only_login_is_refused_and_no_browser_opens(me, monkeypatch, no_diff_file):
    google = FakeGoogle(monkeypatch)
    _save_token(READ)
    monkeypatch.setattr(google_login.webbrowser, "open", lambda *a, **k: pytest.fail("browser opened"))
    run_id = _complete(_role(me))
    monkeypatch.setattr(
        google_login, "get_google_services", lambda *a, **k: pytest.fail("services requested without write access")
    )
    out = mcp_discovery.tailor_publish(run_id, _draft_id_for(run_id))
    assert "google_sign_in(allow_publish=True)" in out and "ask the user" in out
    assert google.calls == []


def test_no_saved_login_at_all_is_refused_the_same_way(me, monkeypatch):
    google = FakeGoogle(monkeypatch)
    monkeypatch.setattr(google_login.webbrowser, "open", lambda *a, **k: pytest.fail("browser opened"))
    run_id = _complete(_role(me))
    out = mcp_discovery.tailor_publish(run_id, _draft_id_for(run_id))
    assert "allow_publish=True" in out and google.calls == []


def test_save_to_google_never_writes_to_the_original_resume_doc():
    """Real helpers over a recording fake of the Drive/Docs clients."""
    from resume_agent.pipelines import steps
    from resume_agent.pipelines.context import TailorContext

    class _Exec:
        def __init__(self, value):
            self.value = value

        def execute(self):
            return self.value

    class Drive:
        def __init__(self):
            self.calls = []

        def files(self):
            return self

        def get(self, **kw):
            self.calls.append(("get", kw["fileId"]))
            return _Exec({"id": kw["fileId"], "mimeType": "application/vnd.google-apps.document"})

        def list(self, **kw):
            self.calls.append(("list",))
            return _Exec({"files": []})

        def create(self, **kw):
            self.calls.append(("create",))
            return _Exec({"id": "SUBFOLDER"})

        def copy(self, **kw):
            self.calls.append(("copy", kw["fileId"]))
            return _Exec({"id": "THE_COPY"})

    class Docs:
        def __init__(self):
            self.touched = []

        def documents(self):
            return self

        def get(self, documentId):
            self.touched.append(("get", documentId))
            return _Exec({"body": {"content": [{"endIndex": 12}]}})

        def batchUpdate(self, documentId, body):
            self.touched.append(("batchUpdate", documentId))
            return _Exec({})

    drive, docs = Drive(), Docs()
    context = TailorContext(
        request=TailorRequest(jd_text="jd", company="Acme", job_title="Eng", resume_doc_id="ORIGINAL", save_folder_id="BASE"),
        services=PipelineServices(llm_service=None, google_services=(drive, docs)),
        tailored_resume="# Name\n- a bullet",
    )
    result = steps.save_to_google(context)

    assert result["tailored_doc_id"] == "THE_COPY"
    assert ("copy", "ORIGINAL") in drive.calls
    assert docs.touched and all(doc_id == "THE_COPY" for _, doc_id in docs.touched)
    assert any(kind == "batchUpdate" for kind, _ in docs.touched)
