"""WP2: the northstar-jobs MCP server's new and extended tool surface.

Scope: everything added in this pass on top of the eight tests
`tests/test_mcp_discovery.py` already pins (those keep passing unchanged --
`mcp_discovery._render`/`_role_line` are now re-exports of
`tool_rendering.render_role_list`/`role_line`, not reimplementations, so
their behaviour on a small list is untouched).

What each group of tests is actually pinning, per the plan's own caution
that a passing test can still exercise nothing: every assertion below either
(a) proves a mechanism fired (a stub that raises if the wrong thing is
called, e.g. "no model call" for compare_roles, "no save" for a
guardrail-blocked ingest), or (b) proves a second page holds content the
first page omitted, not merely that a response stayed under the token cap.
"""

from __future__ import annotations

import json
import re

import pytest

from resume_agent.agent import mcp_discovery, tool_rendering
from resume_agent.config import settings
from resume_agent.llm.session_executor import CompletionInvalid, PreparedTask
from resume_agent.pipelines import resumable
from resume_agent.services.brief_service import BriefService
from resume_agent.services.discovery.company_resolver import ResolutionAttempt, ResolutionResult
from resume_agent.services.discovery.ats_provider import blocking_body_matches
from resume_agent.services.discovery.job_api_provider import (
    PostingFetchBlocked,
    normalize_indeed_job,
    parse_indeed_markdown,
)
from resume_agent.services.discovery.source_catalog import BodyGuardrails
from resume_agent.storage import user_store as user_store_module


# ---------------------------------------------------------------------------
# Shared fixtures / fakes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fixed_user(monkeypatch):
    """Every tool starts by resolving a user; none of these tests care how."""
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: 4242)
    return 4242


class _StubService:
    """A DiscoverRolesService stand-in that only answers what a test wires up.

    Any method not passed in `overrides` raises if called -- this is the
    "assert which mechanism fired" discipline: a test wiring `get_role_detail`
    but not `search_roles` fails loudly if the tool under test unexpectedly
    reaches for `search_roles`, rather than silently returning a Mock.
    """

    def __init__(self, *, provider=None, **overrides):
        self.provider = provider
        self._overrides = overrides
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name):
        if name not in self._overrides:
            raise AssertionError(f"DiscoverRolesService.{name} unexpectedly called")
        value = self._overrides[name]

        def _call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return value(*args, **kwargs) if callable(value) else value

        return _call


class _StubBriefService:
    def __init__(self, active=None, versions=None):
        self._active = active
        self._versions = versions or []
        self.calls: list[tuple[str, tuple, dict]] = []

    def get_active_brief(self, user_id):
        self.calls.append(("get_active_brief", (user_id,), {}))
        return self._active

    def list_brief_versions(self, user_id):
        return self._versions

    def save_new_version(self, user_id, body_yaml):
        self.calls.append(("save_new_version", (user_id, body_yaml), {}))
        return {"version": 1, "body_yaml": body_yaml, "accepted_at": None}

    def accept_version(self, user_id, version):
        self.calls.append(("accept_version", (user_id, version), {}))
        return {"version": version, "accepted_at": "2026-01-01T00:00:00Z"}


class _RaisingLLMService:
    """`get_llm_service()` stand-in that fails the test if anything calls into it.

    Used to assert "no model call" mechanically (compare_roles), not just
    by eyeballing the output shape.
    """

    def prepare_task(self, *args, **kwargs):
        raise AssertionError("a model-facing prepare_task call was made where none should happen")

    def run_task(self, *args, **kwargs):
        raise AssertionError("a model-facing run_task call was made where none should happen")


def _next_offset(rendered: str, marker: str = "offset=") -> int:
    match = re.search(re.escape(marker) + r"(\d+)", rendered)
    assert match, f"no {marker}<digits> found in: {rendered[-200:]!r}"
    return int(match.group(1))


def _extract_int(rendered: str, pattern: str) -> int:
    match = re.search(pattern, rendered)
    assert match, f"pattern {pattern!r} not found in: {rendered!r}"
    return int(match.group(1))


def _brief_user(sub: str) -> dict:
    return user_store_module.upsert_google_user(google_sub=sub, email=f"{sub}@example.com", name="Brief Loop User", picture_url=None)


def _role(role_id: int, **overrides) -> dict:
    base = {
        "id": role_id,
        "company": f"Company{role_id}",
        "job_title": "Staff Backend Engineer",
        "remote_mode": "remote",
        "posted_label": "3 days ago",
        "compensation": None,
        "location": "United States",
        "possible_blockers": [],
        "raw_text": "We build distributed systems.",
        "inbox_state": "discovered",
        "rank_score": 10.0,
        "fit_score": None,
        "fit_should_apply": None,
        "triage_verdict": None,
        "triage_reason": None,
        "freshness_json": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# tool_rendering.py -- pure, tested directly, synthetic 5,000-role catalog
# ---------------------------------------------------------------------------


def test_render_role_list_stays_under_the_token_cap_for_5000_roles():
    roles = [_role(i, possible_blockers=[f"blocker-{i}"]) for i in range(5000)]
    rendered = tool_rendering.render_role_list(roles, "active roles")
    assert tool_rendering.estimate_tokens(rendered) <= tool_rendering.TOKEN_CAP
    assert "call again with offset=" in rendered


def test_render_role_list_second_page_holds_what_the_first_omitted():
    # Oversized blockers on every role force pagination well before 5000 roles
    # render in one page -- this is the point: prove page 2 has DIFFERENT
    # roles from page 1, not merely that each page individually fits.
    roles = [_role(i, possible_blockers=["x" * 400]) for i in range(5000)]

    page1 = tool_rendering.render_role_list(roles, "active roles")
    assert "call again with offset=" in page1
    offset = _next_offset(page1)
    assert 0 < offset < 5000

    page2 = tool_rendering.render_role_list(roles, "active roles", offset=offset)

    page1_ids = {f"[{i}]" for i in range(5000) if f"[{i}]" in page1}
    page2_ids = {f"[{i}]" for i in range(5000) if f"[{i}]" in page2}
    assert page1_ids, "page 1 rendered no roles at all"
    assert page2_ids, "page 2 rendered no roles at all"
    assert page1_ids.isdisjoint(page2_ids), "page 2 repeated roles page 1 already showed"
    # And together they must not have silently dropped anything mid-list --
    # every id up to the point where paging stops must appear on exactly one page.
    assert page1_ids | page2_ids >= {f"[{i}]" for i in range(offset)}


def test_paginate_text_blocks_first_oversized_block_is_still_included():
    blocks = ["y" * (tool_rendering.TOKEN_CAP * 8), "short"]
    joined, next_offset, has_more = tool_rendering.paginate_text_blocks(blocks, max_tokens=100)
    assert joined == blocks[0]
    assert next_offset == 1
    assert has_more is True


def test_render_role_detail_windows_a_huge_job_description_and_says_so():
    huge_text = "".join(f"paragraph {i} " for i in range(20_000))  # well over max_chars
    role = _role(1, raw_text=huge_text)

    page1 = tool_rendering.render_role_detail(role, max_chars=5000)
    assert "more characters not shown" in page1
    assert "text_offset=" in page1

    next_offset = _next_offset(page1, marker="text_offset=")
    page2 = tool_rendering.render_role_detail(role, max_chars=5000, text_offset=next_offset)

    window1 = huge_text[0:5000]
    window2 = huge_text[next_offset : next_offset + 5000]
    assert window1 in page1
    assert window2 in page2
    assert window1 != window2
    assert window2 not in page1  # page 2's content genuinely wasn't on page 1


def test_render_role_detail_full_text_when_short_has_no_pagination_note():
    role = _role(1, raw_text="short JD")
    rendered = tool_rendering.render_role_detail(role)
    assert "short JD" in rendered
    assert "more characters not shown" not in rendered


def test_compare_row_block_never_invents_a_verdict():
    block = tool_rendering.compare_row_block({"role_id": 1, "company": "Acme", "job_title": "Eng"})
    assert "not evaluated" in block
    assert "not triaged" in block


def test_compare_row_block_reports_recorded_fit_and_triage():
    block = tool_rendering.compare_row_block(
        {
            "role_id": 1,
            "company": "Acme",
            "job_title": "Eng",
            "fit": {"score": 8, "should_apply": True},
            "triage": {"verdict": "core", "reason": "Kafka is the whole job"},
        }
    )
    assert "8/10 (apply)" in block
    assert "core -- Kafka is the whole job" in block


def test_role_line_surfaces_fit_and_triage_without_the_job_description():
    role = _role(1, fit_score=7, triage_verdict="core", raw_text="x" * 5000)
    line = tool_rendering.role_line(role)
    assert "fit 7" in line
    assert "triage core" in line
    assert "xxxx" not in line


# ---------------------------------------------------------------------------
# discover_list -- second page differs from the first, at the tool level
# ---------------------------------------------------------------------------


def test_discover_list_pagination_offset_reaches_rows_past_the_first_page(monkeypatch):
    # Fix 3: `list_discovered_roles_for_user` gained a real SQL OFFSET, so
    # `discover_list` must actually thread its own `offset` argument through
    # to the store rather than merely re-slicing an already-fetched top-100
    # window. This stub honours `offset`/`limit` like the real store does
    # (unlike the old stub, which ignored both and returned the same 100
    # rows regardless) -- a fake universe of 250 roles, of which only a real
    # offset can ever reach role 150.
    universe = [_role(i) for i in range(250)]
    calls: list[tuple[int, int]] = []

    def _list_roles(user_id, inbox_state, search, limit, offset=0):
        calls.append((limit, offset))
        return universe[offset : offset + limit]

    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(list_roles=_list_roles))

    page1 = mcp_discovery.discover_list(limit=100, offset=0)
    page2 = mcp_discovery.discover_list(limit=100, offset=150)

    # Mechanism check: the store really was asked with offset=150, not just
    # re-rendered from a cached page-1 fetch.
    assert (100, 0) in calls
    assert (100, 150) in calls

    assert "[99]" in page1
    assert "[150]" not in page1  # page 1 genuinely stopped at row 99
    assert "[150]" in page2
    assert "[99]" not in page2  # page 2 genuinely starts at row 150, not row 0 again


def test_discover_list_full_page_suggests_the_next_offset(monkeypatch):
    # A page that comes back exactly `limit`-sized might not be the last one
    # -- discover_list should say so and name the offset that would check,
    # without asserting more roles definitely exist.
    roles = [_role(i) for i in range(40)]
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(list_roles=lambda *a, **k: roles))

    rendered = mcp_discovery.discover_list(limit=40, offset=0)

    assert "there may be more" in rendered
    assert "offset=40" in rendered


def test_discover_list_short_page_has_no_more_pages_note(monkeypatch):
    # Fewer roles than `limit` came back -- this is genuinely the end of the
    # inbox, so no "there may be more" note should appear.
    roles = [_role(i) for i in range(5)]
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(list_roles=lambda *a, **k: roles))

    rendered = mcp_discovery.discover_list(limit=40, offset=0)

    assert "there may be more" not in rendered


def test_discover_list_rebases_the_render_pagination_note_by_the_db_offset(monkeypatch):
    # When the fetched page ITSELF is too big to render in one response,
    # render_role_list's own "call again with offset=" note is local to that
    # page -- discover_list must rebase it by the DB-level offset it already
    # applied, or a caller following the note verbatim would jump to the
    # wrong row (or backwards) instead of genuinely continuing forward.
    roles = [_role(150 + i, possible_blockers=["x" * 2000]) for i in range(100)]
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(list_roles=lambda *a, offset=0, **k: roles),
    )

    rendered = mcp_discovery.discover_list(limit=100, offset=150)

    assert "call again with offset=" in rendered
    next_offset = _next_offset(rendered)
    assert next_offset > 150, "the note must be rebased forward by the DB offset, not left as a local index"


# ---------------------------------------------------------------------------
# compare_roles -- pure formatting, asserted with a model call that would fail
# ---------------------------------------------------------------------------


def test_compare_roles_never_calls_a_model(monkeypatch):
    roles = {
        1: _role(1, fit_score=8, fit_should_apply=True),
        2: _role(2, triage_verdict="adjacent", triage_reason="mentions it once"),
        3: _role(3),  # neither fit nor triage recorded
    }
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(get_role_detail=lambda user_id, role_id: roles.get(role_id)),
    )
    # If compare_roles reaches for a model anywhere, this raises and fails the test.
    monkeypatch.setattr(mcp_discovery, "get_llm_service", lambda: (_ for _ in ()).throw(
        AssertionError("compare_roles must never construct an LLM service")
    ))

    rendered = mcp_discovery.compare_roles([1, 2, 3])

    assert "8/10 (apply)" in rendered
    assert "adjacent -- mentions it once" in rendered
    assert "not evaluated" in rendered  # role 3's fit
    assert "not triaged" in rendered  # role 3's triage


def test_compare_roles_paginates_large_batches(monkeypatch):
    # compare_row_block renders freshness_summary, not possible_blockers -- inflate
    # the field the renderer actually shows, or pagination never triggers.
    big_freshness = json.dumps({"summary": "open 90 days · " + ("reposted many times " * 100)})
    roles = {i: _role(i, freshness_json=big_freshness) for i in range(300)}
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(get_role_detail=lambda user_id, role_id: roles.get(role_id)),
    )

    page1 = mcp_discovery.compare_roles(list(range(300)))
    assert tool_rendering.estimate_tokens(page1) <= tool_rendering.TOKEN_CAP
    assert "call compare_roles again with offset=" in page1
    offset = _next_offset(page1)

    page2 = mcp_discovery.compare_roles(list(range(300)), offset=offset)
    ids1 = {f"[{i}]" for i in range(300) if f"[{i}]" in page1}
    ids2 = {f"[{i}]" for i in range(300) if f"[{i}]" in page2}
    assert ids1.isdisjoint(ids2)
    assert ids2


# ---------------------------------------------------------------------------
# triage_prepare -- refuses rather than silently truncating an oversized batch
# ---------------------------------------------------------------------------


def _prepared(human_len: int, task_id: str = "discover.triage") -> PreparedTask:
    return PreparedTask(
        task_id=task_id,
        tier="simple",
        expects_json=True,
        system="You are a ROLE TRIAGE FILTER.",
        human="x" * human_len,
        schema_hint="",
        prepare_token="tok-123",
    )


def test_triage_prepare_refuses_a_whole_5000_role_catalog_in_one_batch(monkeypatch):
    # The blanket sanity cap on role_ids catches a request this oversized
    # before even calling prepare_triage -- a 5000-role "catalog" cannot be
    # triaged in one call under any rendering, so this refuses immediately.
    role_ids = list(range(5000))
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService())
    monkeypatch.setattr(mcp_discovery, "_brief_service", lambda: _StubBriefService(active=None))

    result = mcp_discovery.triage_prepare(role_ids, core_domain="distributed systems", centrality_test="is it the job")

    assert "Too many role_ids" in result
    assert "5000" in result


def test_triage_prepare_refuses_a_batch_that_would_blow_the_token_cap(monkeypatch):
    # Mirrors the real prepare_triage's actual per-posting cost (~2000 chars of
    # raw text each), not the design doc's "~40 tokens" estimate -- 300 roles
    # at that real cost is under the blanket role_ids sanity cap but still
    # nowhere close to fitting in 22k tokens once rendered.
    role_ids = list(range(300))
    huge_prompt = _prepared(human_len=2000 * len(role_ids))
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(prepare_triage=lambda *a, **k: huge_prompt),
    )
    monkeypatch.setattr(
        mcp_discovery,
        "_brief_service",
        lambda: _StubBriefService(active={"version": 1, "derived_criteria": {}}),
    )

    result = mcp_discovery.triage_prepare(role_ids, core_domain="distributed systems", centrality_test="is it the job")

    assert result.startswith("Refusing to return this:")
    assert "role_ids" in result
    assert "tok-123" not in result  # the oversized prompt itself must not be returned


def test_triage_prepare_returns_the_prompt_when_it_fits(monkeypatch):
    role_ids = [1, 2, 3]
    small_prompt = _prepared(human_len=500)
    captured = {}

    def _prepare_triage(user_id, ids, core_domain, centrality_test):
        captured["args"] = (user_id, ids, core_domain, centrality_test)
        return small_prompt

    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(prepare_triage=_prepare_triage))
    monkeypatch.setattr(mcp_discovery, "_brief_service", lambda: _StubBriefService(active=None))

    result = mcp_discovery.triage_prepare(role_ids, core_domain="Kafka", centrality_test="is it central")

    assert "tok-123" in result
    assert "triage_record(role_ids=" in result
    assert captured["args"][1] == role_ids
    assert captured["args"][2] == "Kafka"


def test_triage_prepare_falls_back_to_the_active_brief(monkeypatch):
    captured = {}

    def _prepare_triage(user_id, ids, core_domain, centrality_test):
        captured["core_domain"] = core_domain
        captured["centrality_test"] = centrality_test
        return _prepared(100)

    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(prepare_triage=_prepare_triage))
    monkeypatch.setattr(
        mcp_discovery,
        "_brief_service",
        lambda: _StubBriefService(
            active={
                "version": 2,
                "derived_criteria": {"core_domain": "event-driven systems", "centrality_test": "is it the core work"},
            }
        ),
    )

    mcp_discovery.triage_prepare([1, 2])

    assert captured["core_domain"] == "event-driven systems"
    assert captured["centrality_test"] == "is it the core work"


def test_triage_prepare_without_core_domain_or_a_brief_asks_for_it(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService())
    monkeypatch.setattr(mcp_discovery, "_brief_service", lambda: _StubBriefService(active=None))

    result = mcp_discovery.triage_prepare([1, 2])

    assert "needs core_domain and centrality_test" in result


def test_triage_record_surfaces_completion_invalid(monkeypatch):
    def _record_triage(user_id, role_ids, token, completion, *, brief_version=None):
        raise CompletionInvalid("verdicts do not match the prepared batch")

    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(record_triage=_record_triage))
    monkeypatch.setattr(mcp_discovery, "_brief_service", lambda: _StubBriefService(active=None))

    result = mcp_discovery.triage_record([1, 2], "tok", "{}")

    assert "Not recorded" in result
    assert "verdicts do not match" in result


# ---------------------------------------------------------------------------
# North Star Brief -- Fix 1: the propose/adopt/accept loop actually closes.
#
# These are real integration tests against the test sqlite DB (a fresh,
# unique user per test, via the session-scoped fixture in conftest.py) --
# `_brief_service` here is a genuine BriefService, not a stub, because the
# whole point of Fix 1 is that a version really gets created and a proposal
# row's status really changes; a mocked BriefService would only prove the
# tool called the right method name, not that the loop actually closes.
# `llm_service=None` is safe because none of `save_new_version`,
# `accept_proposal`, `list_brief_proposals` or `get_active_brief` ever touch
# it -- only `compile_brief`/`propose_brief_edit` (not exercised here) do.
# ---------------------------------------------------------------------------


def _real_brief_service(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "_brief_service", lambda: BriefService(llm_service=None))


def test_brief_propose_edit_refuses_with_no_active_brief_and_creates_no_version(monkeypatch):
    user = _brief_user("brief-loop-no-active")
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    _real_brief_service(monkeypatch)

    result = mcp_discovery.brief_propose_edit(diff="domain:\n  core: platform infrastructure\n", rationale="test")

    assert "No active brief" in result
    assert "brief_author" in result
    assert user_store_module.list_brief_versions(user["id"]) == []


def test_brief_author_saves_a_draft_but_never_activates_it(monkeypatch):
    user = _brief_user("brief-loop-author")
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    _real_brief_service(monkeypatch)

    result = mcp_discovery.brief_author(body_yaml="level:\n  floor: staff\n", note="initial brief")

    assert "saved as v1 (not active)" in result
    assert "brief_accept(version=1)" in result
    versions = user_store_module.list_brief_versions(user["id"])
    assert len(versions) == 1
    assert versions[0]["accepted_at"] is None
    assert user_store_module.get_active_brief(user["id"]) is None


def test_brief_propose_edit_never_creates_a_version_even_with_an_active_brief(monkeypatch):
    user = _brief_user("brief-loop-propose-no-version")
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    _real_brief_service(monkeypatch)

    original_yaml = "level:\n  floor: staff\n"
    mcp_discovery.brief_author(body_yaml=original_yaml)
    mcp_discovery.brief_accept(version=1)

    result = mcp_discovery.brief_propose_edit(diff="level:\n  floor: principal\n", rationale="pattern noticed")

    assert "proposal [" in result
    assert "does not change the active brief by itself" in result
    versions = user_store_module.list_brief_versions(user["id"])
    assert len(versions) == 1, "brief_propose_edit must never create a version"
    assert versions[0]["body_yaml"] == original_yaml, "the active brief's body must be untouched"


def test_brief_propose_adopt_accept_closes_the_loop_end_to_end(monkeypatch):
    """The full loop Fix 1 exists to close, proven at the mechanism level:
    the version count actually increases, the prior version is
    byte-unchanged, and the proposal row's status actually flips to
    'accepted' -- not merely that each tool call returned a success string.
    """
    user = _brief_user("brief-loop-full")
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    _real_brief_service(monkeypatch)

    original_yaml = "level:\n  floor: staff\ndomain:\n  core: distributed systems\n"
    author_result = mcp_discovery.brief_author(body_yaml=original_yaml)
    v1 = _extract_int(author_result, r"saved as v(\d+)")
    accept_v1 = mcp_discovery.brief_accept(version=v1)
    assert f"brief v{v1} is now active" in accept_v1

    active = user_store_module.get_active_brief(user["id"])
    assert active["version"] == v1
    assert active["body_yaml"] == original_yaml
    assert len(user_store_module.list_brief_versions(user["id"])) == 1

    diff_text = "domain:\n  core: platform infrastructure\n"
    propose_result = mcp_discovery.brief_propose_edit(diff=diff_text, rationale="user asked to pivot domains")
    proposal_id = _extract_int(propose_result, r"proposal \[(\d+)\]")

    proposals = user_store_module.list_brief_proposals(user["id"])
    assert len(proposals) == 1
    assert proposals[0]["id"] == proposal_id
    assert proposals[0]["status"] == "proposed"
    assert proposals[0]["decided_at"] is None

    # brief_propose_edit created a proposal row, but -- the whole point of
    # Fix 1 -- no new brief version, even though an active brief exists now.
    versions_after_propose = user_store_module.list_brief_versions(user["id"])
    assert len(versions_after_propose) == 1
    assert versions_after_propose[0]["body_yaml"] == original_yaml

    merged_yaml = "level:\n  floor: staff\ndomain:\n  core: platform infrastructure\n"
    adopt_result = mcp_discovery.brief_adopt_proposal(proposal_id=proposal_id, merged_yaml=merged_yaml)
    v2 = _extract_int(adopt_result, r"new draft v(\d+)")
    assert v2 != v1

    # Mechanism check 1: the version count actually increased, v1 is
    # byte-unchanged and still the active one, v2 exists but is not active.
    versions_after_adopt = user_store_module.list_brief_versions(user["id"])
    assert len(versions_after_adopt) == 2
    by_version = {row["version"]: row for row in versions_after_adopt}
    assert by_version[v1]["body_yaml"] == original_yaml
    assert by_version[v1]["accepted_at"] is not None
    assert by_version[v2]["body_yaml"] == merged_yaml
    assert by_version[v2]["accepted_at"] is None

    # Mechanism check 2: the proposal row's status actually flipped.
    proposals_after_adopt = user_store_module.list_brief_proposals(user["id"])
    assert proposals_after_adopt[0]["id"] == proposal_id
    assert proposals_after_adopt[0]["status"] == "accepted"
    assert proposals_after_adopt[0]["decided_at"] is not None

    # Adopting does not activate it -- the active brief is still v1 until an
    # explicit brief_accept.
    assert user_store_module.get_active_brief(user["id"])["version"] == v1

    final_accept = mcp_discovery.brief_accept(version=v2)
    assert f"brief v{v2} is now active" in final_accept
    final_active = user_store_module.get_active_brief(user["id"])
    assert final_active["version"] == v2
    assert final_active["body_yaml"] == merged_yaml


def test_brief_adopt_proposal_reports_an_unknown_id(monkeypatch):
    user = _brief_user("brief-loop-unknown-proposal")
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    _real_brief_service(monkeypatch)

    result = mcp_discovery.brief_adopt_proposal(proposal_id=999999, merged_yaml="level:\n  floor: staff\n")

    assert "Not adopted" in result
    assert user_store_module.list_brief_versions(user["id"]) == []


def test_brief_list_proposals_filters_by_status(monkeypatch):
    user = _brief_user("brief-loop-list-proposals")
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    _real_brief_service(monkeypatch)

    mcp_discovery.brief_author(body_yaml="level:\n  floor: staff\n")
    mcp_discovery.brief_accept(version=1)
    propose_result = mcp_discovery.brief_propose_edit(diff="level:\n  floor: principal\n", rationale="r1")
    proposal_id = _extract_int(propose_result, r"proposal \[(\d+)\]")

    all_proposals = mcp_discovery.brief_list_proposals()
    assert f"[{proposal_id}]" in all_proposals
    assert "status=proposed" in all_proposals

    accepted_only = mcp_discovery.brief_list_proposals(status="accepted")
    assert "No proposals" in accepted_only

    mcp_discovery.brief_adopt_proposal(proposal_id=proposal_id, merged_yaml="level:\n  floor: principal\n")

    accepted_after = mcp_discovery.brief_list_proposals(status="accepted")
    assert f"[{proposal_id}]" in accepted_after
    assert "status=accepted" in accepted_after


# ---------------------------------------------------------------------------
# fit_prepare / fit_record
# ---------------------------------------------------------------------------


def test_fit_prepare_returns_the_first_prepared_task_and_a_run_id(monkeypatch):
    # Fix 2: fit_prepare now routes through DiscoverRolesService.start_role_fit
    # (the resumable spine), not prepare_role_fit -- and the FIRST question
    # back may be resume.parse, not fit.evaluate, since that is whatever the
    # (empty, for a fresh run) tape suspends on first.
    prepared = _prepared(200, task_id="resume.parse")
    suspended = resumable.Suspended(run_id="run-abc-123", prepared_task=prepared)
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(start_role_fit=lambda *a, **k: suspended))

    result = mcp_discovery.fit_prepare(7)

    assert "resume.parse" in result
    assert "run_id: run-abc-123" in result
    assert "fit_record(role_id=7" in result
    assert "run_id='run-abc-123'" in result


def test_fit_prepare_persists_directly_on_the_rare_no_suspend_finish(monkeypatch):
    # start_role_fit's own contract: a Finished result must never travel
    # back unpersisted, since there is no later fit_record call to catch it.
    # DiscoverRolesService.start_role_fit already persists this itself
    # (test_discover_roles_service-level concern) -- this pins that the MCP
    # tool renders whatever dict it gets back as a normal recorded score,
    # not as if it were still waiting on a question.
    finished_result = {
        "role": {"id": 7},
        "evaluation": {"score": 6, "should_apply": False, "matching_areas": [], "missing_areas": ["AWS"]},
    }
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(start_role_fit=lambda *a, **k: finished_result))

    result = mcp_discovery.fit_prepare(7)

    assert result.startswith("fit recorded for [7]")
    assert "6/10" in result
    assert "should_apply=False" in result


def test_fit_record_reports_the_persisted_score_once_the_run_finishes(monkeypatch):
    def _continue(user_id, role_id, run_id, token, completion, **_kwargs):
        assert run_id == "run-abc-123"
        return {
            "evaluation": {
                "score": 9,
                "should_apply": True,
                "matching_areas": ["Kafka"],
                "missing_areas": [],
            }
        }

    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(continue_role_fit=_continue))

    result = mcp_discovery.fit_record(7, "run-abc-123", "tok", "{}")

    assert "9/10" in result
    assert "should_apply=True" in result
    assert "Kafka" in result


def test_fit_record_returns_the_next_question_when_the_run_is_not_finished(monkeypatch):
    # The heart of Fix 2: fit_record must be able to hand back ANOTHER
    # question (a different task_id) instead of always finishing -- this is
    # what makes the exchange genuinely multi-turn.
    next_prepared = _prepared(150, task_id="jd.analyze")
    still_suspended = resumable.Suspended(run_id="run-abc-123", prepared_task=next_prepared)
    monkeypatch.setattr(
        mcp_discovery, "_service", lambda: _StubService(continue_role_fit=lambda *a, **k: still_suspended)
    )

    result = mcp_discovery.fit_record(7, "run-abc-123", "tok-for-resume-parse", json.dumps({"skills": {}}))

    assert "jd.analyze" in result
    assert "run_id: run-abc-123" in result
    assert "fit recorded for" not in result


def test_fit_record_surfaces_a_run_id_mismatch(monkeypatch):
    def _continue(user_id, role_id, run_id, token, completion, **_kwargs):
        raise resumable.WrongRun(f"prepare_token does not match the pending completion for run {run_id!r}")

    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(continue_role_fit=_continue))

    result = mcp_discovery.fit_record(7, "run-wrong", "tok", "{}")

    assert "Not recorded" in result
    assert "does not match" in result


# ---------------------------------------------------------------------------
# ingest_posting -- same hard guardrails as the ATS sweep, asserted mechanically
# ---------------------------------------------------------------------------


def test_ingest_posting_refuses_a_clearance_gated_posting_and_never_saves(monkeypatch):
    stub = {
        "title": "Staff Engineer",
        "company": "Acme",
        "url": "https://acme.example.com/jobs/1",
        "description_text": "Must hold an active TS/SCI clearance.",
        "declared_remote_mode": "remote",
        "source_domain": "acme.example.com",
    }
    monkeypatch.setattr(mcp_discovery, "fetch_and_normalize_posting", lambda url, user_id=None: stub)

    guardrails = BodyGuardrails.from_patterns([r"TS/SCI"], [])

    class _Catalog:
        body_guardrails = guardrails

    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: _Catalog())

    def _must_not_save(*args, **kwargs):
        raise AssertionError("a clearance-gated posting must never be saved")

    monkeypatch.setattr(mcp_discovery, "save_or_merge_discovered_role_for_user", _must_not_save)

    result = mcp_discovery.ingest_posting("https://acme.example.com/jobs/1")

    assert "Refused to save" in result
    assert "TS/SCI" in result


def test_ingest_posting_saves_a_clean_posting(monkeypatch):
    stub = {
        "title": "Staff Backend Engineer",
        "company": "Acme",
        "url": "https://acme.example.com/jobs/2",
        "description_text": "Build our event-driven order pipeline in Kafka.",
        "declared_remote_mode": "remote",
        "source_domain": "acme.example.com",
        "apply_url": "https://acme.example.com/jobs/2/apply",
    }
    monkeypatch.setattr(mcp_discovery, "fetch_and_normalize_posting", lambda url, user_id=None: stub)
    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: None)

    saved_payloads = []

    def _save(user_id, payload):
        saved_payloads.append(payload)
        return {"id": 99, "company": payload["company"], "job_title": payload["job_title"]}

    monkeypatch.setattr(mcp_discovery, "save_or_merge_discovered_role_for_user", _save)
    monkeypatch.setattr(mcp_discovery, "record_role_sighting", lambda *a, **k: None)

    result = mcp_discovery.ingest_posting("https://acme.example.com/jobs/2")

    assert "ingested [99]" in result
    assert saved_payloads[0]["company"] == "Acme"
    assert saved_payloads[0]["job_title"] == "Staff Backend Engineer"
    assert saved_payloads[0]["raw_text"] == stub["description_text"]


def test_ingest_posting_reports_a_blocked_fetch(monkeypatch):
    def _raise(url, user_id=None):
        raise PostingFetchBlocked("linkedin.com is out of scope")

    monkeypatch.setattr(mcp_discovery, "fetch_and_normalize_posting", _raise)

    result = mcp_discovery.ingest_posting("https://www.linkedin.com/jobs/view/1")

    assert "Refused" in result
    assert "out of scope" in result


def test_ingest_posting_persists_the_json_ld_req_id_to_the_saved_role_and_its_sighting(monkeypatch):
    # WP2 gap 1: `_stub_from_extracted` (job_api_provider.py) already carries a schema.org JSON-LD
    # `identifier` as `stub["req_id"]` -- the bug was that `ingest_posting` hardcoded `req_id=None`
    # on both the saved role and the `record_role_sighting` call, throwing the extraction away.
    # This writes to the real (test) database -- no mock on save_or_merge_discovered_role_for_user
    # or record_role_sighting -- so it proves the value actually lands in a role_sightings row, not
    # just that some function returns it correctly in isolation.
    stub = {
        "title": "Staff Platform Engineer",
        "company": "Acme",
        "url": "https://acme.example.com/jobs/42",
        "description_text": "Own our Kubernetes platform.",
        "declared_remote_mode": "remote",
        "source_domain": "acme.example.com",
        "apply_url": "https://acme.example.com/jobs/42/apply",
        "req_id": "REQ-4821",
    }
    monkeypatch.setattr(mcp_discovery, "fetch_and_normalize_posting", lambda url, user_id=None: stub)
    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: None)

    result = mcp_discovery.ingest_posting("https://acme.example.com/jobs/42")

    role_id = _extract_int(result, r"ingested \[(\d+)\]")
    saved = user_store_module.get_discovered_role_for_user(4242, role_id)
    assert saved["company"] == "Acme"

    # The `role_sightings` row -- not `discovered_roles` itself, which has no req_id column at
    # all -- is where a freshness sweep actually reads req_id from (see freshness.py); this is
    # the end-to-end effect the fix must produce, not merely a dict key returning correctly.
    sightings = user_store_module.list_role_sightings(role_id)
    assert sightings, "expected a role_sightings row for this ingest"
    assert sightings[-1]["req_id"] == "REQ-4821"
    assert sightings[-1]["source"] == "session_ingest"


# ---------------------------------------------------------------------------
# ingest_jobs -- WP2 gap 3: the missing Tier B (Indeed/Dice) entry point.
# Reuses `ingest_posting`'s own guardrail + persistence path
# (`_finalize_ingested_stub`) rather than a second implementation -- these
# tests pin that parity directly, the same way `test_job_api_provider.py`'s
# `test_ats_and_ingest_paths_reject_the_same_clearance_gated_posting` pins it
# between Tier A and Tier C.
# ---------------------------------------------------------------------------


# A Dice `summary` of the length Dice actually returns (~500 chars, truncated
# mid-word): long enough to clear settings.discover_min_extracted_text_chars,
# which is what decides whether a Dice job is saved or refused below.
def _dice_summary(prefix: str = "") -> str:
    body = prefix + (
        "Position: Senior Platform Engineer. You will own our distributed order pipeline, "
        "the Kubernetes platform it runs on, and the Kafka topics behind it. Strong experience wi"
    )
    return body + " Additional responsibilities include on-call rotation and mentoring." * 4


def _dice_job(**overrides) -> dict:
    job = {
        "id": "dice-guid-999",
        "guid": "0027f9a9-9889-4a58-95c4-8482151a81c0",
        "title": "Senior Platform Engineer",
        "companyName": "Widget Co",
        "summary": _dice_summary(),
        "postedDate": "2026-09-02T17:59:41Z",
        "jobLocation": None,
        "detailsPageUrl": "https://www.dice.com/job-detail/0027f9a9-9889-4a58-95c4-8482151a81c0",
        "employmentType": "Contract",
        "workplaceTypes": ["Remote"],
        "isRemote": True,
        "willingToSponsor": False,
    }
    job.update(overrides)
    return job


# The Indeed MCP's real output: one markdown string, `**Label:** value` lines,
# no description field anywhere in it.
_INDEED_RESPONSE = """**Job Title:** Staff Engineer
**Job Id:** JOBSEARCH_11
**Company:** Acme
**Location:** Austin, TX
**Posted on:** 3 days ago
**Job Type:** Full-time
**Compensation:** $180,000 - $210,000 a year
**View Job URL:** https://to.indeed.com/aa6699fd2bdk
"""


def test_ingest_jobs_refuses_a_bodyless_indeed_result_for_the_no_body_reason(monkeypatch):
    """The safety fix: Indeed's response carries no body, so the clearance and
    citizenship exclusions have nothing to match -- `blocking_body_matches`
    returns no blockers, which looks exactly like passing. `ingest_jobs` must
    refuse such a stub instead of saving it as though it had been filtered."""
    guardrails = BodyGuardrails.from_patterns([r"TS/SCI"], [])

    class _Catalog:
        body_guardrails = guardrails

    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: _Catalog())

    def _must_not_save(*args, **kwargs):
        raise AssertionError("a stub with no body must never be saved")

    monkeypatch.setattr(mcp_discovery, "save_or_merge_discovered_role_for_user", _must_not_save)

    # The mechanism this test exists for: these guardrails DO see this stub,
    # and report nothing, purely because there is no text.
    stub = normalize_indeed_job(parse_indeed_markdown(_INDEED_RESPONSE)[0])
    assert stub["description_text"] is None
    assert blocking_body_matches(stub, guardrails) == []

    result = mcp_discovery.ingest_jobs("indeed", _INDEED_RESPONSE)

    # Refused FOR the no-body reason specifically -- not merely refused, and
    # not refused as a missing title/company payload (both are present).
    assert "no posting body to filter" in result
    assert f"need {settings.discover_min_extracted_text_chars}" in result
    assert "Staff Engineer" in result and "Acme" in result
    assert "Could not save" not in result
    # indeed.com is out of scope for ingest_posting, so the advice must not be
    # "call ingest_posting on it" -- that would be a guaranteed refusal.
    assert "company_add" in result
    assert "ingest_posting(https://to.indeed.com" not in result


def test_ingest_jobs_still_runs_the_body_guardrails_on_a_dice_job_with_a_body(monkeypatch):
    """Parity with the ATS sweep is unchanged by the no-body refusal: a Tier B
    job that DOES have a body is still rejected by the hard exclusions."""
    guardrails = BodyGuardrails.from_patterns([r"TS/SCI"], [])

    class _Catalog:
        body_guardrails = guardrails

    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: _Catalog())

    def _must_not_save(*args, **kwargs):
        raise AssertionError("a clearance-gated Tier B posting must never be saved")

    monkeypatch.setattr(mcp_discovery, "save_or_merge_discovered_role_for_user", _must_not_save)

    job = _dice_job(summary=_dice_summary("Must hold an active TS/SCI clearance. "))

    result = mcp_discovery.ingest_jobs("dice", [job])

    assert "Refused to save" in result
    assert "TS/SCI" in result
    # Rejected by the guardrail, not by the body-length check.
    assert "no posting body to filter" not in result


def test_ingest_jobs_refuses_a_dice_job_whose_summary_is_too_short_and_points_at_ingest_posting(monkeypatch):
    """Dice's summary is a truncated preview, and a short one is not enough
    text to judge. dice.com IS fetchable, so the refusal routes the session to
    ingest_posting on the real posting URL rather than to company_add."""
    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: None)

    def _must_not_save(*args, **kwargs):
        raise AssertionError("a stub with too little body must never be saved")

    monkeypatch.setattr(mcp_discovery, "save_or_merge_discovered_role_for_user", _must_not_save)

    result = mcp_discovery.ingest_jobs("dice", [_dice_job(summary="Distributed systems work.")])

    assert "no posting body to filter" in result
    assert "ingest_posting(https://www.dice.com/job-detail/" in result


def test_ingest_jobs_saves_a_clean_dice_job_through_the_shared_persistence_path(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: None)

    result = mcp_discovery.ingest_jobs("dice", [_dice_job()])

    role_id = _extract_int(result, r"ingested \[(\d+)\]")
    saved = user_store_module.get_discovered_role_for_user(4242, role_id)
    assert saved["company"] == "Widget Co"
    assert saved["job_title"] == "Senior Platform Engineer"
    # The real `detailsPageUrl`, which the guessed `url`/`jobUrl` lookup missed
    # entirely -- an empty canonical_url here is what dedupe keys on.
    assert saved["canonical_url"].startswith("https://www.dice.com/job-detail/")
    assert saved["remote_mode"] == "remote"

    sightings = user_store_module.list_role_sightings(role_id)
    assert sightings[-1]["source"] == "session_ingest_dice"
    assert sightings[-1]["req_id"] == "dice-guid-999"


def test_ingest_jobs_accepts_the_whole_dice_response_envelope(monkeypatch):
    """Dice returns `{"data": [...], "metadata": {...}}` -- the session should
    be able to hand that over as it came back."""
    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: None)

    result = mcp_discovery.ingest_jobs(
        "dice",
        {"data": [_dice_job(id="dice-guid-envelope", title="Staff Reliability Engineer")], "metadata": {"total": 1}},
    )

    assert "ingested [" in result
    role_id = _extract_int(result, r"ingested \[(\d+)\]")
    assert user_store_module.get_discovered_role_for_user(4242, role_id)["job_title"] == "Staff Reliability Engineer"


def test_ingest_jobs_rejects_an_unknown_source(monkeypatch):
    result = mcp_discovery.ingest_jobs("linkedin", [{"title": "x", "company": "y"}])

    assert "Unknown source" in result


def test_ingest_jobs_skips_a_job_missing_title_or_company_without_crashing(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "_catalog_guardrails", lambda: None)

    result = mcp_discovery.ingest_jobs("indeed", [{"view_job_url": "https://to.indeed.com/aa66"}])

    assert "Could not save" in result


# ---------------------------------------------------------------------------
# company_add -- reports every provider/URL tried on failure
# ---------------------------------------------------------------------------


def test_company_add_reports_attempts_on_failure(monkeypatch):
    result = ResolutionResult(
        resolved=False,
        name="Wibble Corp",
        attempts=[
            ResolutionAttempt(provider="greenhouse", url="https://boards-api.greenhouse.io/v1/boards/wibble/jobs", ok=False, reason="HTTP 404"),
            ResolutionAttempt(provider="ashby", url="https://api.ashbyhq.com/posting-api/job-board/wibble", ok=False, reason="board has no postings"),
        ],
    )
    monkeypatch.setattr(mcp_discovery, "resolve_company", lambda name_or_url, added_by: result)

    rendered = mcp_discovery.company_add("Wibble Corp")

    assert "could not resolve 'Wibble Corp'" in rendered
    assert "greenhouse" in rendered and "HTTP 404" in rendered
    assert "ashby" in rendered and "board has no postings" in rendered


def test_company_add_reports_success(monkeypatch):
    result = ResolutionResult(
        resolved=True,
        name="Datadog",
        attempts=[ResolutionAttempt(provider="greenhouse", url="https://boards-api.greenhouse.io/v1/boards/datadog/jobs", ok=True, reason="120 postings")],
        company={"provider": "greenhouse", "careers_url": "https://job-boards.greenhouse.io/datadog", "api_url": "x", "added_by": "session"},
    )
    monkeypatch.setattr(mcp_discovery, "resolve_company", lambda name_or_url, added_by: result)

    rendered = mcp_discovery.company_add("Datadog")

    assert "resolved 'Datadog'" in rendered
    assert "greenhouse" in rendered


# ---------------------------------------------------------------------------
# web_research -- division of labour, and the fetch-then-prepare mechanism
# ---------------------------------------------------------------------------


def test_web_research_without_urls_explains_the_division_of_labour_and_calls_no_model(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "get_llm_service", lambda: (_ for _ in ()).throw(
        AssertionError("must not build an LLM service before urls are supplied")
    ))

    result = mcp_discovery.web_research("do they allow Claude Code in interviews?", budget=3)

    assert "has no web search" in result
    assert "budget" in result.lower() or "3" in result


def test_web_research_fetches_given_urls_and_prepares_company_evidence(monkeypatch):
    fetched = []

    def _fetch(url):
        fetched.append(url)
        return "<html><body><h1>We love Claude Code</h1></body></html>"

    monkeypatch.setattr(mcp_discovery, "fetch_posting_html", _fetch)

    captured = {}

    class _FakeLLM:
        def prepare_task(self, task_id, **kwargs):
            captured["task_id"] = task_id
            captured["kwargs"] = kwargs
            return _prepared(200, task_id=task_id)

    monkeypatch.setattr(mcp_discovery, "get_llm_service", lambda: _FakeLLM())

    result = mcp_discovery.web_research(
        "do they allow Claude Code in interviews?",
        budget=2,
        urls=["https://acme.example.com/careers"],
    )

    assert fetched == ["https://acme.example.com/careers"]
    assert captured["task_id"] == "company.evidence"
    assert "We love Claude Code" in captured["kwargs"]["pages"]
    assert "company.evidence" in result


# ---------------------------------------------------------------------------
# company_research_record / company_evidence_get -- WP2 gap 2: the missing
# write half of the company_research tool pair. `record_company_evidence`
# (user_store.py) existed, was unit-tested, and had zero callers anywhere in
# the codebase -- these tests prove a row actually lands (or is refused),
# not merely that some function returns the right shape.
# ---------------------------------------------------------------------------


def test_company_research_record_rejects_a_completion_missing_a_quote(monkeypatch):
    monkeypatch.setattr(
        mcp_discovery,
        "accept_completion",
        lambda token, completion: {
            "answers": [
                {
                    "question": "Do they sponsor H-1B?",
                    "answer": "Yes, per their careers FAQ.",
                    "kind": "stated",
                    "source_url": "https://acme.example.com/careers/faq",
                    "quote": "",  # missing -- this is the whole point of the test
                    "confidence": 0.8,
                }
            ]
        },
    )

    def _must_not_record(*args, **kwargs):
        raise AssertionError("an uncited answer must never be stored as company_evidence")

    monkeypatch.setattr(mcp_discovery, "record_company_evidence", _must_not_record)

    result = mcp_discovery.company_research_record("Acme", "tok", "{}")

    assert "Not recorded" in result
    assert "quote" in result.lower()


def test_company_research_record_rejects_a_completion_missing_a_source_url(monkeypatch):
    monkeypatch.setattr(
        mcp_discovery,
        "accept_completion",
        lambda token, completion: {
            "answers": [
                {
                    "question": "Do they allow Claude Code in interviews?",
                    "answer": "Not mentioned anywhere we found.",
                    "kind": "not_found",
                    "source_url": "",
                    "quote": "",
                    "confidence": 0.0,
                }
            ]
        },
    )

    def _must_not_record(*args, **kwargs):
        raise AssertionError("an answer with no source_url must never be stored")

    monkeypatch.setattr(mcp_discovery, "record_company_evidence", _must_not_record)

    result = mcp_discovery.company_research_record("Acme", "tok", "{}")

    assert "Not recorded" in result


def test_company_research_record_surfaces_completion_invalid_from_a_bad_token(monkeypatch):
    def _raise(token, completion):
        raise CompletionInvalid("prepare_token is unknown or has expired")

    monkeypatch.setattr(mcp_discovery, "accept_completion", _raise)

    result = mcp_discovery.company_research_record("Acme", "expired-tok", "{}")

    assert "Not recorded" in result
    assert "unknown or has expired" in result


def test_company_research_record_persists_a_cited_answer_end_to_end(monkeypatch):
    # Real DB, real record_company_evidence/list_company_evidence/upsert_company -- not mocked --
    # so this proves the row is actually written and readable, not merely that the function was
    # called with the right-looking arguments.
    monkeypatch.setattr(
        mcp_discovery,
        "accept_completion",
        lambda token, completion: {
            "answers": [
                {
                    "question": "Do they sponsor H-1B transfers?",
                    "answer": "Yes, they sponsor H-1B transfers, per their careers FAQ.",
                    "kind": "stated",
                    "source_url": "https://acme.example.com/careers/faq",
                    "quote": "We sponsor H-1B and support transfers.",
                    "confidence": 0.9,
                }
            ]
        },
    )

    result = mcp_discovery.company_research_record("Acme Research Co", "tok", "{}")

    assert "1 answer(s) recorded" in result
    company_row = user_store_module.get_company("Acme Research Co")
    assert company_row is not None
    evidence = user_store_module.list_company_evidence(company_row["id"])
    assert len(evidence) == 1
    assert "H-1B" in evidence[0]["answer"]
    assert evidence[0]["kind"] == "stated"
    assert evidence[0]["quote"] == "We sponsor H-1B and support transfers."
    assert evidence[0]["stale"] is False


def test_company_research_record_round_trips_an_answer_that_starts_with_a_kind_looking_prefix(monkeypatch):
    # End-to-end version of the adversarial case in test_northstar_schema.py:
    # an answer whose text legitimately begins with "[stated] " must not be
    # corrupted (kind swallowed into the text, or vice versa) as it flows
    # through the full company_research_record tool, not just the storage
    # function directly.
    adversarial_answer = "[stated] Levels.fyi lists this as an inferred range, not a posted one."
    monkeypatch.setattr(
        mcp_discovery,
        "accept_completion",
        lambda token, completion: {
            "answers": [
                {
                    "question": "What's the compensation band?",
                    "answer": adversarial_answer,
                    "kind": "inferred",
                    "source_url": "https://acme.example.com/levels",
                    "quote": "Estimated based on public data.",
                    "confidence": 0.6,
                }
            ]
        },
    )

    result = mcp_discovery.company_research_record("Prefix Research Co", "tok", "{}")

    assert "1 answer(s) recorded" in result
    company_row = user_store_module.get_company("Prefix Research Co")
    assert company_row is not None
    evidence = user_store_module.list_company_evidence(company_row["id"])
    assert len(evidence) == 1
    assert evidence[0]["answer"] == adversarial_answer
    assert evidence[0]["kind"] == "inferred"


def test_company_evidence_get_surfaces_the_stale_marker_rather_than_hiding_it(monkeypatch):
    company_row = user_store_module.upsert_company("Old Signal Inc", added_by="session")
    user_store_module.record_company_evidence(
        company_row["id"],
        "What's the interview loop like?",
        "Four rounds, all technical.",
        "https://oldsignal.example.com/blog/interview-process",
        kind="stated",
        quote="Our loop is four technical rounds.",
        confidence=0.7,
        captured_at="2025-01-01T00:00:00+00:00",  # well over 180 days before the test clock
    )

    result = mcp_discovery.company_evidence_get("Old Signal Inc")

    assert "STALE" in result
    assert "Four rounds" in result


def test_company_evidence_get_reports_an_unknown_company_plainly(monkeypatch):
    result = mcp_discovery.company_evidence_get("Totally Untracked Corp")

    assert "No tracked company" in result


# ---------------------------------------------------------------------------
# plan_search -- WP2 gap 4: now renders the `search.plan` TASK (RULES and
# all) instead of a mechanical Python plan nobody applied the prompt's own
# discipline to. See mcp_discovery.py's `plan_search` docstring for why
# `ctx.elicit` was dropped along with the rewrite: there is no longer a
# finished plan inside this one call to elicit approval on.
# ---------------------------------------------------------------------------


class _CapturingLLM:
    """`get_llm_service()` stand-in that records every `prepare_task` call and answers with a stub."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def prepare_task(self, task_id, **kwargs):
        self.calls.append((task_id, kwargs))
        return _prepared(200, task_id=task_id)


def _stub_plan_dependencies(monkeypatch, *, brief_active=None):
    class _Catalog:
        tracked_companies = []

        def supported_companies(self):
            return []

    class _Provider:
        catalog = _Catalog()

    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(get_status=lambda: {"enabled": True, "provider": "ats_api", "reason": None}, provider=_Provider()),
    )
    monkeypatch.setattr(mcp_discovery, "_brief_service", lambda: _StubBriefService(active=brief_active))


def test_plan_search_never_calls_a_model_when_discovery_is_disabled(monkeypatch):
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(get_status=lambda: {"enabled": False, "provider": None, "reason": "no catalog configured"}),
    )
    monkeypatch.setattr(mcp_discovery, "get_llm_service", lambda: _RaisingLLMService())

    result = mcp_discovery.plan_search("find staff roles")

    assert "not available" in result
    assert "no catalog configured" in result


def test_plan_search_renders_the_search_plan_task_with_the_mechanical_facts(monkeypatch):
    # The mechanism: plan_search must actually call prepare_task("search.plan", ...) -- not
    # merely return text that happens to look plan-shaped -- and the brief's own filters must
    # reach the rendered human template, not just live in a Python f-string nobody sends anywhere.
    _stub_plan_dependencies(
        monkeypatch,
        brief_active={
            "version": 3,
            "body_yaml": "level:\n  floor: staff\n",
            "derived_criteria": {"role_families": ["platform_infrastructure"], "seniority": "staff"},
        },
    )
    fake_llm = _CapturingLLM()
    monkeypatch.setattr(mcp_discovery, "get_llm_service", lambda: fake_llm)

    result = mcp_discovery.plan_search("find staff roles")

    assert len(fake_llm.calls) == 1
    task_id, kwargs = fake_llm.calls[0]
    assert task_id == "search.plan"
    assert kwargs["intent"] == "find staff roles"
    assert "v3" in kwargs["catalog_summary"]
    assert "staff" in kwargs["catalog_summary"]
    assert kwargs["brief_yaml"] == "level:\n  floor: staff\n"

    assert "task: search.plan" in result
    assert "plan_search_record" in result  # still nothing persisted -- rule 6 assumption holds
    assert "40 roles" in result


def test_plan_search_actually_renders_the_prompt_librarys_search_plan_rules(monkeypatch):
    # End-to-end proof that closes the actual gap: the real search.plan.md file on disk -- not a
    # mock -- gets loaded and rendered, RULES text and all, rather than sitting unread as it did
    # before (`plan_search` used to just build a Python string and tell the session to go read
    # this file itself). No get_llm_service monkeypatch here on purpose.
    _stub_plan_dependencies(monkeypatch)

    result = mcp_discovery.plan_search("find staff roles")

    assert "SEARCH PLANNER" in result
    assert "Never propose a plan that would return more than 40 roles" in result
    assert "Ask at most one clarifying question" in result
    assert "task: search.plan" in result
    assert "prepare_token:" in result


# ---------------------------------------------------------------------------
# discover_status -- extended fields
# ---------------------------------------------------------------------------


def test_discover_status_reports_brief_version_and_catalog_size(monkeypatch):
    class _Catalog:
        tracked_companies = []

        def supported_companies(self):
            return [object()] * 304

    class _Provider:
        catalog = _Catalog()

    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: _StubService(
            get_status=lambda: {"enabled": True, "provider": "ats_api", "reason": None},
            provider=_Provider(),
            get_analytics=lambda user_id: {
                "funnel": {"discovered_roles": 12, "shortlisted_roles": 2, "fit_evaluated_roles": 5}
            },
        ),
    )
    monkeypatch.setattr(
        mcp_discovery,
        "_brief_service",
        lambda: _StubBriefService(active={"version": 5, "accepted_at": "2026-01-01T00:00:00Z"}),
    )
    monkeypatch.setattr(mcp_discovery, "list_companies", lambda enabled=None: [{"added_by": "catalog"}] * 300 + [{"added_by": "session"}] * 4)

    result = mcp_discovery.discover_status()

    assert "brief: v5 active" in result
    assert "304 companies" in result
    assert "300 enabled" in result or "304 enabled" in result
    assert "12 roles saved" in result


# ---------------------------------------------------------------------------
# WP7 handoff: open_in_app, tailor_start, tailor_status, tailor_dry_run
# ---------------------------------------------------------------------------


def _run_row(run_id: str, user_id: int, *, pipeline: str = "tailor_resume", **overrides) -> dict:
    base = {
        "run_id": run_id,
        "user_id": user_id,
        "pipeline": pipeline,
        "status": "awaiting_completion",
        "context": {"request": {}},
        "completed_steps": [],
        "tape": [],
        "pending_task": {"task_id": "resume.tailor"},
        "error": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    base.update(overrides)
    return base


# -- open_in_app --------------------------------------------------------


def test_open_in_app_role_view_returns_a_deep_link_for_an_owned_role(monkeypatch):
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com/")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: _role(r)))

    result = mcp_discovery.open_in_app(role_id=7, view="role")

    assert result == "https://app.example.com/discover/role/7"


def test_open_in_app_role_view_refuses_an_unknown_or_unowned_role(monkeypatch):
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: None))

    result = mcp_discovery.open_in_app(role_id=999, view="role")

    assert "No role 999" in result
    assert "app.example.com" not in result  # no link handed back for a role that isn't found/owned


def test_open_in_app_tailor_view_returns_a_deep_link_for_an_owned_run(monkeypatch):
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: _run_row(run_id, 4242))

    result = mcp_discovery.open_in_app(run_id="run-1", view="tailor")

    assert result == "https://app.example.com/tailor/run/run-1"


def test_open_in_app_tailor_view_refuses_a_run_owned_by_someone_else(monkeypatch):
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: _run_row(run_id, 99999))

    result = mcp_discovery.open_in_app(run_id="run-1", view="tailor")

    assert "No tailor run" in result
    assert "app.example.com" not in result


def test_open_in_app_tailor_view_refuses_an_unknown_run(monkeypatch):
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: None)

    result = mcp_discovery.open_in_app(run_id="run-does-not-exist", view="tailor")

    assert "No tailor run" in result


def test_open_in_app_rejects_an_unknown_view():
    result = mcp_discovery.open_in_app(role_id=1, view="bogus")
    assert "Unknown view" in result


def test_open_in_app_role_view_needs_a_role_id():
    result = mcp_discovery.open_in_app(view="role")
    assert "needs role_id" in result


def test_open_in_app_tailor_view_needs_a_run_id():
    result = mcp_discovery.open_in_app(view="tailor")
    assert "needs run_id" in result


# -- tailor_start ---------------------------------------------------------


def test_tailor_start_reports_no_role(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: None))

    result = mcp_discovery.tailor_start(999)

    assert result == "No role 999."


def test_tailor_start_refuses_a_dismissed_role(monkeypatch):
    role = _role(7, inbox_state="dismissed")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    result = mcp_discovery.tailor_start(7)

    assert "Restore this role" in result


def test_tailor_start_refuses_a_role_with_no_jd_text(monkeypatch):
    role = _role(7, raw_text="")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    result = mcp_discovery.tailor_start(7)

    assert "no stored job description" in result


def test_tailor_start_builds_the_tailor_request_from_the_role(monkeypatch):
    role = _role(
        7,
        company="Acme",
        job_title="Staff Eng",
        raw_text="Build the event pipeline.",
        apply_url="https://acme.example.com/apply",
    )
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")
    monkeypatch.setattr(mcp_discovery, "mark_discovered_role_opened_in_tailor_for_user", lambda u, r: None)

    captured = {}

    def _start_tailor(request, services, user_id=None):
        captured["request"] = request
        captured["user_id"] = user_id
        return resumable.Suspended(run_id="run-1", prepared_task=_prepared(50, task_id="resume.parse"))

    monkeypatch.setattr(mcp_discovery.resumable, "start_tailor", _start_tailor)

    mcp_discovery.tailor_start(7)

    request = captured["request"]
    assert request.jd_text == "Build the event pipeline."
    assert request.company == "Acme"
    assert request.job_title == "Staff Eng"
    assert request.job_url == "https://acme.example.com/apply"
    assert request.discovered_role_id == 7
    assert request.local_user_id == 4242
    assert captured["user_id"] == 4242


def test_tailor_start_returns_run_id_url_and_the_first_question(monkeypatch):
    role = _role(7, raw_text="Build our event pipeline.")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")

    prepared = _prepared(120, task_id="resume.parse")
    suspended = resumable.Suspended(run_id="run-xyz", prepared_task=prepared)
    monkeypatch.setattr(mcp_discovery.resumable, "start_tailor", lambda request, services, user_id=None: suspended)

    marked = []
    monkeypatch.setattr(
        mcp_discovery, "mark_discovered_role_opened_in_tailor_for_user", lambda u, r: marked.append((u, r))
    )

    result = mcp_discovery.tailor_start(7)

    assert "resume.parse" in result
    assert "run_id: run-xyz" in result
    assert "url: https://app.example.com/tailor/run/run-xyz" in result
    assert "tailor_record(run_id='run-xyz'" in result
    assert marked == [(4242, 7)]


def test_tailor_start_persists_directly_on_the_rare_no_suspend_finish(monkeypatch):
    role = _role(7)
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")
    finished = resumable.Finished(run_id="run-done", context=object())
    monkeypatch.setattr(mcp_discovery.resumable, "start_tailor", lambda request, services, user_id=None: finished)
    monkeypatch.setattr(mcp_discovery, "mark_discovered_role_opened_in_tailor_for_user", lambda u, r: None)

    result = mcp_discovery.tailor_start(7)

    assert "tailor run run-done finished immediately" in result
    assert "https://app.example.com/tailor/run/run-done" in result


def test_tailor_start_surfaces_resume_unavailable(monkeypatch):
    role = _role(7)
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    def _raise(*a, **k):
        raise mcp_discovery.ResumeUnavailable("no resume configured", code="no_resume_configured")

    monkeypatch.setattr(mcp_discovery.resumable, "start_tailor", _raise)

    result = mcp_discovery.tailor_start(7)

    assert "Cannot start" in result
    assert "no resume configured" in result




# ---------------------------------------------------------------------------
# tailor_status -- pure read-only poll, never advances a run
# ---------------------------------------------------------------------------


def test_tailor_status_pure_poll_reports_current_step_and_awaiting(monkeypatch):
    row = _run_row(
        "run-1",
        4242,
        completed_steps=["load_profile", "load_resume"],
        status="awaiting_completion",
    )
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")

    result = mcp_discovery.tailor_status("run-1")

    assert "status: awaiting_completion" in result
    assert "awaiting_completion: True" in result
    assert "current_step: understand_inputs" in result
    assert "url: https://app.example.com/tailor/run/run-1" in result


def test_tailor_status_omits_a_url_for_a_preview_run(monkeypatch):
    row = _run_row("run-2", 4242, pipeline="tailor_preview", completed_steps=["load_profile", "load_resume"])
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")

    result = mcp_discovery.tailor_status("run-2")

    assert "pipeline: tailor_preview" in result
    assert "url:" not in result


def test_tailor_status_never_calls_resume(monkeypatch):
    # Mechanism check: a status poll must never advance the run -- if it did,
    # this raises and fails the test.
    row = _run_row("run-1", 4242)
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)

    def _must_not_resume(*a, **k):
        raise AssertionError("tailor_status must never call resumable.resume")

    monkeypatch.setattr(mcp_discovery.resumable, "resume", _must_not_resume)

    mcp_discovery.tailor_status("run-1")


def test_tailor_status_reports_an_unknown_run():
    result = mcp_discovery.tailor_status("run-does-not-exist-anywhere")
    assert "No tailor run" in result


def test_tailor_status_refuses_a_run_owned_by_someone_else(monkeypatch):
    row = _run_row("run-1", 99999)
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)

    result = mcp_discovery.tailor_status("run-1")

    assert "No tailor run" in result


# ---------------------------------------------------------------------------
# tailor_record -- the fit_record equivalent for tailor_start/tailor_dry_run
# ---------------------------------------------------------------------------


def test_tailor_record_advances_the_run_when_given_token_and_completion(monkeypatch):
    row = _run_row("run-1", 4242)
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")

    next_prepared = _prepared(80, task_id="jd.analyze")
    still_suspended = resumable.Suspended(run_id="run-1", prepared_task=next_prepared)

    captured = {}

    def _resume(run_id, token, completion, services):
        captured["args"] = (run_id, token, completion)
        return still_suspended

    monkeypatch.setattr(mcp_discovery.resumable, "resume", _resume)

    result = mcp_discovery.tailor_record("run-1", "tok-1", json.dumps({"skills": {}}))

    assert captured["args"] == ("run-1", "tok-1", json.dumps({"skills": {}}))
    assert "jd.analyze" in result
    assert "run_id: run-1" in result
    assert "tailor_record(run_id=" in result


def test_tailor_record_reports_a_review_url_when_a_real_tailor_run_finishes(monkeypatch):
    row = _run_row("run-1", 4242, pipeline="tailor_resume")
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")

    finished = resumable.Finished(run_id="run-1", context=object())
    monkeypatch.setattr(mcp_discovery.resumable, "resume", lambda *a, **k: finished)

    result = mcp_discovery.tailor_record("run-1", "tok", "{}")

    assert "finished" in result
    assert "https://app.example.com/tailor/run/run-1" in result
    assert "publish" in result


def test_tailor_record_renders_a_diff_when_a_preview_run_finishes(monkeypatch):
    row = _run_row("run-2", 4242, pipeline="tailor_preview", context={"request": {"discovered_role_id": 7}})
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)

    class _FakeContext:
        original_resume_text = "line one\nline two\n"
        resume_text = "line one\nline two\n"
        tailored_resume = "line one\nline TWO, improved\n"

    finished = resumable.Finished(run_id="run-2", context=_FakeContext())
    monkeypatch.setattr(mcp_discovery.resumable, "resume", lambda *a, **k: finished)

    result = mcp_discovery.tailor_record("run-2", "tok", "{}")

    assert "Proposed changes for role 7" in result
    assert "-line two" in result
    assert "+line TWO, improved" in result
    assert "nothing was written or published" in result
    assert "/tailor/run/" not in result  # no browser page for a preview run


def test_tailor_record_surfaces_a_run_id_mismatch(monkeypatch):
    row = _run_row("run-1", 4242)
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)

    def _resume(*a, **k):
        raise resumable.WrongRun("prepare_token does not match the pending completion for run 'run-1'")

    monkeypatch.setattr(mcp_discovery.resumable, "resume", _resume)

    result = mcp_discovery.tailor_record("run-1", "tok", "{}")

    assert "Not recorded" in result
    assert "does not match" in result


def test_tailor_record_surfaces_completion_invalid(monkeypatch):
    row = _run_row("run-1", 4242)
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)

    def _resume(*a, **k):
        raise CompletionInvalid("missing key 'fit_score'")

    monkeypatch.setattr(mcp_discovery.resumable, "resume", _resume)

    result = mcp_discovery.tailor_record("run-1", "tok", "{}")

    assert "Not recorded" in result
    assert "missing key" in result


def test_tailor_record_refuses_a_run_owned_by_someone_else(monkeypatch):
    # Mechanism check: ownership is checked BEFORE resumable.resume is ever
    # reached -- if it weren't, this raises and fails the test.
    row = _run_row("run-1", 99999)
    monkeypatch.setattr(mcp_discovery.resumable, "get_run", lambda run_id: row)

    def _must_not_resume(*a, **k):
        raise AssertionError("resumable.resume must never be called for a run this user does not own")

    monkeypatch.setattr(mcp_discovery.resumable, "resume", _must_not_resume)

    result = mcp_discovery.tailor_record("run-1", "tok", "{}")

    assert "No tailor run" in result


# ---------------------------------------------------------------------------
# tailor_dry_run -- multi-turn preview, a real rewrite, writes nothing
# ---------------------------------------------------------------------------


def test_tailor_dry_run_reports_no_role(monkeypatch):
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: None))

    result = mcp_discovery.tailor_dry_run(999)

    assert result == "No role 999."


def test_tailor_dry_run_refuses_a_dismissed_role(monkeypatch):
    role = _role(7, inbox_state="dismissed")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    result = mcp_discovery.tailor_dry_run(7)

    assert "Restore this role" in result


def test_tailor_dry_run_refuses_a_role_with_no_jd_text(monkeypatch):
    role = _role(7, raw_text="")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    result = mcp_discovery.tailor_dry_run(7)

    assert "no stored job description" in result


def test_tailor_dry_run_returns_run_id_and_the_first_question_with_no_url(monkeypatch):
    role = _role(7, raw_text="Build our event pipeline.")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))
    monkeypatch.setattr(mcp_discovery.settings, "frontend_url", "https://app.example.com")

    prepared = _prepared(120, task_id="resume.parse")
    suspended = resumable.Suspended(run_id="run-preview-1", prepared_task=prepared)
    monkeypatch.setattr(
        mcp_discovery.resumable, "start_tailor_preview", lambda request, services, user_id=None: suspended
    )

    result = mcp_discovery.tailor_dry_run(7)

    assert "resume.parse" in result
    assert "run_id: run-preview-1" in result
    assert "tailor_record(run_id='run-preview-1'" in result
    assert "url:" not in result  # no browser page for a preview run
    assert "dry-run preview" in result


def test_tailor_dry_run_builds_the_tailor_request_from_the_role(monkeypatch):
    role = _role(
        7,
        company="Acme",
        job_title="Staff Eng",
        raw_text="Build the event pipeline.",
        apply_url="https://acme.example.com/apply",
    )
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    captured = {}

    def _start_preview(request, services, user_id=None):
        captured["request"] = request
        captured["user_id"] = user_id
        return resumable.Suspended(run_id="run-1", prepared_task=_prepared(50, task_id="resume.parse"))

    monkeypatch.setattr(mcp_discovery.resumable, "start_tailor_preview", _start_preview)

    mcp_discovery.tailor_dry_run(7)

    request = captured["request"]
    assert request.jd_text == "Build the event pipeline."
    assert request.company == "Acme"
    assert request.job_title == "Staff Eng"
    assert request.job_url == "https://acme.example.com/apply"
    assert request.discovered_role_id == 7
    assert request.local_user_id == 4242
    assert captured["user_id"] == 4242


def test_tailor_dry_run_never_marks_the_role_opened_in_tailor(monkeypatch):
    # Mechanism check: unlike tailor_start, a preview must not touch the
    # "opened in tailor" bookkeeping -- if it did, this raises.
    role = _role(7, raw_text="Build our event pipeline.")
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))
    suspended = resumable.Suspended(run_id="run-1", prepared_task=_prepared(50, task_id="resume.parse"))
    monkeypatch.setattr(
        mcp_discovery.resumable, "start_tailor_preview", lambda request, services, user_id=None: suspended
    )

    def _must_not_mark(*a, **k):
        raise AssertionError("tailor_dry_run must never call mark_discovered_role_opened_in_tailor_for_user")

    monkeypatch.setattr(mcp_discovery, "mark_discovered_role_opened_in_tailor_for_user", _must_not_mark)

    mcp_discovery.tailor_dry_run(7)


def test_tailor_dry_run_renders_the_diff_directly_on_the_rare_no_suspend_finish(monkeypatch):
    role = _role(7)
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    class _FakeContext:
        original_resume_text = "same\n"
        resume_text = "same\n"
        tailored_resume = "same\n"

    finished = resumable.Finished(run_id="run-done", context=_FakeContext())
    monkeypatch.setattr(
        mcp_discovery.resumable, "start_tailor_preview", lambda request, services, user_id=None: finished
    )

    result = mcp_discovery.tailor_dry_run(7)

    assert "Proposed changes for role 7" in result
    assert "No differences" in result


def test_tailor_dry_run_surfaces_resume_unavailable(monkeypatch):
    role = _role(7)
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    def _raise(*a, **k):
        raise mcp_discovery.ResumeUnavailable("no resume configured", code="no_resume_configured")

    monkeypatch.setattr(mcp_discovery.resumable, "start_tailor_preview", _raise)

    result = mcp_discovery.tailor_dry_run(7)

    assert "Cannot start" in result
    assert "no resume configured" in result


# ---------------------------------------------------------------------------
# tailor_dry_run -- real end-to-end preview via suspend/resume, writes nothing
#
# Unlike the unit tests above (which stub `resumable.start_tailor_preview`
# entirely), this drives the REAL resumable machinery -- the real
# `TAILOR_PREVIEW_STEPS` pipeline, the real agents underneath it -- with only
# the model completions faked, the same discipline
# `tests/test_resumable_pipeline.py` uses for the full tailor pipeline. Only
# this test can prove the coordinator's fix actually holds: that a genuine
# tailoring pass runs end to end and STILL never reaches `build_strategy` or
# anything past it.
# ---------------------------------------------------------------------------

from resume_agent.services.llm_service import LLMService  # noqa: E402
from resume_agent.storage.cache_store import get_cache_store  # noqa: E402

_PREVIEW_RESUME_TEXT = (
    "Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "Experience:\n"
    "- Staff Engineer, Example Corp (2019-2024): built event-driven services "
    "in Python on Kafka and AWS.\n\n"
    "Skills: Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

_PREVIEW_JD_TEXT = (
    "We are hiring a Senior Backend Engineer to build distributed systems in "
    "Python. Required: Python, distributed systems, AWS. Preferred: Kafka, "
    "Kubernetes.\n"
)

_PREVIEW_RESUME_PARSE_JSON = {
    "skills": {
        "programming_languages": ["Python"],
        "frameworks": [],
        "tools": [],
        "databases": ["PostgreSQL"],
        "cloud_platforms": ["AWS"],
        "testing_tools": [],
        "other_technologies": ["Kafka", "Kubernetes"],
        "methodologies": [],
    },
    "experience": {
        "total_years": 5,
        "years_mentioned": ["2019-2024"],
        "job_titles": ["Staff Engineer"],
        "companies": ["Example Corp"],
        "summary": "Staff engineer building event-driven backend services.",
    },
    "education": [],
}

_PREVIEW_JD_ANALYZE_JSON = {
    "requirements": {
        "required_skills": ["Python", "distributed systems", "AWS"],
        "preferred_skills": ["Kafka", "Kubernetes"],
        "required_experience_years": 4,
        "required_education": [],
    },
    "responsibilities": ["Build distributed backend services"],
    "technologies": {"technologies": ["Python"], "tools": [], "frameworks": []},
    "role_info": {
        "job_title": "Senior Backend Engineer",
        "company": "Acme Corp",
        "role_type": "Full-time",
        "location": "Remote",
        "industry": "Software",
        "team_size": "8",
        "summary": "Own backend services end to end.",
    },
}

_PREVIEW_FIT_EVALUATE_JSON = {
    "fit_score": 8,
    "should_apply": True,
    "confidence": 0.85,
    "recommendations": ["Emphasise Kafka experience"],
    "matching_areas": ["Python: 5 years building backend services"],
    "missing_areas": ["No explicit distributed-systems keyword"],
}

_PREVIEW_TAILORED_RESUME_TEXT = (
    "# Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "# Professional Experience\n"
    "**Staff Engineer**, Example Corp (2019-2024)\n"
    "- Built event-driven backend services in Python on Kafka and AWS, "
    "leading distributed pipeline work.\n\n"
    "# Skills\n"
    "Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

_PREVIEW_CANNED = {
    "resume.parse": _PREVIEW_RESUME_PARSE_JSON,
    "jd.analyze": _PREVIEW_JD_ANALYZE_JSON,
    "fit.evaluate": _PREVIEW_FIT_EVALUATE_JSON,
}


def _preview_text_for(task_id: str) -> str:
    if task_id in _PREVIEW_CANNED:
        return json.dumps(_PREVIEW_CANNED[task_id])
    if task_id.startswith("tailor."):
        return _PREVIEW_TAILORED_RESUME_TEXT
    raise AssertionError(f"no canned answer for task_id {task_id!r} in this test")


def _drive_tailor_tool(first_result: str, *, requested: list | None = None) -> str:
    """Answer every suspended tailor_start/tailor_dry_run exchange via tailor_record, to a final result."""
    result = first_result
    while result.startswith("task:"):
        task_id = re.match(r"task: (\S+)", result).group(1)
        token = re.search(r"prepare_token: (\S+)", result).group(1)
        run_id = re.search(r"run_id: (\S+)", result).group(1)
        if requested is not None:
            requested.append(task_id)
        result = mcp_discovery.tailor_record(run_id, token, _preview_text_for(task_id))
    return result


def _real_llm_service_for_prepare_only() -> LLMService:
    """A network-free `LLMService` -- used only for `prepare_task`, never `.invoke()`."""
    return LLMService(provider_type="openai", model_name="dummy", api_key="x")


def test_tailor_dry_run_runs_a_real_preview_via_suspend_resume_and_writes_nothing(monkeypatch):
    """The coordinator's fix, proven end to end: `tailor_dry_run` drives a REAL
    tailoring pass (resume.parse -> jd.analyze -> fit.evaluate -> tailor.medium)
    through genuine suspend/resume, and still never reaches any persistence
    path a full tailor run would hit -- proven by patching every such path to
    raise and driving the run to completion anyway, not by the absence of an
    exception with nothing actually exercised.
    """
    get_cache_store().clear_all()
    monkeypatch.setattr(
        "resume_agent.services.resume_source.load_resume_text", lambda *a, **k: _PREVIEW_RESUME_TEXT
    )
    monkeypatch.setattr(
        "resume_agent.services.resume_source.resume_source_cache_key", lambda *a, **k: "preview-test-cache-key"
    )
    monkeypatch.setattr("resume_agent.services.profile_context_service.load_profile_context", lambda user_id: None)
    monkeypatch.setattr(mcp_discovery, "get_llm_service", _real_llm_service_for_prepare_only)

    role = _role(
        7,
        company="Acme Corp",
        job_title="Senior Backend Engineer",
        raw_text=_PREVIEW_JD_TEXT,
        apply_url="https://acme.example.com/apply",
    )
    monkeypatch.setattr(mcp_discovery, "_service", lambda: _StubService(get_role_detail=lambda u, r: role))

    def _must_not_call(name):
        def _raise(*args, **kwargs):
            raise AssertionError(f"tailor_dry_run must never reach {name}")

        return _raise

    # Nothing on the discovered role or the strategy brief tables.
    monkeypatch.setattr(
        mcp_discovery,
        "mark_discovered_role_opened_in_tailor_for_user",
        _must_not_call("mark_discovered_role_opened_in_tailor_for_user"),
    )
    monkeypatch.setattr(
        mcp_discovery, "save_or_merge_discovered_role_for_user", _must_not_call("save_or_merge_discovered_role_for_user")
    )
    monkeypatch.setattr(
        "resume_agent.services.strategy_brief_service.StrategyBriefService.persist_brief",
        _must_not_call("StrategyBriefService.persist_brief"),
    )
    monkeypatch.setattr(
        "resume_agent.storage.user_store.link_discovered_role_strategy_brief_for_user",
        _must_not_call("link_discovered_role_strategy_brief_for_user"),
    )
    monkeypatch.setattr(
        "resume_agent.storage.user_store.add_job_strategy_event_for_user",
        _must_not_call("add_job_strategy_event_for_user"),
    )
    # And, explicitly, the Google client itself -- both ways a doc gets written.
    monkeypatch.setattr(
        "resume_agent.storage.google_docs.write_to_google_doc", _must_not_call("google_docs.write_to_google_doc")
    )
    monkeypatch.setattr(
        "resume_agent.storage.google_docs.create_google_doc_in_folder",
        _must_not_call("google_docs.create_google_doc_in_folder"),
    )

    requested: list = []
    first = mcp_discovery.tailor_dry_run(7)
    result = _drive_tailor_tool(first, requested=requested)

    # Mechanism check: a real tailoring rewrite was actually asked for, and
    # nothing past it -- no strategy brief, no humanize, no ATS score.
    assert requested == ["resume.parse", "jd.analyze", "fit.evaluate", "tailor.medium"]

    assert "Proposed changes for role 7" in result
    assert "nothing was written or published" in result
    # The diff reflects the REAL fed-back tailoring completion, not a
    # placeholder or an invented one.
    assert "leading distributed pipeline work" in result
