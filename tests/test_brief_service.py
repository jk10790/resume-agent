"""Tests for BriefService (WP3, docs/northstar_implementation_plan.md).

Storage fixtures follow the pattern `tests/test_northstar_schema.py` documents:
`tests/conftest.py` points `user_store.DB_PATH` at a session-scoped temp sqlite
file. `north_star_briefs` and `brief_edit_proposals` are not in conftest's
per-test cleanup list, so every test here creates its own user (unique
`google_sub`) rather than relying on an empty table.

No test in this file calls a real model. `FakeLLMService.run_task` is a bare
`Mock` (return value / non-call is asserted per test); `FakeLLMService.
prepare_task` uses the *real* task-registry rendering and the real
`build_prepared_task`, so `prepare_token`s round-trip through the real
`accept_completion` exactly as production does -- rendering and HMAC signing
happen locally, no network call is made anywhere in that path.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List
from unittest.mock import Mock, patch

import pytest

from resume_agent.llm.session_executor import build_prepared_task
from resume_agent.llm.tasks import get_task
from resume_agent.services.brief_service import (
    BriefError,
    BriefService,
    evaluate_hard_filters,
    filter_roles,
)
from resume_agent.storage import user_store


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _make_user() -> Dict[str, Any]:
    suffix = _uniq("brief-user")
    return user_store.upsert_google_user(
        google_sub=suffix,
        email=f"{suffix}@example.com",
        name="Brief Test User",
        picture_url=None,
    )


class FakeLLMService:
    def __init__(self):
        self.run_task = Mock()
        self.prepare_task_calls: List[tuple] = []

    def prepare_task(self, task_id: str, **variables: Any):
        self.prepare_task_calls.append((task_id, variables))
        task = get_task(task_id)
        messages = task.render(**variables)
        return build_prepared_task(task, messages)


# ---------------------------------------------------------------------------
# The exact brief from docs/northstar_agentic_discovery.md section 5
# ---------------------------------------------------------------------------

BRIEF_YAML = """\
level:
  floor: staff
  ladder: ic
  rationale: "Leaving over growth ceiling; lateral Senior wastes the move."
domain:
  core: [event-driven, kafka, distributed-systems, java, aws]
  must_be_central: true
product_context:
  shapes: [two-sided-marketplace, matching, dispatch, routing, entitlements]
  test: "backend is the product, not a cost center"
scope:
  signals: [rfc, cross-team architecture, mentoring without headcount]
tooling_culture:
  requires: [claude-code, cursor, ai-assisted-dev-normalized]
  evidence_required: true
location:
  remote_first: hard
  onsite_ok: [ashburn-va, dc-metro]
  note: "local base is clearance-gated contractors"
immigration:
  h1b_transfer: required
  cap_exempt_ok: true
  i140_porting: strong_bonus
interview:
  want: [practical-repo-coding, ai-allowed-and-evaluated, architecture-deep-dive]
  avoid: [two-leetcode-mediums, take-home-over-4h, algorithm-recall]
constraints:
  named_tension: "candidate-friendly loops <-> settled sponsorship"
  intersection_watchlist: [netflix, stripe, datadog, shopify, gitlab]
"""

# A realistic brief.compile response for the brief above, hand-built to follow
# every rule in resume_agent/prompts/library/brief.compile.md (title fragments
# are literal lowercase text a posting title would contain; hard/bonus split
# matches "hard" vs the brief's bonus fields; the H-1B/interview tension is
# recorded rather than resolved).
COMPILE_PAYLOAD: Dict[str, Any] = {
    "role_families": ["platform_infrastructure", "software_engineering"],
    "seniority": "staff",
    "title_positive": ["staff", "principal", "lead"],
    "title_negative": ["manager", "director", "head of"],
    "remote_modes": ["remote"],
    "include_locations": ["ashburn-va", "dc-metro"],
    "exclude_locations": [],
    "must_have_keywords": ["kafka", "distributed systems", "event-driven"],
    "avoid_keywords": [],
    "hard_filters": [
        {
            "clause": "level.floor: staff, ladder: ic -- reject management titles and lateral Senior moves",
            "test": "reject roles below Staff level or on the people-management ladder",
        },
        {
            "clause": "domain.core must be central, not a footnote",
            "test": "reject roles where distributed systems/Kafka work is peripheral",
        },
        {
            "clause": "location.remote_first hard; onsite_ok Ashburn VA / DC metro only",
            "test": "reject roles outside remote or the DC metro area",
        },
        {
            "clause": "immigration.h1b_transfer required",
            "test": "reject roles whose employer cannot support an H-1B transfer",
        },
    ],
    "scoring_emphasis": [
        {
            "clause": "product_context.shapes: two-sided marketplace, matching, dispatch, routing, entitlements",
            "weight": "high",
        },
        {"clause": "tooling_culture requires AI-assisted dev normalized", "weight": "medium"},
    ],
    "research_questions": [
        {
            "question": "Does the team use Claude Code or Cursor as a normalized part of the workflow?",
            "answerable_from": "engineering blog or careers page",
        },
        {
            "question": "Does the interview loop avoid two LeetCode-medium rounds?",
            "answerable_from": "Glassdoor/Blind interview reports",
        },
    ],
    "core_domain": "Event-driven distributed backend systems (Kafka, Java, AWS) that are the product, not a cost center.",
    "centrality_test": "The role's core responsibilities are building or operating event-driven distributed systems, not a passing mention of Kafka.",
    "unresolved_tensions": ["candidate-friendly loops <-> settled sponsorship"],
}

SENIOR_ROLE = {
    "job_title": "Senior Backend Engineer",
    "company": "Foo Corp",
    "location": "Remote",
    "remote_mode": "remote",
    "raw_text": "Build distributed systems with Kafka and Java on AWS. Event-driven architecture.",
}

MANAGER_ROLE = {
    "job_title": "Engineering Manager, Distributed Systems",
    "company": "Bar Inc",
    "location": "Ashburn, VA",
    "remote_mode": "onsite",
    "raw_text": "Lead a team building Kafka-based event-driven distributed systems on AWS with Java.",
}

STAFF_ROLE = {
    "job_title": "Staff Software Engineer, Distributed Systems",
    "company": "Baz LLC",
    "location": "Remote",
    "remote_mode": "remote",
    "raw_text": "Own the Kafka event-driven distributed systems platform in Java on AWS. Fully remote.",
}

# Staff-titled and otherwise clean, but the location is neither remote nor in
# include_locations -- must be rejected by the *location* clause specifically,
# not the level clause, to prove _find_clause doesn't collapse every
# rejection onto whichever hard_filters entry sorts first.
OUT_OF_ZONE_STAFF_ROLE = {
    "job_title": "Staff Backend Engineer, Distributed Systems",
    "company": "Qux Corp",
    "location": "Austin, TX",
    "remote_mode": "",
    "raw_text": "Own the Kafka event-driven distributed systems platform in Java on AWS.",
}

LEVEL_CLAUSE = COMPILE_PAYLOAD["hard_filters"][0]["clause"]
LOCATION_CLAUSE = COMPILE_PAYLOAD["hard_filters"][2]["clause"]


# ---------------------------------------------------------------------------
# Acceptance criterion 1: compiling the doc's brief rejects/accepts as stated
# ---------------------------------------------------------------------------


def test_compiling_the_northstar_brief_rejects_senior_and_manager_accepts_staff():
    llm = FakeLLMService()
    llm.run_task.return_value = COMPILE_PAYLOAD
    service = BriefService(llm)

    compiled = service.compile_brief(BRIEF_YAML)

    llm.run_task.assert_called_once()
    call_args = llm.run_task.call_args
    assert call_args.args[0] == "brief.compile"
    assert call_args.kwargs["brief_yaml"] == BRIEF_YAML

    senior_verdict = evaluate_hard_filters(compiled, SENIOR_ROLE)
    manager_verdict = evaluate_hard_filters(compiled, MANAGER_ROLE)
    staff_verdict = evaluate_hard_filters(compiled, STAFF_ROLE)

    # Senior: title_negative is ["manager", "director", "head of"] -- it does
    # NOT contain "senior", so this role can only be rejected by the
    # seniority-floor ordinal comparison (inferred "senior" band < required
    # "staff" band). Assert the reason text names that mechanism, not just
    # that some clause was returned, and that the clause is the exact level
    # clause -- not a loose substring hit against the domain/location/
    # immigration clauses.
    assert senior_verdict.accepted is False
    assert senior_verdict.clause == LEVEL_CLAUSE
    assert "below the required floor" in senior_verdict.reason
    assert "senior" in senior_verdict.reason.lower()

    # Manager: rejected via the title_negative fragment "manager", a
    # different mechanism than the Senior case above, but citing the same
    # underlying level/ladder clause.
    assert manager_verdict.accepted is False
    assert manager_verdict.clause == LEVEL_CLAUSE
    assert "matches excluded fragment 'manager'" in manager_verdict.reason

    assert staff_verdict.accepted is True
    assert staff_verdict.clause is None


def test_a_role_rejected_by_location_cites_the_location_clause_not_the_level_clause():
    llm = FakeLLMService()
    llm.run_task.return_value = COMPILE_PAYLOAD
    service = BriefService(llm)
    compiled = service.compile_brief(BRIEF_YAML)

    verdict = evaluate_hard_filters(compiled, OUT_OF_ZONE_STAFF_ROLE)

    assert verdict.accepted is False
    assert verdict.clause == LOCATION_CLAUSE
    assert verdict.clause != LEVEL_CLAUSE
    assert "location" in verdict.reason.lower()


def test_filter_roles_batches_the_same_roles_with_correct_clause_per_rejection():
    llm = FakeLLMService()
    llm.run_task.return_value = COMPILE_PAYLOAD
    service = BriefService(llm)
    compiled = service.compile_brief(BRIEF_YAML)

    result = filter_roles(compiled, [SENIOR_ROLE, MANAGER_ROLE, STAFF_ROLE, OUT_OF_ZONE_STAFF_ROLE])

    assert [role["job_title"] for role in result["accepted"]] == [STAFF_ROLE["job_title"]]
    clauses_by_title = {entry["role"]["job_title"]: entry["clause"] for entry in result["rejected"]}
    assert clauses_by_title == {
        SENIOR_ROLE["job_title"]: LEVEL_CLAUSE,
        MANAGER_ROLE["job_title"]: LEVEL_CLAUSE,
        OUT_OF_ZONE_STAFF_ROLE["job_title"]: LOCATION_CLAUSE,
    }


def test_compiled_brief_builds_a_discover_search_criteria_from_the_compiled_fields():
    from resume_agent.services.discover_roles_service import DiscoverSearchCriteria

    llm = FakeLLMService()
    llm.run_task.return_value = COMPILE_PAYLOAD
    service = BriefService(llm)
    compiled = service.compile_brief(BRIEF_YAML)

    criteria = compiled.build_search_criteria()

    assert isinstance(criteria, DiscoverSearchCriteria)
    assert criteria.seniority == "staff"
    assert criteria.role_families == COMPILE_PAYLOAD["role_families"]
    assert criteria.must_have_keywords == COMPILE_PAYLOAD["must_have_keywords"]
    # Fields the dataclass has no room for are not silently dropped -- they
    # are still reachable on the CompiledBrief that produced these kwargs.
    assert compiled.hard_filters == COMPILE_PAYLOAD["hard_filters"]
    assert compiled.research_questions == COMPILE_PAYLOAD["research_questions"]


# ---------------------------------------------------------------------------
# Malformed input never silently compiles to empty (match-everything) criteria
# ---------------------------------------------------------------------------


def test_malformed_yaml_raises_before_spending_a_completion():
    llm = FakeLLMService()
    service = BriefService(llm)

    with pytest.raises(BriefError, match="not valid YAML"):
        service.compile_brief("level: {floor: staff")  # unclosed flow mapping

    llm.run_task.assert_not_called()


def test_non_mapping_yaml_raises_a_clear_error():
    service = BriefService(FakeLLMService())

    with pytest.raises(BriefError, match="mapping"):
        service.compile_brief("- just\n- a\n- list\n")


def test_compile_response_missing_a_required_key_raises_naming_it():
    llm = FakeLLMService()
    incomplete = dict(COMPILE_PAYLOAD)
    del incomplete["hard_filters"]
    llm.run_task.return_value = incomplete
    service = BriefService(llm)

    with pytest.raises(BriefError, match="hard_filters"):
        service.compile_brief(BRIEF_YAML)


def test_compile_response_that_is_not_an_object_raises():
    llm = FakeLLMService()
    llm.run_task.return_value = ["not", "an", "object"]
    service = BriefService(llm)

    with pytest.raises(BriefError):
        service.compile_brief(BRIEF_YAML)


# ---------------------------------------------------------------------------
# Acceptance criterion 2: accepting a proposal creates version N+1, leaves N
# ---------------------------------------------------------------------------


def test_accepting_a_proposal_creates_version_n_plus_1_and_leaves_n_readable():
    user = _make_user()
    service = BriefService(FakeLLMService())

    v1 = service.save_new_version(user["id"], BRIEF_YAML)
    assert v1["version"] == 1
    service.accept_version(user["id"], 1)

    proposal = user_store.create_brief_proposal(
        user_id=user["id"],
        brief_id=v1["id"],
        diff_yaml="domain:\n  avoid: [fintech]\n",
        rationale="You have dismissed three fintech roles citing domain mismatch.",
        evidence=[{"role": "Foo — SWE", "reason": "fintech domain"}],
    )

    merged_yaml = BRIEF_YAML + "\ndomain_avoid: [fintech]\n"
    result = service.accept_proposal(user["id"], proposal["id"], merged_yaml)

    assert result["proposal"]["status"] == "accepted"
    assert result["brief"]["version"] == 2
    assert result["brief"]["body_yaml"] == merged_yaml

    # Version 1 is untouched and still readable.
    original = service.get_brief_version(user["id"], 1)
    assert original["body_yaml"] == BRIEF_YAML
    assert original["accepted_at"] is not None

    versions = service.list_brief_versions(user["id"])
    assert {row["version"] for row in versions} == {1, 2}


def test_rejecting_a_proposal_never_creates_a_new_version():
    user = _make_user()
    service = BriefService(FakeLLMService())
    v1 = service.save_new_version(user["id"], BRIEF_YAML)

    proposal = user_store.create_brief_proposal(
        user_id=user["id"],
        brief_id=v1["id"],
        diff_yaml="domain:\n  avoid: [fintech]\n",
        rationale="rationale",
        evidence=[],
    )

    with patch.object(user_store, "save_brief", side_effect=AssertionError("save_brief must not run on rejection")):
        decided = service.reject_proposal(proposal["id"])

    assert decided["status"] == "rejected"
    assert service.list_brief_versions(user["id"]) == [v1]


# ---------------------------------------------------------------------------
# Acceptance criterion 3: no write to a brief without an accepted proposal
# ---------------------------------------------------------------------------


def test_dismissal_flow_never_reaches_save_brief_even_when_a_proposal_is_raised():
    user = _make_user()
    llm = FakeLLMService()
    llm.run_task.return_value = {
        "has_proposal": True,
        "diff_yaml": "domain:\n  avoid: [fintech]\n",
        "rationale": "Three dismissals cited fintech domain mismatch.",
        "evidence": [{"role": "A — SWE", "reason": "fintech domain", "dismissed_at": "2026-08-01"}],
    }
    service = BriefService(llm)

    # Create the brief row with the real save_brief *before* patching it --
    # the dismissal-handling path itself must never call save_brief.
    v1 = service.save_new_version(user["id"], BRIEF_YAML)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch", "dismissed_at": "2026-08-01"},
        {"company": "B", "title": "SWE II", "reason": "fintech domain mismatch", "dismissed_at": "2026-08-02"},
        {"company": "C", "title": "Backend Eng", "reason": "fintech domain mismatch", "dismissed_at": "2026-08-03"},
    ]

    with patch.object(
        user_store, "save_brief", side_effect=AssertionError("save_brief is not reachable from dismissal handling")
    ):
        proposal = service.propose_brief_edit(user["id"], v1["id"], BRIEF_YAML, dismissals)

    assert proposal is not None
    assert proposal["status"] == "proposed"
    assert proposal["diff_yaml"] == "domain:\n  avoid: [fintech]\n"

    # The proposal really was persisted (the patch only blocked save_brief).
    stored = user_store.list_brief_proposals(user["id"])
    assert any(row["id"] == proposal["id"] for row in stored)


def test_dismissal_flow_below_threshold_makes_no_write_either():
    user = _make_user()
    llm = FakeLLMService()
    llm.run_task.return_value = {"has_proposal": True, "diff_yaml": "x: 1\n", "rationale": "r", "evidence": []}
    service = BriefService(llm)
    v1 = service.save_new_version(user["id"], BRIEF_YAML)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch"},
        {"company": "B", "title": "SWE II", "reason": "fintech domain mismatch"},
    ]

    with patch.object(user_store, "save_brief", side_effect=AssertionError("must not run")), patch.object(
        user_store, "create_brief_proposal", side_effect=AssertionError("must not run below threshold")
    ):
        result = service.propose_brief_edit(user["id"], v1["id"], BRIEF_YAML, dismissals)

    assert result is None


# ---------------------------------------------------------------------------
# Acceptance criterion 4: fewer than three dismissals -> no proposal, no call
# ---------------------------------------------------------------------------


def test_two_matching_dismissals_makes_no_model_call_headless():
    llm = FakeLLMService()
    llm.run_task.side_effect = AssertionError("run_task must not be called below the dismissal threshold")
    service = BriefService(llm)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch"},
        {"company": "B", "title": "SWE II", "reason": "fintech domain mismatch"},
    ]

    result = service.propose_brief_edit(user_id=1, brief_id=1, body_yaml=BRIEF_YAML, dismissals=dismissals)

    assert result is None


def test_two_matching_dismissals_makes_no_model_call_session_path():
    llm = FakeLLMService()
    service = BriefService(llm)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch"},
        {"company": "B", "title": "SWE II", "reason": "fintech domain mismatch"},
    ]

    prepared = service.prepare_propose_brief_edit(BRIEF_YAML, dismissals)

    assert prepared is None
    assert llm.prepare_task_calls == []


def test_three_dismissals_with_different_reasons_do_not_qualify():
    llm = FakeLLMService()
    llm.run_task.side_effect = AssertionError("run_task must not be called; no single reason reached threshold")
    service = BriefService(llm)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch"},
        {"company": "B", "title": "SWE II", "reason": "onsite required"},
        {"company": "C", "title": "Backend Eng", "reason": "no visa sponsorship"},
    ]

    result = service.propose_brief_edit(user_id=1, brief_id=1, body_yaml=BRIEF_YAML, dismissals=dismissals)

    assert result is None


# ---------------------------------------------------------------------------
# Session path: prepare_task -> session model answers -> record_*
# ---------------------------------------------------------------------------


def test_session_compile_round_trip_persists_onto_the_existing_version():
    user = _make_user()
    llm = FakeLLMService()
    service = BriefService(llm)

    version_row = service.save_new_version(user["id"], BRIEF_YAML)
    prepared = service.prepare_compile_brief(BRIEF_YAML)

    assert prepared.task_id == "brief.compile"
    assert BRIEF_YAML in prepared.human

    completion_text = json.dumps(COMPILE_PAYLOAD)
    result = service.record_compiled_brief(
        prepared.prepare_token, completion_text, user_id=user["id"], version=version_row["version"]
    )

    assert result["compiled"].seniority == "staff"
    stored = service.get_brief_version(user["id"], version_row["version"])
    assert stored["derived_criteria"]["seniority"] == "staff"
    assert stored["derived_criteria"]["hard_filters"] == COMPILE_PAYLOAD["hard_filters"]


def test_session_propose_diff_round_trip_persists_a_proposal_not_a_brief_write():
    user = _make_user()
    llm = FakeLLMService()
    service = BriefService(llm)
    v1 = service.save_new_version(user["id"], BRIEF_YAML)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch"},
        {"company": "B", "title": "SWE II", "reason": "fintech domain mismatch"},
        {"company": "C", "title": "Backend Eng", "reason": "fintech domain mismatch"},
    ]
    prepared = service.prepare_propose_brief_edit(BRIEF_YAML, dismissals)
    assert prepared is not None
    assert prepared.task_id == "brief.propose_diff"

    completion_text = json.dumps(
        {
            "has_proposal": True,
            "diff_yaml": "domain:\n  avoid: [fintech]\n",
            "rationale": "Three dismissals cited fintech domain mismatch.",
            "evidence": [{"role": "A — SWE", "reason": "fintech domain mismatch", "dismissed_at": ""}],
        }
    )

    with patch.object(
        user_store, "save_brief", side_effect=AssertionError("session propose path must not write the brief")
    ):
        proposal = service.record_brief_edit_proposal(
            prepared.prepare_token, completion_text, user_id=user["id"], brief_id=v1["id"]
        )

    assert proposal is not None
    assert proposal["status"] == "proposed"


def test_session_propose_diff_model_declines_returns_none():
    user = _make_user()
    llm = FakeLLMService()
    service = BriefService(llm)
    v1 = service.save_new_version(user["id"], BRIEF_YAML)

    dismissals = [
        {"company": "A", "title": "SWE", "reason": "fintech domain mismatch"},
        {"company": "B", "title": "SWE II", "reason": "fintech domain mismatch"},
        {"company": "C", "title": "Backend Eng", "reason": "fintech domain mismatch"},
    ]
    prepared = service.prepare_propose_brief_edit(BRIEF_YAML, dismissals)
    completion_text = json.dumps({"has_proposal": False, "diff_yaml": None, "rationale": "Not enough signal.", "evidence": []})

    proposal = service.record_brief_edit_proposal(
        prepared.prepare_token, completion_text, user_id=user["id"], brief_id=v1["id"]
    )

    assert proposal is None


def test_active_compiled_reads_the_persisted_criteria_without_a_model_call(monkeypatch):
    """The brief's hard filters must be enforceable on every sweep.

    `record_compiled_brief` already persists the compiled form, so enforcement
    needs no compile at search time.
    """
    from unittest.mock import Mock

    from resume_agent.services import brief_service as bs

    llm = Mock()
    service = bs.BriefService(llm_service=llm)
    monkeypatch.setattr(
        bs.user_store,
        "get_active_brief",
        # The real shape: what record_compiled_brief persisted, i.e. compiled.raw.
        lambda _uid: {"version": 3, "derived_criteria": COMPILE_PAYLOAD},
    )

    compiled = service.get_active_compiled(7)

    assert compiled is not None
    assert compiled.seniority == "staff"
    llm.run_task.assert_not_called()
    llm.prepare_task.assert_not_called()


def test_active_compiled_is_none_when_the_brief_was_never_compiled(monkeypatch):
    """A search must still run; it just cannot filter on uncompiled clauses."""
    from unittest.mock import Mock

    from resume_agent.services import brief_service as bs

    service = bs.BriefService(llm_service=Mock())
    monkeypatch.setattr(
        bs.user_store, "get_active_brief", lambda _uid: {"version": 1, "derived_criteria": {}}
    )

    assert service.get_active_compiled(7) is None


def test_active_compiled_survives_unreadable_criteria(monkeypatch):
    from unittest.mock import Mock

    from resume_agent.services import brief_service as bs

    service = bs.BriefService(llm_service=Mock())
    monkeypatch.setattr(
        bs.user_store,
        "get_active_brief",
        lambda _uid: {"version": 2, "derived_criteria": {"seniority": object()}},
    )

    assert service.get_active_compiled(7) is None


def test_a_brief_clause_actually_removes_roles_from_a_sweep(monkeypatch):
    """The point of the brief: a clause the user wrote drops roles.

    The compiled brief was previously stored and never consulted by a search,
    so "no management titles" shaped the query at most and filtered nothing.
    """
    from unittest.mock import Mock

    from resume_agent.services import brief_service as bs
    from resume_agent.services.discover_roles_service import (
        DiscoverRolesService,
        DiscoverSearchCriteria,
    )

    compiled = bs._compiled_brief_from_payload(COMPILE_PAYLOAD)

    service = DiscoverRolesService.__new__(DiscoverRolesService)
    service.cache = Mock(peek=Mock(return_value=None), sweep_expired=Mock(), put=Mock())
    service.provider = Mock(name_="test")
    service.ensure_available = lambda: None
    service._expiry = lambda _h: None
    service._query_cache_key = lambda *a: "k"
    service._rank_role = lambda role, n: (1.0, [], [])
    service._enrich_roles = lambda ranked: ranked
    service._search_ats_structured = lambda n: [
        {"job_title": "Staff Software Engineer", "company": "Acme", "raw_text": "kafka distributed systems"},
        {"job_title": "Engineering Manager", "company": "Acme", "raw_text": "lead a team"},
    ]
    monkeypatch.setattr(
        "resume_agent.services.discover_roles_service.save_or_merge_discovered_role_for_user",
        lambda _uid, role: {**role, "id": 1},
    )
    monkeypatch.setattr(
        "resume_agent.services.discover_roles_service.record_role_sighting", lambda *a, **k: None
    )

    criteria = DiscoverSearchCriteria(search_intent="staff backend", page_size=20)
    result = service.search_roles(1, criteria, compiled_brief=compiled)

    titles = [r["job_title"] for r in result["roles"]]
    assert "Staff Software Engineer" in titles
    assert "Engineering Manager" not in titles, "the brief's title_negative clause must drop it"
    assert any("Dropped 1 by your brief" in w for w in result["warnings"])


def test_a_sweep_without_a_brief_is_unfiltered(monkeypatch):
    from unittest.mock import Mock

    from resume_agent.services.discover_roles_service import (
        DiscoverRolesService,
        DiscoverSearchCriteria,
    )

    service = DiscoverRolesService.__new__(DiscoverRolesService)
    service.cache = Mock(peek=Mock(return_value=None), sweep_expired=Mock(), put=Mock())
    service.provider = Mock(name_="test")
    service.ensure_available = lambda: None
    service._expiry = lambda _h: None
    service._query_cache_key = lambda *a: "k"
    service._rank_role = lambda role, n: (1.0, [], [])
    service._enrich_roles = lambda ranked: ranked
    service._search_ats_structured = lambda n: [
        {"job_title": "Engineering Manager", "company": "Acme", "raw_text": "lead a team"},
    ]
    monkeypatch.setattr(
        "resume_agent.services.discover_roles_service.save_or_merge_discovered_role_for_user",
        lambda _uid, role: {**role, "id": 1},
    )
    monkeypatch.setattr(
        "resume_agent.services.discover_roles_service.record_role_sighting", lambda *a, **k: None
    )

    result = service.search_roles(1, DiscoverSearchCriteria(search_intent="anything", page_size=20))

    assert [r["job_title"] for r in result["roles"]] == ["Engineering Manager"]
    assert result["warnings"] == []
