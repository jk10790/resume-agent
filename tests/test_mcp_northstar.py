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

import asyncio
import json
import re

import pytest

from resume_agent.agent import mcp_discovery, tool_rendering
from resume_agent.llm.session_executor import CompletionInvalid, PreparedTask
from resume_agent.pipelines import resumable
from resume_agent.services.brief_service import BriefService
from resume_agent.services.discovery.company_resolver import ResolutionAttempt, ResolutionResult
from resume_agent.services.discovery.job_api_provider import PostingFetchBlocked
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
    def _continue(user_id, role_id, run_id, token, completion):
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
    def _continue(user_id, role_id, run_id, token, completion):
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
# plan_search -- elicitation path, degradation, and "never blocks"
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, supports_elicitation: bool):
        self._supports = supports_elicitation

    def check_client_capability(self, capability):
        return self._supports


class _FakeElicitResult:
    def __init__(self, action: str, data=None):
        self.action = action
        self.data = data


class _FakeCtx:
    def __init__(self, *, supports_elicitation: bool, elicit_result=None, elicit_error: Exception | None = None):
        self.session = _FakeSession(supports_elicitation)
        self._elicit_result = elicit_result
        self._elicit_error = elicit_error
        self.elicit_calls = 0

    async def elicit(self, message, schema):
        self.elicit_calls += 1
        if self._elicit_error:
            raise self._elicit_error
        return self._elicit_result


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


def test_plan_search_never_blocks_when_client_lacks_elicitation(monkeypatch):
    _stub_plan_dependencies(monkeypatch)
    ctx = _FakeCtx(supports_elicitation=False)

    result = asyncio.run(mcp_discovery.plan_search("find staff roles", ctx))

    assert ctx.elicit_calls == 0  # never attempted -- capability was checked first
    assert "Plan for: find staff roles" in result
    assert "does not support interactive approval" in result


def test_plan_search_uses_elicitation_when_supported_and_returns_the_approval(monkeypatch):
    _stub_plan_dependencies(monkeypatch)
    ctx = _FakeCtx(
        supports_elicitation=True,
        elicit_result=_FakeElicitResult("accept", data=type("D", (), {"approve": True, "adjustment": "drop hybrid roles"})()),
    )

    result = asyncio.run(mcp_discovery.plan_search("find staff roles", ctx))

    assert ctx.elicit_calls == 1
    assert "approved via elicitation" in result
    assert "drop hybrid roles" in result


def test_plan_search_degrades_when_elicitation_itself_fails(monkeypatch):
    _stub_plan_dependencies(monkeypatch)
    ctx = _FakeCtx(supports_elicitation=True, elicit_error=RuntimeError("client hung up"))

    result = asyncio.run(mcp_discovery.plan_search("find staff roles", ctx))

    assert ctx.elicit_calls == 1
    assert "elicitation failed" in result
    assert "client hung up" in result


def test_plan_search_names_the_brief_filters_when_one_is_active(monkeypatch):
    _stub_plan_dependencies(
        monkeypatch,
        brief_active={
            "version": 3,
            "derived_criteria": {"role_families": ["platform_infrastructure"], "seniority": "staff"},
        },
    )
    ctx = _FakeCtx(supports_elicitation=False)

    result = asyncio.run(mcp_discovery.plan_search("", ctx))

    assert "v3" in result
    assert "staff" in result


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
