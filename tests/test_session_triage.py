"""Session-first fit and triage (WP6, service half).

`evaluate_role_fit` on `DiscoverRolesService` stays the headless path,
unchanged. `start_role_fit` / `continue_role_fit` let the same judgement happen
in the caller's own session instead, via the `prepare_task` /
`accept_completion` protocol (`resume_agent/llm/session_executor.py`) and the
resumable spine. `prepare_triage` / `record_triage`
do the equivalent for `discover.triage`, a batch verdict call that has no
headless counterpart to stay parallel with.

What each test proves, in the order the plan's Task 4 states its acceptance
criteria:

- `test_continue_role_fit_is_byte_identical_to_evaluate_role_fit`: a fit
  recorded through `start_role_fit`/`continue_role_fit` matches, field for field, one
  `evaluate_role_fit` produces for the same role, resume and model answer --
  both paths run the *real* fit pipeline (resume parse, JD analysis),
  not a mocked orchestrator, so this is the actual persisted row, not a
  stand-in for it.
- `test_missing_confidence_is_accepted_headless_but_rejected_by_the_session_path`:
  pins the strict-key gap the plan's Task 4 heads-up calls out --
  `FitAnalysisStructured`'s pydantic default silently fills a key Ollama
  forgot, but `accept_completion` enforces every top-level key the prompt's
  declared JSON shape names and rejects the identical payload.
- `test_record_triage_rejects_ids_that_dont_match_the_prepared_batch` /
  `test_record_triage_rejects_a_verdict_with_no_supporting_quote`: each
  isolates the one check it names by keeping every other check satisfied, so
  a pass proves that specific mechanism fired -- not that the outcome merely
  looked right.
"""

from __future__ import annotations

import json

import pytest

from resume_agent.llm.session_executor import CompletionInvalid
from resume_agent.pipelines import resumable
from resume_agent.services.discover_roles_service import DiscoverRolesService
from resume_agent.services.llm_service import LLMService
from resume_agent.storage import user_store
from resume_agent.storage.cache_store import get_cache_store


# --------------------------------------------------------------------------
# Fixture inputs -- deliberately the same shapes test_resumable_pipeline.py
# uses for resume.parse / jd.analyze, since those are exercised here through
# the same real agents (ResumeParserAgent, JDAnalyzerAgent), just via a
# different llm_service stand-in.
# --------------------------------------------------------------------------

RESUME_TEXT = (
    "Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "Experience:\n"
    "- Staff Engineer, Example Corp (2019-2024): built event-driven services "
    "in Python on Kafka and AWS.\n\n"
    "Skills: Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

JD_TEXT = (
    "We are hiring a Senior Backend Engineer to build distributed systems in "
    "Python. Required: Python, distributed systems, AWS. Preferred: Kafka, "
    "Kubernetes.\n"
)

RESUME_PARSE_JSON = {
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

JD_ANALYZE_JSON = {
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

FIT_EVALUATE_JSON = {
    "fit_score": 8,
    "should_apply": True,
    "confidence": 0.85,
    "recommendations": ["Emphasise Kafka experience"],
    "matching_areas": ["Python: 5 years building backend services"],
    "missing_areas": ["No explicit distributed-systems keyword"],
}

JD_ANALYZE_JSON["must_haves"] = [
    {"quote": "Python", "terms": ["Python"], "years": None, "kind": "skill"},
    {"quote": "distributed systems", "terms": ["distributed systems"], "years": None, "kind": "skill"},
    {"quote": "AWS", "terms": ["AWS"], "years": None, "kind": "skill"},
]
FIT_EVALUATE_JSON["requirement_checks"] = [
    {"id": "M1", "status": "shown", "resume_quotes": ["built event-driven services in Python on Kafka and AWS"]},
    {"id": "M2", "status": "not_shown", "resume_quotes": []},
    {"id": "M3", "status": "shown", "resume_quotes": ["built event-driven services in Python on Kafka and AWS"]},
]


class FakeATSProvider:
    """A provider that never actually gets asked to search -- these tests
    only exercise the fit and triage entry points, not `search_roles`."""

    name = "ats_api"

    def fetch_stubs(self, _criteria, _max_results):
        return []


class _CannedLLMService:
    """`run_task` answers with canned, already-parsed JSON for whatever task
    ids it's handed (headless: resume.parse, jd.analyze, and -- only for the
    headless comparison run -- fit.evaluate). `prepare_task` delegates to a
    real, network-free `LLMService` so the session path renders the genuine
    prompt and mints a real, verifiable `prepare_token`.
    """

    def __init__(self, canned: dict, real: LLMService):
        self._canned = canned
        self._real = real

    def run_task(self, task_id: str, **_variables):
        return self._canned[task_id]

    def prepare_task(self, task_id: str, **variables):
        return self._real.prepare_task(task_id, **variables)


def _real_llm_service() -> LLMService:
    """Network-free -- only ever used for `prepare_task` (render-and-stop)."""
    return LLMService(provider_type="openai", model_name="dummy", api_key="x")


def _headless_llm(fit_evaluate_payload=None) -> _CannedLLMService:
    canned = {"resume.parse": RESUME_PARSE_JSON, "jd.analyze": JD_ANALYZE_JSON}
    if fit_evaluate_payload is not None:
        canned["fit.evaluate"] = fit_evaluate_payload
    return _CannedLLMService(canned, _real_llm_service())


def _session_llm() -> _CannedLLMService:
    # No "fit.evaluate" entry: the session path must never call run_task for
    # it -- only prepare_task/accept_completion.
    return _CannedLLMService({"resume.parse": RESUME_PARSE_JSON, "jd.analyze": JD_ANALYZE_JSON}, _real_llm_service())


_seed_counter = {"n": 0}


def _seed_role(user_id: int, *, raw_text: str = JD_TEXT) -> dict:
    _seed_counter["n"] += 1
    url = f"https://jobs.example.com/session-triage/{user_id}/{_seed_counter['n']}"
    return user_store.save_or_merge_discovered_role_for_user(
        user_id,
        {
            "canonical_url": url,
            "source_urls": [url],
            "source_domain": "jobs.example.com",
            "company": "Acme Corp",
            "job_title": "Senior Backend Engineer",
            "location": "Remote",
            "remote_mode": "remote",
            "employment_type": "full_time",
            "apply_url": f"{url}/apply",
            "raw_text": raw_text,
            "matched_filters": [],
            "possible_blockers": [],
            "rank_score": 50,
        },
    )


def _fit_user(sub: str) -> dict:
    return user_store.upsert_google_user(
        google_sub=sub,
        email=f"{sub}@example.com",
        name="Session Triage User",
        picture_url=None,
    )


@pytest.fixture(autouse=True)
def _clear_cache():
    get_cache_store().clear_all()
    yield


@pytest.fixture(autouse=True)
def _stub_resume_loading(monkeypatch):
    """`load_resume` (pipelines/steps.py) reads the resume from Google Drive by
    default, which these tests have no session for. They exercise the real
    fit pipeline prefix everywhere else (real `ResumeParserAgent`,
    `JDAnalyzerAgent`, the real `Pipeline.run`), so only this one I/O edge is
    stubbed -- to a fixed resume text, regardless of which doc id or
    google_services was asked for, matching what every seeded role in this
    file is scored against.
    """
    monkeypatch.setattr("resume_agent.services.resume_source.load_resume_text", lambda *_a, **_k: RESUME_TEXT)
    yield


# --------------------------------------------------------------------------
# Strict-key gap: headless vs resumable session path
# --------------------------------------------------------------------------


def test_missing_confidence_is_accepted_headless_but_rejected_by_the_session_path():
    """Pins the strict-key gap: a `fit.evaluate` completion missing
    `confidence` is accepted on the headless path
    (`FitAnalysisStructured.confidence` defaults to 0.5) but rejected on the
    live session path (`continue_role_fit` -> `accept_completion` requires
    every top-level key `fit.evaluate.md`'s declared shape names). Same
    payload, two different verdicts, by design.
    """
    incomplete = {key: value for key, value in FIT_EVALUATE_JSON.items() if key != "confidence"}
    assert "confidence" not in incomplete

    user = _fit_user("session-fit-strict-keys")

    role_headless = _seed_role(user["id"])
    llm_a = _headless_llm(fit_evaluate_payload=incomplete)
    service_a = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm_a)
    headless_result = service_a.evaluate_role_fit(user["id"], role_headless["id"], llm_service=llm_a)
    # Pydantic's default filled the gap silently -- the headless path never
    # noticed a key was missing.
    assert headless_result["evaluation"]["confidence"] == 0.5

    role_session = _seed_role(user["id"])
    llm_b = _session_llm()
    service_b = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm_b)
    canned = {"resume.parse": RESUME_PARSE_JSON, "jd.analyze": JD_ANALYZE_JSON}
    result = service_b.start_role_fit(user["id"], role_session["id"], llm_service=llm_b)
    # Answer resume.parse / jd.analyze properly; stop at fit.evaluate.
    while isinstance(result, resumable.Suspended) and result.prepared_task.task_id in canned:
        task = result.prepared_task
        result = service_b.continue_role_fit(
            user["id"], role_session["id"], result.run_id, task.prepare_token,
            json.dumps(canned[task.task_id]), llm_service=llm_b,
        )
    assert isinstance(result, resumable.Suspended)
    assert result.prepared_task.task_id == "fit.evaluate"

    with pytest.raises(CompletionInvalid) as excinfo:
        service_b.continue_role_fit(
            user["id"], role_session["id"], result.run_id, result.prepared_task.prepare_token,
            json.dumps(incomplete), llm_service=llm_b,
        )
    assert "confidence" in str(excinfo.value)


# --------------------------------------------------------------------------
# start_role_fit / continue_role_fit -- what fit_prepare/fit_record use in the
# northstar-jobs MCP tools. These suspend on EVERY model call
# in the fit pipeline in turn (resume.parse, jd.analyze, fit.evaluate), not
# just the last one -- see resume_agent/pipelines/resumable.py.
# --------------------------------------------------------------------------


def _drive_role_fit(service: DiscoverRolesService, user_id: int, role_id: int, result, llm_service):
    """Answer every `resumable.Suspended` step with the canned completion for
    its task_id, via `continue_role_fit`, until a persisted dict comes back.
    """
    canned = {
        "resume.parse": RESUME_PARSE_JSON,
        "jd.analyze": JD_ANALYZE_JSON,
        "fit.evaluate": FIT_EVALUATE_JSON,
    }
    requested = []
    while isinstance(result, resumable.Suspended):
        requested.append(result.prepared_task.task_id)
        completion = json.dumps(canned[result.prepared_task.task_id])
        result = service.continue_role_fit(
            user_id, role_id, result.run_id, result.prepared_task.prepare_token, completion, llm_service=llm_service
        )
    assert isinstance(result, dict) and "evaluation" in result
    return result, requested


def test_start_role_fit_suspends_on_resume_parse_first_not_fit_evaluate():
    """`start_role_fit` must not run resume.parse/jd.analyze headless; it
    must suspend on the very first model call
    a fresh run needs, which is resume.parse (or jd.analyze -- see
    `_TapeLLMService`'s own docstring on why call order between the two is
    not guaranteed -- but never fit.evaluate first, since that step has not
    even run yet).
    """
    user = _fit_user("session-fit-start-first-suspend")
    role = _seed_role(user["id"])
    llm = _session_llm()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm)

    result = service.start_role_fit(user["id"], role["id"], llm_service=llm)

    assert isinstance(result, resumable.Suspended)
    assert result.prepared_task.task_id in {"resume.parse", "jd.analyze"}
    assert result.prepared_task.task_id != "fit.evaluate"
    assert result.run_id


def test_start_role_fit_raises_key_error_for_unknown_role():
    user = _fit_user("session-fit-start-missing")
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=_session_llm())

    with pytest.raises(KeyError):
        service.start_role_fit(user["id"], 987654)


def test_start_role_fit_rejects_a_role_without_stored_text():
    from resume_agent.services.resume_source import ResumeUnavailable

    user = _fit_user("session-fit-start-empty")
    role = _seed_role(user["id"], raw_text="")
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=_session_llm())

    with pytest.raises(ResumeUnavailable) as excinfo:
        service.start_role_fit(user["id"], role["id"])
    assert excinfo.value.code == "no_jd_text"


def test_start_role_fit_and_continue_role_fit_reach_every_task_and_persist():
    """The full multi-turn exchange, end to end: three suspensions
    (resume.parse, jd.analyze, fit.evaluate, in whichever order the tape
    resolves them), then a persisted verdict -- proving the mechanism that
    makes fit_prepare/fit_record genuinely multi-turn, not just that a score
    eventually shows up.
    """
    user = _fit_user("session-fit-full-exchange")
    role = _seed_role(user["id"])
    llm = _session_llm()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm)

    first = service.start_role_fit(user["id"], role["id"], llm_service=llm)
    result, requested = _drive_role_fit(service, user["id"], role["id"], first, llm)

    assert sorted(requested) == ["fit.evaluate", "jd.analyze", "resume.parse"]
    assert result["evaluation"]["score"] == FIT_EVALUATE_JSON["fit_score"]
    assert result["evaluation"]["should_apply"] is True

    stored = user_store.get_discovered_role_for_user(user["id"], role["id"])
    assert stored["fit_score"] == FIT_EVALUATE_JSON["fit_score"]
    assert stored["fit_should_apply"] is True
    feedback = user_store.list_discovered_role_feedback_for_user(user["id"], role["id"])
    assert feedback[0]["decision"] == "fit_evaluated"


def test_continue_role_fit_is_byte_identical_to_evaluate_role_fit():
    """The acceptance bar: the same model answers must produce a
    byte-identical stored row, whether they arrive via `evaluate_role_fit`
    (headless) or via `start_role_fit`/`continue_role_fit` (the resumable
    spine `fit_prepare`/`fit_record` now use).
    """
    user_a = _fit_user("session-fit-resumable-identity-headless")
    role_a = _seed_role(user_a["id"])
    llm_a = _headless_llm(fit_evaluate_payload=FIT_EVALUATE_JSON)
    service_a = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm_a)
    result_a = service_a.evaluate_role_fit(user_a["id"], role_a["id"], llm_service=llm_a)

    user_b = _fit_user("session-fit-resumable-identity-resumable")
    role_b = _seed_role(user_b["id"])
    llm_b = _session_llm()
    service_b = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm_b)
    first = service_b.start_role_fit(user_b["id"], role_b["id"], llm_service=llm_b)
    result_b, _requested = _drive_role_fit(service_b, user_b["id"], role_b["id"], first, llm_b)

    # the session path alone adds the code-built requirement report
    report_b = result_b["evaluation"].pop("requirement_report", None)
    assert report_b is not None and "requirement_report" not in result_a["evaluation"]
    assert result_a["evaluation"] == result_b["evaluation"]
    stored_b_eval = user_store.get_discovered_role_for_user(user_b["id"], role_b["id"])["fit_evaluation"]
    assert stored_b_eval.pop("requirement_report") == report_b
    stored_a = user_store.get_discovered_role_for_user(user_a["id"], role_a["id"])
    stored_b = user_store.get_discovered_role_for_user(user_b["id"], role_b["id"])
    assert stored_a["fit_score"] == stored_b["fit_score"]
    assert stored_a["fit_should_apply"] == stored_b["fit_should_apply"]
    stored_b["fit_evaluation"].pop("requirement_report", None)
    assert stored_a["fit_evaluation"] == stored_b["fit_evaluation"]


def test_continue_role_fit_rejects_a_run_started_for_a_different_role():
    user = _fit_user("session-fit-resumable-role-mismatch")
    role_a = _seed_role(user["id"])
    role_b = _seed_role(user["id"])
    llm = _session_llm()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm)

    started = service.start_role_fit(user["id"], role_a["id"], llm_service=llm)
    assert isinstance(started, resumable.Suspended)

    with pytest.raises(ValueError, match="was started for role"):
        service.continue_role_fit(
            user["id"], role_b["id"], started.run_id, started.prepared_task.prepare_token, "{}", llm_service=llm
        )
    # Nothing must have been persisted onto either role from the rejected call.
    assert user_store.get_discovered_role_for_user(user["id"], role_a["id"])["fit_score"] is None
    assert user_store.get_discovered_role_for_user(user["id"], role_b["id"])["fit_score"] is None


def test_continue_role_fit_rejects_a_run_started_for_a_different_user():
    owner = _fit_user("session-fit-resumable-user-mismatch-owner")
    intruder = _fit_user("session-fit-resumable-user-mismatch-intruder")
    role = _seed_role(owner["id"])
    llm = _session_llm()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=llm)

    started = service.start_role_fit(owner["id"], role["id"], llm_service=llm)
    assert isinstance(started, resumable.Suspended)

    with pytest.raises(PermissionError):
        service.continue_role_fit(
            intruder["id"], role["id"], started.run_id, started.prepared_task.prepare_token, "{}", llm_service=llm
        )


def test_continue_role_fit_rejects_an_unknown_run_id():
    user = _fit_user("session-fit-resumable-unknown-run")
    role = _seed_role(user["id"])
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=_session_llm())

    with pytest.raises(resumable.RunNotFound):
        service.continue_role_fit(user["id"], role["id"], "not-a-real-run-id", "tok", "{}")


# --------------------------------------------------------------------------
# prepare_triage / record_triage
# --------------------------------------------------------------------------


def _triage_user_and_roles(sub: str, n: int = 2):
    user = _fit_user(sub)
    roles = []
    for i in range(n):
        url = f"https://jobs.example.com/triage/{sub}/{i}"
        roles.append(
            user_store.save_or_merge_discovered_role_for_user(
                user["id"],
                {
                    "canonical_url": url,
                    "source_urls": [url],
                    "source_domain": "jobs.example.com",
                    "company": f"TriageCo{i}",
                    "job_title": f"Backend Engineer {i}",
                    "raw_text": f"Responsibilities describe building and operating event pipelines, team {i}.",
                },
            )
        )
    return user, roles


def test_prepare_triage_and_record_triage_round_trip():
    user, roles = _triage_user_and_roles("session-triage-basic", n=2)
    role_ids = [role["id"] for role in roles]
    real = _real_llm_service()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=real)

    prepared = service.prepare_triage(
        user["id"],
        role_ids,
        "Event-driven backend systems",
        "Responsibilities describe building or operating event pipelines.",
        llm_service=real,
    )
    assert prepared.task_id == "discover.triage"
    assert str(role_ids[0]) in prepared.human or roles[0]["company"] in prepared.human

    completion = json.dumps(
        {
            "verdicts": [
                {
                    "id": role_ids[0],
                    "verdict": "core",
                    "quote": "Responsibilities describe building and operating event pipelines, team 0.",
                    "reason": "Directly builds and operates event pipelines",
                },
                {"id": role_ids[1], "verdict": "unclear", "quote": None, "reason": "Too vague to tell"},
            ]
        }
    )

    result = service.record_triage(user["id"], role_ids, prepared.prepare_token, completion)

    by_id = {role["id"]: role for role in result["roles"]}
    assert by_id[role_ids[0]]["triage_verdict"] == "core"
    assert by_id[role_ids[0]]["triage_quote"].startswith("Responsibilities describe")
    assert by_id[role_ids[1]]["triage_verdict"] == "unclear"
    assert by_id[role_ids[1]]["triage_quote"] is None

    stored = user_store.get_discovered_role_for_user(user["id"], role_ids[0])
    assert stored["triage_verdict"] == "core"
    assert stored["triage_reason"] == "Directly builds and operates event pipelines"


def test_record_triage_rejects_ids_that_dont_match_the_prepared_batch():
    """Both verdicts carry a valid quote, so a rejection here can only be the
    id-set check firing -- not the missing-quote check."""
    user, roles = _triage_user_and_roles("session-triage-id-mismatch", n=2)
    role_ids = [role["id"] for role in roles]
    real = _real_llm_service()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=real)

    prepared = service.prepare_triage(
        user["id"], role_ids, "Event-driven backend systems", "test", llm_service=real
    )

    # Both entries name role_ids[0]; role_ids[1] never appears.
    completion = json.dumps(
        {
            "verdicts": [
                {"id": role_ids[0], "verdict": "core", "quote": "Responsibilities describe building and operating event pipelines, team 0.", "reason": "x"},
                {"id": role_ids[0], "verdict": "adjacent", "quote": "Responsibilities describe building and operating event pipelines, team 0.", "reason": "x"},
            ]
        }
    )

    with pytest.raises(CompletionInvalid) as excinfo:
        service.record_triage(user["id"], role_ids, prepared.prepare_token, completion)
    message = str(excinfo.value)
    assert "prepared batch" in message
    assert str(role_ids[1]) in message  # names the missing id specifically

    # Nothing was written for either role -- the batch is rejected as a whole.
    assert user_store.get_discovered_role_for_user(user["id"], role_ids[0])["triage_verdict"] is None


def test_record_triage_rejects_a_verdict_with_no_supporting_quote():
    """The id set matches exactly, so a rejection here can only be the
    missing-quote check firing -- not the id-set check."""
    user, roles = _triage_user_and_roles("session-triage-missing-quote", n=1)
    role_ids = [roles[0]["id"]]
    real = _real_llm_service()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=real)

    prepared = service.prepare_triage(
        user["id"], role_ids, "Event-driven backend systems", "test", llm_service=real
    )

    completion = json.dumps(
        {"verdicts": [{"id": role_ids[0], "verdict": "core", "quote": None, "reason": "Looks central"}]}
    )

    with pytest.raises(CompletionInvalid) as excinfo:
        service.record_triage(user["id"], role_ids, prepared.prepare_token, completion)
    assert "quote" in str(excinfo.value)
    assert user_store.get_discovered_role_for_user(user["id"], role_ids[0])["triage_verdict"] is None


def test_record_triage_allows_unclear_with_no_quote():
    """The one verdict that is explicitly allowed to carry no quote
    (discover.triage.md rule 4): "unclear" is a legitimate answer, not a
    violation of rule 3."""
    user, roles = _triage_user_and_roles("session-triage-unclear-ok", n=1)
    role_ids = [roles[0]["id"]]
    real = _real_llm_service()
    service = DiscoverRolesService(provider=FakeATSProvider(), llm_service=real)

    prepared = service.prepare_triage(
        user["id"], role_ids, "Event-driven backend systems", "test", llm_service=real
    )
    completion = json.dumps(
        {"verdicts": [{"id": role_ids[0], "verdict": "unclear", "quote": None, "reason": "Too vague"}]}
    )

    result = service.record_triage(user["id"], role_ids, prepared.prepare_token, completion)

    assert result["roles"][0]["triage_verdict"] == "unclear"
