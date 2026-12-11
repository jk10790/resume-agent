"""The machine-wide memory.json must never reach a tailoring prompt or count as verified.

Only the run's own user's confirmed records may. Driven through the real MCP tools.
"""

from __future__ import annotations

import json
import re

import pytest

from resume_agent.agent import mcp_discovery
from resume_agent.services.discover_roles_service import DiscoverRolesService
from resume_agent.storage import memory, resume_store, user_store
from resume_agent.storage.cache_store import get_cache_store
from resume_agent.validation import rules
from tests.test_northstar_e2e import JD_TEXT, RESUME_TEXT, FakeATSProvider, _text_for

JUNK = "ZQJUNK-claims ten years leading a team of 87 engineers"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    get_cache_store().clear_all()
    resume_store.save_resume(RESUME_TEXT, "fixture")
    with open(memory.MEMORY_FILE, "w") as f:  # conftest's temp file, not the real one
        json.dump({"python_experience": JUNK, "metrics_details": "Cut costs by 87%", "user_answers": {"a": "Saved 9999 hours"}}, f)
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: DiscoverRolesService(provider=FakeATSProvider([]), llm_service=mcp_discovery._prepare_only_llm()),
    )


def _user(sub):
    return user_store.upsert_google_user(google_sub=sub, email=f"{sub}@example.com", name=sub, picture_url=None)["id"]


def _metric(user_id, raw, normalized, line):
    user_store.replace_user_metric_records(
        user_id, [{"raw": raw, "normalized": normalized, "line": line, "category": "count"}], state="confirmed"
    )


def _all_prompts(monkeypatch, user_id) -> str:
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user_id)
    role = user_store.save_or_merge_discovered_role_for_user(
        user_id,
        {
            "canonical_url": f"https://boards.example.com/iso/{user_id}",
            "source_urls": [f"https://boards.example.com/iso/{user_id}"],
            "source_domain": "boards.example.com",
            "company": "Acme Corp",
            "job_title": "Staff Backend Engineer",
            "raw_text": JD_TEXT,
        },
    )["id"]
    seen, response, tasks = [], mcp_discovery.tailor_start(role), []
    for _ in range(12):
        seen.append(response)
        if not response.startswith("task:"):
            break
        task = re.search(r"task: (\S+)", response).group(1)
        tasks.append(task)
        response = mcp_discovery.tailor_record(
            re.search(r"run_id: (\S+)", response).group(1),
            re.search(r"prepare_token: (\S+)", response).group(1),
            _text_for(task),
        )
    assert any(t.startswith("tailor.") for t in tasks), tasks  # the tailoring prompt really was rendered
    return "\n".join(seen)


def test_memory_file_strings_never_appear_in_a_tailor_prompt(monkeypatch):
    prompts = _all_prompts(monkeypatch, _user("iso-a"))
    for needle in ("ZQJUNK", "python experience", "87%", "9999 hours"):
        assert needle not in prompts, needle


def test_memory_file_numbers_are_flagged_as_unverified():
    tailored = "# Jane\n- Cut costs by 87% and saved 9999 hours"
    for records in (None, []):  # no user bound / a user with nothing confirmed
        _issues, provenance = rules.check_metric_provenance(RESUME_TEXT, tailored, verified_metric_records=records)
        assert "87%" in provenance["flagged"], records


def test_a_users_own_confirmed_metrics_reach_their_prompt_and_nobody_elses_do(monkeypatch):
    other = _user("iso-other")
    _metric(other, "61", "count:61", "Reduced p99 latency for 61 services (OTHERPERSONFACT)")
    mine = _user("iso-mine")
    _metric(mine, "4321", "count:4321", "Handled 4321 requests per second (MYFACT)")
    prompts = _all_prompts(monkeypatch, mine)
    assert "MYFACT" in prompts
    assert "OTHERPERSONFACT" not in prompts and "61 services" not in prompts
