"""The northstar-jobs MCP server needs no Google: a locally saved resume feeds fit and tailor.

Everything goes through the real tool functions (`resume_save`, `resume_show`,
`fit_prepare`/`fit_record`, `tailor_start`/`tailor_record`, ...) over a real
(temp) database and a temp resume dir.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from resume_agent.agent import mcp_discovery
from resume_agent.config import settings
from resume_agent.pipelines import resumable
from resume_agent.services.discover_roles_service import DiscoverRolesService
from resume_agent.services.resume_source import resume_source_cache_key
from resume_agent.storage import resume_store, user_store
from resume_agent.storage.cache_store import get_cache_store
from tests.test_northstar_e2e import JD_TEXT, RESUME_TEXT, FakeATSProvider, _text_for
from tests.test_resume_store import make_docx, make_pdf, para

MARKER = "ZQXMARKER-4417"
PAD = "\n" + "Filler experience line.\n" * 10


@pytest.fixture(autouse=True)
def _no_google_settings(monkeypatch):
    # No Google configuration at all: the MCP must not care.
    for name in ("resume_doc_id", "google_folder_id", "google_oauth_client_id", "google_oauth_client_secret"):
        monkeypatch.setattr(settings, name, None)
    get_cache_store().clear_all()


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: DiscoverRolesService(provider=FakeATSProvider([]), llm_service=mcp_discovery._prepare_only_llm()),
    )


def _role(user_id: int, n: int = 1) -> int:
    return user_store.save_or_merge_discovered_role_for_user(
        user_id,
        {
            "canonical_url": f"https://boards.example.com/resume/{n}",
            "source_urls": [f"https://boards.example.com/resume/{n}"],
            "source_domain": "boards.example.com",
            "company": "Acme Corp",
            "job_title": "Staff Backend Engineer",
            "raw_text": JD_TEXT,
        },
    )["id"]


def _field(response: str, name: str) -> str:
    return re.search(rf"{name}: (\S+)", response).group(1)


def _fit_to_the_end(role_id: int, first: str, seen: list[str]) -> str:
    response = first
    for _ in range(8):
        seen.append(response)
        if response.startswith("fit recorded"):
            return response
        response = mcp_discovery.fit_record(
            role_id, _field(response, "run_id"), _field(response, "prepare_token"), _text_for(_field(response, "task"))
        )
    raise AssertionError(response[:300])


# ------------------------------------------------------------------ resume_save / resume_show


def test_resume_save_from_text_reports_source_size_and_first_lines():
    body = "\n".join(f"line {i}" for i in range(40))
    out = mcp_discovery.resume_save(text=body, source="https://docs.google.com/document/d/abc")
    assert "https://docs.google.com/document/d/abc" in out
    assert f"{len(body)} characters" in out and "40 lines" in out
    assert "line 14" in out and "line 15" not in out and "25 more lines" in out
    assert resume_store.load_resume().text == body


def test_resume_save_requires_exactly_one_of_file_path_and_text(tmp_path):
    f = tmp_path / "r.txt"
    f.write_text("hello")
    assert mcp_discovery.resume_save() == "Pass exactly one of file_path or text."
    assert mcp_discovery.resume_save(file_path=str(f), text="x") == "Pass exactly one of file_path or text."
    assert resume_store.load_resume() is None


@pytest.mark.parametrize("kind", ["txt", "md", "docx", "pdf"])
def test_resume_save_reads_each_file_type(tmp_path, kind):
    if kind == "docx":
        f = make_docx(tmp_path / "me.docx", para("Jane Doe") + para("Built it", bullet=True) + para("Filler experience line.") * 10)
    elif kind == "pdf":
        f = make_pdf(tmp_path / "me.pdf", ["Jane Doe", "Built it"] + ["Filler experience line."] * 10)
    else:
        f = tmp_path / f"me.{kind}"
        f.write_text("Jane Doe\n- Built it" + PAD)
    out = mcp_discovery.resume_save(file_path=str(f))
    assert out.startswith(f"Saved resume from file: me.{kind}") and "Jane Doe" in out
    assert "Built it" in resume_store.load_resume().text


def test_resume_save_errors_are_one_line_and_save_nothing(tmp_path):
    bad = tmp_path / "r.rtf"
    bad.write_text("x")
    for out in (
        mcp_discovery.resume_save(file_path=str(bad)),
        mcp_discovery.resume_save(file_path=str(tmp_path / "gone.pdf")),
        mcp_discovery.resume_save(file_path=str(make_pdf(tmp_path / "scan.pdf", []))),
    ):
        assert out.startswith("Not saved: ") and "\n" not in out
    assert resume_store.load_resume() is None


def test_resume_show_reports_nothing_saved_then_the_text():
    assert "No resume saved" in mcp_discovery.resume_show() and "resume_save" in mcp_discovery.resume_show()
    mcp_discovery.resume_save(text="Jane Doe\nEngineer" + PAD, source="pasted")
    out = mcp_discovery.resume_show()
    assert "source pasted" in out and "saved 20" in out and "Jane Doe\nEngineer" in out


def test_resume_show_paginates_a_long_resume(monkeypatch):
    lines = [f"- Led workstream {i} building Python services on Kafka and AWS" for i in range(400)]
    mcp_discovery.resume_save(text="\n".join(lines))
    monkeypatch.setattr(mcp_discovery, "TOKEN_CAP", 1500)
    got, offset = [], 0
    while True:
        out = mcp_discovery.resume_show(offset=offset)
        got.append(out.split("---\n", 1)[1].split("\n\n", 1)[0] if "more line(s)" in out else out.split("---\n", 1)[1])
        more = re.search(r"resume_show\(offset=(\d+)\)", out)
        if not more:
            break
        offset = int(more.group(1))
    assert len(got) > 2
    assert "\n".join(got) == "\n".join(lines)
    assert "past the end" in mcp_discovery.resume_show(offset=10_000)


def test_docstrings_tell_claude_the_three_ways_and_to_resave():
    doc = mcp_discovery.resume_save.__doc__
    assert "file_path" in doc and "pasted text" in doc and "Google Drive" in doc and "source" in doc
    assert "call this again" in doc
    assert "resume_save" in mcp_discovery.resume_show.__doc__
    assert "resume_save" in mcp_discovery._NO_RESUME and "Google Drive connector" in mcp_discovery._NO_RESUME


def test_the_resume_text_is_never_logged(capsys, caplog, tmp_path, service):
    caplog.set_level(0)
    f = tmp_path / "r.txt"
    f.write_text(f"Jane {MARKER}\nEngineer" + PAD)
    mcp_discovery.resume_save(file_path=str(f))
    user_id = mcp_discovery.resolve_user_id()
    role_id = _role(user_id)
    response = mcp_discovery.fit_prepare(role_id)
    assert response.startswith("task:") or "task:" in response
    mcp_discovery.resume_save(text=f"Jane {MARKER} again" + PAD)
    seen = capsys.readouterr()
    assert MARKER not in seen.out + seen.err + caplog.text


# ------------------------------------------------------------------ fit / tailor over the saved text


def test_fit_and_tailor_refuse_without_a_saved_resume_naming_the_way_in(service):
    user_id = mcp_discovery.resolve_user_id()
    role_id = _role(user_id)
    for out in (
        mcp_discovery.fit_prepare(role_id),
        mcp_discovery.tailor_start(role_id),
        mcp_discovery.tailor_dry_run(role_id),
    ):
        assert "resume_save" in out and "file_path" in out and "text" in out and "Google Drive connector" in out
        assert "\n" not in out


def test_fit_runs_on_the_saved_text_with_no_google_and_the_doc_id_setting_is_ignored(service, monkeypatch):
    monkeypatch.setattr(settings, "resume_doc_id", "SOME-GOOGLE-DOC")  # must not matter
    mcp_discovery.resume_save(text=RESUME_TEXT)
    user_id = mcp_discovery.resolve_user_id()
    role_id = _role(user_id)
    seen: list[str] = []
    final = _fit_to_the_end(role_id, mcp_discovery.fit_prepare(role_id), seen)
    assert final.startswith("fit recorded")
    run_id = _field(seen[0], "run_id")
    request = resumable.get_run(run_id)["context"]["request"]
    assert request["resume_text"] == resume_store.load_resume().text
    assert request["resume_doc_id"] is None
    assert resumable.get_run(run_id)["context"]["fields"]["resume_source_cache_key"] is None


def test_the_run_keeps_its_own_resume_when_the_saved_one_changes_mid_run_fit(service):
    mcp_discovery.resume_save(text=RESUME_TEXT + f"\nOLD {MARKER}")
    old = resume_store.load_resume().text
    user_id = mcp_discovery.resolve_user_id()
    role_id = _role(user_id)
    first = mcp_discovery.fit_prepare(role_id)
    mcp_discovery.resume_save(text="Somebody Else\nNEWRESUME-9921" + PAD)  # edited mid-run
    seen: list[str] = []
    _fit_to_the_end(role_id, first, seen)
    run = resumable.get_run(_field(first, "run_id"))
    assert run["context"]["request"]["resume_text"] == old
    assert run["context"]["fields"]["resume_text"] == old
    assert not any("NEWRESUME-9921" in r for r in seen)
    assert any(f"OLD {MARKER}" in r for r in seen)  # the old text reached a prompt


def test_the_run_keeps_its_own_resume_when_the_saved_one_changes_mid_run_tailor(service):
    mcp_discovery.resume_save(text=RESUME_TEXT + f"\nOLD {MARKER}")
    old = resume_store.load_resume().text
    user_id = mcp_discovery.resolve_user_id()
    role_id = _role(user_id)
    response = mcp_discovery.tailor_start(role_id)
    run_id = _field(response, "run_id")
    mcp_discovery.resume_save(text="Somebody Else\nNEWRESUME-9921" + PAD)
    for _ in range(12):
        if "finished" in response and response.startswith("tailor run"):
            break
        response = mcp_discovery.tailor_record(
            run_id, _field(response, "prepare_token"), _text_for(_field(response, "task"))
        )
    context = resumable.get_run(run_id)["context"]
    assert context["request"]["resume_text"] == old
    assert context["fields"]["resume_text"] == old and context["fields"]["original_resume_text"] == old


def test_tailor_dry_run_uses_the_saved_text_too(service):
    mcp_discovery.resume_save(text=RESUME_TEXT)
    role_id = _role(mcp_discovery.resolve_user_id())
    out = mcp_discovery.tailor_dry_run(role_id)
    run = resumable.get_run(_field(out, "run_id"))
    assert run["context"]["request"]["resume_text"] == resume_store.load_resume().text
    assert run["context"]["request"]["resume_doc_id"] is None


def test_without_google_the_cache_key_is_none_so_parsing_keys_on_the_text():
    assert resume_source_cache_key(None, None) is None
    assert resume_source_cache_key(None, "ANY-DOC") is None
    from resume_agent.utils.agent_cache import get_agent_cache

    cache = get_agent_cache()
    cache.set_parsed_resume("text A", {"name": "A"}, source_cache_key=None)
    assert cache.get_parsed_resume("text A", source_cache_key=None) == {"name": "A"}
    assert cache.get_parsed_resume("text B", source_cache_key=None) is None


def test_start_role_fit_without_resume_text_keeps_the_web_behaviour(monkeypatch):
    """Web callers pass no resume_text: the request still carries the doc id as before."""
    seen = {}

    def fake_start_fit(request, services, user_id=None):
        seen["request"] = request
        return resumable.Finished(run_id="r", context=type("C", (), {"evaluation": None})())

    user = user_store.upsert_google_user(google_sub="web-1", email="w@example.com", name="W", picture_url=None)
    role_id = _role(user["id"])
    monkeypatch.setattr(resumable, "start_fit", fake_start_fit)
    monkeypatch.setattr(DiscoverRolesService, "_persist_role_fit_result", lambda *a, **k: {"role": {}, "evaluation": {}})
    service_ = DiscoverRolesService(provider=FakeATSProvider([]), llm_service=None)
    service_.start_role_fit(user["id"], role_id, resume_doc_id="DOC123")
    assert seen["request"].resume_doc_id == "DOC123" and seen["request"].resume_text is None


# ------------------------------------------------------------------ fresh install


def test_fresh_install_works_end_to_end_with_no_google_settings(service):
    assert user_store.get_db_connection().execute("SELECT count(*) FROM users").fetchone()[0] == 0
    status = mcp_discovery.discover_status()
    assert status and "User not resolved" not in status
    assert mcp_discovery.resume_save(text=RESUME_TEXT).startswith("Saved resume")
    user_id = mcp_discovery.resolve_user_id()
    assert user_store.get_user_by_id(user_id)["google_sub"] is None
    role_id = _role(user_id)
    out = mcp_discovery.fit_prepare(role_id)
    assert "task: resume.parse" in out and "run_id:" in out
    assert user_store.get_db_connection().execute("SELECT count(*) FROM users").fetchone()[0] == 1


# ------------------------------------------------------------------ removed surface, imports


def test_google_tools_are_gone_from_the_server():
    for name in ("google_sign_in", "tailor_publish", "_google_services", "_persist_publish", "_publish_error_message", "_PUBLISH_NEEDS_WRITE", "google_login"):
        assert not hasattr(mcp_discovery, name), name
    assert not (Path(mcp_discovery.__file__).parent / "google_login.py").exists()
    registered = {t.name for t in mcp_discovery.mcp._tool_manager.list_tools()}
    assert {"resume_save", "resume_show", "tailor_draft"} <= registered
    assert not {"google_sign_in", "tailor_publish"} & registered


def test_importing_the_server_never_imports_google_oauth_modules():
    code = (
        "import sys, resume_agent.agent.mcp_discovery as m\n"
        "bad = [k for k in sys.modules if k.startswith(('google_auth_oauthlib', 'requests_oauthlib', 'oauthlib'))\n"
        "       or k in ('resume_agent.storage.google_oauth', 'resume_agent.agent.google_login')]\n"
        "print('BAD', bad)\n"
    )
    root = Path(__file__).resolve().parent.parent
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-800:]
    assert "BAD []" in done.stdout, done.stdout


def test_resume_save_refuses_a_tiny_text_and_keeps_the_saved_resume():
    mcp_discovery.resume_save(text=RESUME_TEXT)
    saved = resume_store.load_resume().text
    out = mcp_discovery.resume_save(text="hi")
    assert out.startswith("Not saved: ") and "200" in out
    assert resume_store.load_resume().text == saved
