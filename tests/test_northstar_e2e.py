"""The Definition-of-Done integration test (docs/northstar_implementation_plan.md):

    DISCOVER_PROVIDER=ats_api with no GROQ_API_KEY, no OPENAI_API_KEY and no
    ANTHROPIC_API_KEY set: search, triage, fit and tailor all complete through
    the session.

This is the only test in the suite that walks the §0 workflow
(docs/northstar_agentic_discovery.md) end to end with every hosted-provider
key genuinely unset, asserting the *exact* task ids the session was asked to
answer at each stage -- so a step that quietly self-degrades instead of
asking the session is a failure here, not a pass with nothing exercised.

Keylessness is enforced structurally, not by convention:

- `groq_api_key` / `openai_api_key` / `anthropic_api_key` are monkeypatched
  to `None` on the already-constructed `settings` singleton (the three env
  vars are also `delenv`'d, for a process that reads them fresh), and
  `llm_provider` is set to `"ollama"` -- the project's own designated
  headless fallback when no hosted key is configured (see the "Decisions
  already made" table: "Ollama stays as the headless executor"). This is the
  one `LLMService` this test builds without a dummy provider substituted in,
  and it is what the fit-gap section below deliberately fails through.
- Every operation in this test runs inside a `socket.socket` patch that
  raises immediately on any attempted connection -- the same technique
  `tests/test_session_executor.py` uses for its own no-network proof. A test
  that would pass with a live key or a reachable Ollama silently available
  proves nothing; this makes "no key, no network, no exception" the only way
  to pass.
- Search uses a fake ATS provider (feeds only -- no LLM has any role in
  retrieval) with `llm_service=None`, so role enrichment takes the
  deterministic fallback path and no model is asked anything.

What this test found, and what it does *not* paper over:

`DiscoverRolesService.prepare_role_fit` cannot complete keyless. Its own
docstring says so: `_fit_understanding_context` runs the pipeline's
`understand_inputs` step, which calls `services.llm_service.run_task(...)`
for `resume.parse` and `jd.analyze` -- real, blocking provider invocations,
not `prepare_task` renders -- before `fit.evaluate` is ever prepared for the
session to answer. `test_prepare_role_fit_cannot_complete_keyless` pins that
failure directly, against the real (settings-driven, keyless) `LLMService`,
with the network cut. The keyless path for a full fit evaluation is
`resume_agent.pipelines.resumable.start_fit`, which suspends on all three
calls in turn and is what the narrative test below actually drives.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from resume_agent.agent import mcp_discovery
from resume_agent.config import settings
from resume_agent.llm.pipeline import PipelineError
from resume_agent.pipelines import resumable
from resume_agent.pipelines.context import FitRequest, PipelineServices, TailorRequest
from resume_agent.services.discover_roles_service import DiscoverRolesService, DiscoverSearchCriteria
from resume_agent.services.llm_service import LLMService
from resume_agent.storage import user_store
from resume_agent.storage.cache_store import get_cache_store
from resume_agent.utils.exceptions import LLMError


# ---------------------------------------------------------------------------
# Fixture inputs. Same shapes tests/test_resumable_pipeline.py and
# tests/test_session_triage.py use, so a reader who knows those files
# recognises these immediately; kept self-contained here rather than
# imported, since this file is meant to stand alone as the DoD proof.
# ---------------------------------------------------------------------------

RESUME_TEXT = (
    "Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "Experience:\n"
    "- Staff Engineer, Example Corp (2019-2024): built event-driven services "
    "in Python on Kafka and AWS.\n\n"
    "Skills: Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

# Long enough (>= discover_min_extracted_text_chars, 350) to satisfy the ATS
# stub's own-body fast path (`_structured_from_ats_stub`) without ever
# falling back to `_structured_from_hit`, which would fetch the URL over the
# (blocked) network.
JD_TEXT = (
    "We are hiring a Senior Backend Engineer to build distributed systems in "
    "Python. Required: Python, distributed systems, AWS. Preferred: Kafka, "
    "Kubernetes. Responsibilities describe building and operating "
    "event-driven pipelines end to end, owning the Kafka topics that carry "
    "order events between services, and being the person on call when a "
    "partition rebalances badly. This is the centre of the job, not a "
    "footnote in the tech-stack list. " * 2
)

RESUME_PARSE_JSON: Dict[str, Any] = {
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

JD_ANALYZE_JSON: Dict[str, Any] = {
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

FIT_EVALUATE_JSON: Dict[str, Any] = {
    "fit_score": 8,
    "should_apply": True,
    "confidence": 0.85,
    "recommendations": ["Emphasise Kafka experience"],
    "matching_areas": ["Python: 5 years building backend services"],
    "missing_areas": ["No explicit distributed-systems keyword"],
}

STRATEGY_BUILD_BRIEF_JSON: Dict[str, Any] = {
    "archetype": "software_engineering",
    "target_alignment": "primary",
    "role_summary": "Strong backend match; lead with Kafka and AWS experience.",
    "gating_decision": "proceed",
    "requirement_evidence": [
        {
            "requirement": "Python",
            "status": "matched",
            "evidence": "Staff Engineer role built services in Python for five years",
            "source_section": "experience",
        }
    ],
    "gap_assessments": [],
    "positioning_strategy": ["Lead with distributed systems ownership"],
    "tailoring_directives": [
        {
            "id": "dir_1",
            "section": "summary",
            "action": "Foreground Kafka and AWS experience",
            "rationale": "Matches the role's preferred skills",
            "enabled": True,
        }
    ],
    "interview_seeds": ["Describe the Kafka pipeline you built"],
    "risk_notes": [],
}

# Deliberately consistent with RESUME_TEXT (same employer, years, skills), so
# the rules-based validator finds no unsupported claim and `enforce_grounding`
# never has a reason to call a model of its own.
TAILORED_RESUME_TEXT = (
    "# Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "# Professional Experience\n"
    "**Staff Engineer**, Example Corp (2019-2024)\n"
    "- Built event-driven backend services in Python on Kafka and AWS.\n\n"
    "# Skills\n"
    "Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

HUMANIZED_RESUME_TEXT = (
    "# Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "# Professional Experience\n"
    "**Staff Engineer**, Example Corp (2019-2024)\n"
    "- Built and operated event-driven backend services in Python, running on Kafka and AWS.\n\n"
    "# Skills\n"
    "Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

ATS_SCORE_JSON: Dict[str, Any] = {
    "format_score": 88,
    "content_score": 82,
    "recommendations": ["Lead with the Kafka pipeline work"],
}

_JSON_TASK_IDS = {
    "resume.parse",
    "jd.analyze",
    "fit.evaluate",
    "strategy.build_brief",
    "ats.score",
}


def _text_for(task_id: str) -> str:
    """The raw completion text a session would type back for `task_id`."""
    canned: Dict[str, Any] = {
        "resume.parse": RESUME_PARSE_JSON,
        "jd.analyze": JD_ANALYZE_JSON,
        "fit.evaluate": FIT_EVALUATE_JSON,
        "strategy.build_brief": STRATEGY_BUILD_BRIEF_JSON,
        "ats.score": ATS_SCORE_JSON,
    }
    if task_id in canned:
        return json.dumps(canned[task_id])
    if task_id == "resume.humanize":
        return HUMANIZED_RESUME_TEXT
    if task_id.startswith("tailor."):
        return TAILORED_RESUME_TEXT
    raise AssertionError(f"no canned session answer for task_id {task_id!r}")


def _blow_up_on_socket(*_args: Any, **_kwargs: Any):
    raise AssertionError(
        "a real network socket was opened -- the keyless workflow must never "
        "touch the network, only local storage and prepare_task rendering"
    )


class FakeATSProvider:
    """Tier A feed, faked: deterministic stub, no HTTP fetch, no model call.

    `search_roles` never calls this provider for anything but
    `fetch_stubs` -- the point WP6/§0 makes is that retrieval is
    "deterministic retrieval over ATS feeds", full stop.
    """

    name = "ats_api"
    catalog_hash = "northstar-e2e-fixture"

    def __init__(self, stubs: List[dict]):
        self._stubs = stubs

    def fetch_stubs(self, _criteria, max_results):
        return self._stubs[:max_results]


def _seed_stub() -> dict:
    return {
        "title": "Staff Backend Engineer, Event Platform",
        "url": "https://boards.example.com/acme/staff-backend-event-platform",
        "company": "Acme Corp",
        "location": "Remote - United States",
        "source_domain": "boards.example.com",
        "source_quality": "public_ats",
        "posted_at": "2026-08-30T12:00:00Z",
        "employment_type": "Full-time",
        "apply_url": "https://boards.example.com/acme/staff-backend-event-platform/apply",
        "description_text": JD_TEXT,
        "remote_mode": "remote",
        "matched_filters": ["software_engineering"],
        "req_id": "REQ-1001",
    }


@pytest.fixture(autouse=True)
def _clear_cache():
    get_cache_store().clear_all()
    yield


@pytest.fixture()
def keyless_settings(monkeypatch):
    """Structurally remove every hosted-provider key, and point discovery at
    the ATS provider -- the exact `DISCOVER_PROVIDER=ats_api` /
    unset-three-keys configuration the plan's Definition of Done names.

    Both the environment (for any code that reads `os.environ` directly) and
    the already-constructed `settings` singleton (which pydantic-settings
    read those env vars into once, at import time -- `delenv` alone would not
    change its already-populated fields) are cleared.

    `llm_provider` is set to `"ollama"`: with no hosted key configured, that
    is the project's own designated headless fallback (see the plan's
    "Decisions already made" table). Retries are capped at 1 and `time.sleep`
    is stubbed so the one place this test deliberately drives a real,
    keyless `LLMService` to a real failure (the fit-gap section) does not
    also pay the provider's exponential-backoff delay for it.
    """
    for var in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(settings, "groq_api_key", None)
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "anthropic_api_key", None)
    monkeypatch.setattr(settings, "llm_provider", "ollama")
    monkeypatch.setattr(settings, "llm_max_retries", 1)
    monkeypatch.setattr("resume_agent.services.llm_service.time.sleep", lambda *_a, **_k: None)

    monkeypatch.setattr(settings, "discover_provider", "ats_api")
    monkeypatch.setattr(settings, "discover_enabled", True)
    yield settings


@pytest.fixture(autouse=True)
def _stub_resume_loading(monkeypatch):
    """`load_resume` (pipelines/steps.py) reads from Google Drive by default,
    which this test has no session for and (with the network cut) could not
    reach anyway. Stubbed to a fixed resume text so the one failure this test
    proves in the fit-gap section is unambiguously the LLM call, not this
    unrelated I/O edge.
    """
    monkeypatch.setattr("resume_agent.services.resume_source.load_resume_text", lambda *_a, **_k: RESUME_TEXT)
    yield


def _user(sub: str) -> dict:
    return user_store.upsert_google_user(google_sub=sub, email=f"{sub}@example.com", name="North Star User", picture_url=None)


def _keyless_llm_service() -> LLMService:
    """The one real, settings-driven `LLMService` this test builds.

    Its provider is `OllamaProvider` (construction alone makes no network
    call -- see `resume_agent.services.llm_providers.OllamaProvider.__init__`,
    which only builds a `langchain_ollama.OllamaLLM` object). Everywhere this
    test uses it for `prepare_task` (rendering only, never `.invoke()`), it
    genuinely makes no network call, key or not. The one place this test
    calls something that *would* invoke it for real (`prepare_role_fit`) is
    exactly the gap being pinned, and the blocked socket is what turns that
    into an assertable failure instead of a hang against a maybe-absent
    local Ollama daemon.
    """
    return LLMService()


def _drive(
    result: resumable.RunResult,
    *,
    requested: List[str],
) -> resumable.Finished:
    """Answer every `Suspended` state with the session's canned completion,
    recording the exact task id asked for at each step, until the run
    finishes. A fresh `PipelineServices` (and fresh `LLMService`) is built
    for every `resume()` call, exactly as a real cross-process resume would.
    """
    while isinstance(result, resumable.Suspended):
        requested.append(result.prepared_task.task_id)
        text = _text_for(result.prepared_task.task_id)
        services = PipelineServices(llm_service=_keyless_llm_service(), google_services=None)
        result = resumable.resume(result.run_id, result.prepared_task.prepare_token, text, services)
    assert isinstance(result, resumable.Finished)
    return result


# ---------------------------------------------------------------------------
# The narrative test: search -> triage -> fit (gap, then the working path) ->
# tailor, all under one socket-level network block, all with the three keys
# genuinely unset.
# ---------------------------------------------------------------------------


def test_northstar_workflow_completes_with_no_hosted_key(keyless_settings):
    with patch("socket.socket", side_effect=_blow_up_on_socket):
        user = _user("northstar-e2e")

        # -- 1. Search: deterministic retrieval, no LLM touched at all -----
        #
        # `llm_service=None` forces `_enrich_roles` onto its deterministic
        # fallback path (`_fallback_enrichment`) -- there is no provider to
        # call even if a bug tried to. The fake provider serves the stub
        # in-process; `_structured_from_ats_stub` takes its body straight
        # from the stub (>= discover_min_extracted_text_chars), so no page
        # fetch is attempted either.
        search_service = DiscoverRolesService(provider=FakeATSProvider([_seed_stub()]), llm_service=None)
        criteria = DiscoverSearchCriteria(
            search_intent="distributed systems backend",
            role_families=["software_engineering"],
            seniority="staff",
        )
        search_result = search_service.search_roles(user["id"], criteria)

        assert search_result["result_source"] == "fresh_search"
        assert len(search_result["roles"]) == 1
        role = search_result["roles"][0]
        role_id = role["id"]
        assert role["company"] == "Acme Corp"
        assert role["fit_score"] is None  # nothing has judged it yet

        # -- 2. Triage: prompt out, session answers, verdict written -------
        keyless_llm = _keyless_llm_service()
        triage_service = DiscoverRolesService(provider=FakeATSProvider([]), llm_service=keyless_llm)

        prepared_triage = triage_service.prepare_triage(
            user["id"],
            [role_id],
            core_domain="Event-driven distributed backend systems",
            centrality_test="Responsibilities describe building or operating event pipelines.",
            llm_service=keyless_llm,
        )
        assert prepared_triage.task_id == "discover.triage"
        requested_triage = [prepared_triage.task_id]

        triage_completion = json.dumps(
            {
                "verdicts": [
                    {
                        "id": role_id,
                        "verdict": "core",
                        "quote": "Responsibilities describe building and operating event-driven pipelines end to end",
                        "reason": "Directly builds and owns the Kafka event pipeline",
                    }
                ]
            }
        )
        triage_result = triage_service.record_triage(user["id"], [role_id], prepared_triage.prepare_token, triage_completion)

        assert requested_triage == ["discover.triage"]
        assert triage_result["roles"][0]["triage_verdict"] == "core"
        stored_after_triage = user_store.get_discovered_role_for_user(user["id"], role_id)
        assert stored_after_triage["triage_verdict"] == "core"

        # -- 3. Fit -----------------------------------------------------
        #
        # 3a. The gap: `prepare_role_fit` cannot complete keyless. Its own
        # docstring says why -- `_fit_understanding_context` makes two real
        # `run_task` calls (resume.parse, jd.analyze) before `fit.evaluate`
        # is ever prepared for the session. With the hosted keys unset and
        # the network cut (standing in for "no Ollama reachable" -- the
        # exact condition the docstring names), those calls fail and this
        # method never gets as far as preparing anything. Pinned directly,
        # not inferred, so a future change to that scope line shows up here.
        fit_service = DiscoverRolesService(provider=FakeATSProvider([]), llm_service=keyless_llm)
        with pytest.raises(PipelineError) as excinfo:
            fit_service.prepare_role_fit(user["id"], role_id, llm_service=keyless_llm)
        assert excinfo.value.step == "understand_inputs"
        assert isinstance(excinfo.value.__cause__, LLMError)

        # 3b. The path that actually works keyless: the resumable spine.
        # Every completion -- including resume.parse and jd.analyze, the
        # two `prepare_role_fit` cannot get past -- is supplied by the
        # session, driven through `resumable.start_fit`/`resume`. Tied to
        # the exact role search found and triage approved, not a bare fixture.
        fit_request = FitRequest(
            jd_text=role["raw_text"],
            company=role["company"],
            job_title=role["job_title"],
            job_url=role.get("apply_url") or role.get("canonical_url"),
            resume_text=RESUME_TEXT,
            local_user_id=user["id"],
            discovered_role_id=role_id,
        )
        requested_fit: List[str] = []
        fit_result = _drive(
            resumable.start_fit(fit_request, PipelineServices(llm_service=keyless_llm, google_services=None)),
            requested=requested_fit,
        )
        assert requested_fit == ["resume.parse", "jd.analyze", "fit.evaluate"]
        assert fit_result.context.evaluation is not None
        assert fit_result.context.evaluation.score == FIT_EVALUATE_JSON["fit_score"]
        assert fit_result.context.evaluation.should_apply is True

        # -- 4. Tailor: the full pipeline via the resumable spine -----------
        #
        # `ResumeParserAgent`/`JDAnalyzerAgent` cache their own output by
        # input (resume_agent/utils/agent_cache.py), independent of the
        # resumable spine's own tape. The tailor run below shares this
        # role's exact jd_text/resume_text with the fit run just completed,
        # so without clearing that cache first, `understand_inputs` would
        # get a cache hit and never even render resume.parse/jd.analyze for
        # the session a second time -- silently shrinking the task list this
        # test asserts on next, for a reason that has nothing to do with
        # keylessness. Cleared here so the tailor stage genuinely re-asks,
        # matching tests/test_resumable_pipeline.py's own practice.
        get_cache_store().clear_all()
        tailor_request = TailorRequest(
            jd_text=role["raw_text"],
            company=role["company"],
            job_title=role["job_title"],
            job_url=role.get("apply_url") or role.get("canonical_url"),
            resume_text=RESUME_TEXT,
            local_user_id=user["id"],
            discovered_role_id=role_id,
            track_application=False,
        )
        requested_tailor: List[str] = []
        tailor_result = _drive(
            resumable.start_tailor(tailor_request, PipelineServices(llm_service=keyless_llm, google_services=None)),
            requested=requested_tailor,
        )

        assert requested_tailor == [
            "resume.parse",
            "jd.analyze",
            "fit.evaluate",
            "strategy.build_brief",
            "tailor.medium",
            "resume.humanize",
            "ats.score",
        ]

        context = tailor_result.context
        assert context.evaluation is not None
        assert context.evaluation.score == FIT_EVALUATE_JSON["fit_score"]
        assert context.strategy_brief is not None
        assert context.strategy_brief.archetype == STRATEGY_BUILD_BRIEF_JSON["archetype"]
        assert context.tailored_resume
        assert context.tailored_resume.strip() == HUMANIZED_RESUME_TEXT.strip()
        assert context.ats_score_object is not None
        assert "Lead with the Kafka pipeline work" in context.ats_score_object.recommendations
        assert context.validation is not None

        run_row = resumable.get_run(tailor_result.run_id)
        assert run_row["status"] == "completed"


# ---------------------------------------------------------------------------
# Focused supporting tests
# ---------------------------------------------------------------------------


def test_search_makes_no_network_call_and_no_model_call(keyless_settings):
    """Isolates claim 1 on its own: search is deterministic retrieval, full
    stop. A provider that raised on any call would fail this immediately.
    """

    class _ExplodingLLMService:
        def run_task(self, *_a, **_k):
            raise AssertionError("search must never call an LLM")

        def prepare_task(self, *_a, **_k):
            raise AssertionError("search must never call an LLM")

    user = _user("northstar-search-only")
    with patch("socket.socket", side_effect=_blow_up_on_socket):
        service = DiscoverRolesService(provider=FakeATSProvider([_seed_stub()]), llm_service=_ExplodingLLMService())
        result = service.search_roles(
            user["id"],
            DiscoverSearchCriteria(search_intent="distributed systems backend", role_families=["software_engineering"]),
        )
    assert len(result["roles"]) == 1


def test_prepare_role_fit_cannot_complete_keyless(keyless_settings):
    """The gap, isolated: with hosted keys unset and no network, `prepare_role_fit`
    fails before it ever renders `fit.evaluate` for the session -- exactly what
    its own docstring says, and exactly why the narrative test above uses
    `resumable.start_fit` for the actually-keyless fit path instead.
    """
    user = _user("northstar-fit-gap")
    service = DiscoverRolesService(provider=FakeATSProvider([]))
    role = user_store.save_or_merge_discovered_role_for_user(
        user["id"],
        {
            "canonical_url": "https://boards.example.com/fit-gap/1",
            "source_urls": ["https://boards.example.com/fit-gap/1"],
            "source_domain": "boards.example.com",
            "company": "Acme Corp",
            "job_title": "Staff Backend Engineer",
            "raw_text": JD_TEXT,
        },
    )
    keyless_llm = _keyless_llm_service()

    with patch("socket.socket", side_effect=_blow_up_on_socket):
        with pytest.raises(PipelineError) as excinfo:
            service.prepare_role_fit(user["id"], role["id"], llm_service=keyless_llm)

    assert excinfo.value.step == "understand_inputs"
    assert isinstance(excinfo.value.__cause__, LLMError)


def test_resumable_fit_and_tailor_never_invoke_a_real_provider(keyless_settings):
    """A second, narrower proof that the resumable spine's `LLMService` is
    never actually invoked: wrap its `.provider.invoke` so a call to it (as
    opposed to `prepare_task`, which never reaches the provider) fails the
    test outright, then drive a full fit run through it.
    """
    keyless_llm = _keyless_llm_service()

    def _must_not_invoke(*_a, **_k):
        raise AssertionError("resumable run invoked a real provider -- it must only ever prepare_task")

    keyless_llm.provider.invoke = _must_not_invoke

    with patch("socket.socket", side_effect=_blow_up_on_socket):
        requested: List[str] = []
        result = _drive(
            resumable.start_fit(
                FitRequest(jd_text=JD_TEXT, resume_text=RESUME_TEXT),
                PipelineServices(llm_service=keyless_llm, google_services=None),
            ),
            requested=requested,
        )
    assert requested == ["resume.parse", "jd.analyze", "fit.evaluate"]
    assert result.context.evaluation.score == FIT_EVALUATE_JSON["fit_score"]


def test_fit_prepare_and_fit_record_complete_keyless_through_the_mcp_tools(keyless_settings, monkeypatch):
    """Fix 2's own proof, at the actual MCP surface: `fit_prepare`/`fit_record`
    (`resume_agent.agent.mcp_discovery`) -- not just the lower-level
    `resumable.start_fit`/`resume` the narrative test above drives directly
    -- complete a full fit evaluation with every hosted-provider key
    genuinely unset and the network cut, the same no-key/no-socket proof
    the rest of this file holds every other stage of the workflow to.

    Before this fix, `fit_prepare` called `DiscoverRolesService.prepare_role_fit`,
    which `test_prepare_role_fit_cannot_complete_keyless` above pins as
    unable to get past `understand_inputs` keyless. This drives the actual
    tool a session calls, exactly as a session would -- reading the task_id
    and run_id off each response and calling `fit_record` back -- and shows
    it now reaches a persisted verdict instead of raising.
    """
    user = _user("northstar-mcp-fit-keyless")
    role = user_store.save_or_merge_discovered_role_for_user(
        user["id"],
        {
            "canonical_url": "https://boards.example.com/mcp-fit-keyless/1",
            "source_urls": ["https://boards.example.com/mcp-fit-keyless/1"],
            "source_domain": "boards.example.com",
            "company": "Acme Corp",
            "job_title": "Staff Backend Engineer",
            "raw_text": JD_TEXT,
        },
    )

    # The server's own llm_service wiring, with the configured provider
    # unbuildable: what a session sees when taut or its upstream key is missing.
    def _unbuildable(*args, **kwargs):
        raise LLMError("taut package not installed", provider="taut")

    monkeypatch.setattr("resume_agent.services.llm_service._default_llm_service", None)
    monkeypatch.setattr("resume_agent.services.llm_service.create_provider", _unbuildable)
    monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: user["id"])
    monkeypatch.setattr(
        mcp_discovery,
        "_service",
        lambda: DiscoverRolesService(
            provider=FakeATSProvider([]), llm_service=mcp_discovery._prepare_only_llm()
        ),
    )

    requested_tasks: List[str] = []
    with patch("socket.socket", side_effect=_blow_up_on_socket):
        response = mcp_discovery.fit_prepare(role["id"])
        for _ in range(6):  # generous bound; the real exchange is exactly 3 turns
            if response.startswith("fit recorded for"):
                break
            task_match = re.search(r"task: (\S+)", response)
            run_match = re.search(r"run_id: (\S+)", response)
            token_match = re.search(r"prepare_token: (\S+)", response)
            assert task_match and run_match and token_match, f"unexpected fit_prepare/fit_record shape: {response!r}"
            task_id = task_match.group(1)
            requested_tasks.append(task_id)
            response = mcp_discovery.fit_record(
                role["id"], run_match.group(1), token_match.group(1), _text_for(task_id)
            )
        else:
            raise AssertionError(f"fit exchange did not finish within 6 turns; last response: {response!r}")

    assert requested_tasks == ["resume.parse", "jd.analyze", "fit.evaluate"]
    assert response.startswith("fit recorded for")
    assert f"{FIT_EVALUATE_JSON['fit_score']}/10" in response
    assert "should_apply=True" in response

    # Mechanism check, not just a plausible-looking string: the same
    # persistence calls `record_role_fit`/`evaluate_role_fit` use actually
    # ran, and the stored row shows it.
    stored = user_store.get_discovered_role_for_user(user["id"], role["id"])
    assert stored["fit_score"] == FIT_EVALUATE_JSON["fit_score"]
    assert stored["fit_should_apply"] is True
    feedback = user_store.list_discovered_role_feedback_for_user(user["id"], role["id"])
    assert feedback[0]["decision"] == "fit_evaluated"
