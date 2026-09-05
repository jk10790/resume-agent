from __future__ import annotations

import json
from pathlib import Path

from unittest.mock import Mock

import pytest

from resume_agent.config import settings
from resume_agent.models.resume import FitEvaluation
from resume_agent.services.discover_roles_service import DiscoverRolesService, DiscoverSearchCriteria
from resume_agent.storage import user_store


FIXTURES = Path(__file__).parent / "fixtures" / "discovery"


class FakeATSProvider:
    name = "ats_api"

    def __init__(self, stubs, catalog_hash="catalog-v1"):
        self._stubs = stubs
        self.catalog_hash = catalog_hash

    def fetch_stubs(self, _criteria, max_results):
        return self._stubs[:max_results]


def test_ats_api_status_is_configured_when_catalog_is_valid(monkeypatch):
    monkeypatch.setattr(settings, "discover_enabled", True)
    monkeypatch.setattr(settings, "discover_provider", "ats_api")
    monkeypatch.setattr(settings, "discover_source_config_path", str(FIXTURES / "valid_catalog.yml"))

    service = DiscoverRolesService()
    status = service.get_status()

    assert status["enabled"] is True
    assert status["configured"] is True
    assert status["provider"] == "ats_api"


def test_query_cache_key_changes_when_catalog_hash_changes():
    normalized = DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"]).normalized()

    service_a = DiscoverRolesService(provider=FakeATSProvider([], catalog_hash="hash-a"))
    service_b = DiscoverRolesService(provider=FakeATSProvider([], catalog_hash="hash-b"))

    assert service_a._query_cache_key(1, normalized) != service_b._query_cache_key(1, normalized)


def test_seniority_affects_ranking():
    service = DiscoverRolesService(provider=FakeATSProvider([]))
    normalized = DiscoverSearchCriteria(
        search_intent="backend",
        role_families=["software_engineering"],
        seniority="staff",
    ).normalized()
    junior_role = {
        "job_title": "Junior Backend Engineer",
        "matched_title_variant": "backend engineer",
        "archetype": "software_engineering",
        "remote_mode": "unknown",
        "location": "Remote",
        "raw_text": "Junior backend engineer role",
        "source_quality": "public_ats",
        "extraction_confidence": 0.9,
        "posted_at": "2026-04-20T12:00:00Z",
    }
    staff_role = {
        **junior_role,
        "job_title": "Staff Backend Engineer",
        "raw_text": "Staff backend engineer role",
    }

    junior_score, _, junior_blockers = service._rank_role(junior_role, normalized)
    staff_score, matched_filters, _ = service._rank_role(staff_role, normalized)

    assert staff_score > junior_score
    assert "staff" in matched_filters
    assert "junior seniority" in junior_blockers


def test_dismissed_roles_stay_dismissed_on_rediscovery(monkeypatch):
    monkeypatch.setattr(settings, "discover_enabled", True)
    monkeypatch.setattr(settings, "discover_max_fetches_per_search", 5)
    monkeypatch.setattr(settings, "discover_min_extracted_text_chars", 20)
    user = user_store.upsert_google_user(
        google_sub="discover-rediscovery-user",
        email="rediscovery@example.com",
        name="Rediscovery User",
        picture_url=None,
    )
    stub = {
        "title": "Senior Backend Engineer",
        "url": "https://example.com/jobs/1",
        "company": "Example GH",
        "location": "Remote - United States",
        "source_domain": "example.com",
        "source_quality": "public_ats",
        "posted_at": "2026-04-20T12:00:00Z",
        "employment_type": "Full-time",
        "apply_url": "https://example.com/jobs/1/apply",
        "description_text": "Build APIs and backend systems. " * 20,
        "remote_mode": "remote",
        "matched_filters": ["software_engineering"],
    }
    service = DiscoverRolesService(provider=FakeATSProvider([stub]))
    criteria = DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"])

    first = service.search_roles(user["id"], criteria)
    role_id = first["roles"][0]["id"]
    user_store.update_discovered_role_inbox_state_for_user(user["id"], role_id, "dismissed")

    second = service.search_roles(
        user["id"],
        DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"], refresh=True),
    )

    assert second["roles"][0]["id"] == role_id
    assert second["roles"][0]["inbox_state"] == "dismissed"


# ---------------------------------------------------------------------------
# WP3: DiscoverSearchCriteria gains hard_filters / research_questions
# ---------------------------------------------------------------------------


def test_normalized_criteria_carries_hard_filters_and_research_questions():
    """The two fields WP3 adds to `DiscoverSearchCriteria` -- carried through
    `normalized()` like the other list fields (blanks dropped), and every
    existing field left untouched so the ATS path is unaffected."""
    criteria = DiscoverSearchCriteria(
        search_intent="backend",
        role_families=["software_engineering"],
        hard_filters=["Staff or above, IC track", "  ", ""],
        research_questions=["What does the on-call rotation look like?"],
    )

    normalized = criteria.normalized()

    assert normalized["hard_filters"] == ["Staff or above, IC track"]
    assert normalized["research_questions"] == ["What does the on-call rotation look like?"]
    # Untouched: a plain DiscoverSearchCriteria() still normalizes to empty lists.
    assert DiscoverSearchCriteria().normalized()["hard_filters"] == []
    assert DiscoverSearchCriteria().normalized()["research_questions"] == []


def test_a_compiled_briefs_hard_filters_and_research_questions_survive_the_round_trip():
    """`CompiledBrief.build_search_criteria()` (brief_service.py) now has
    somewhere to put `hard_filters`/`research_questions` -- confirm they
    actually arrive on the `DiscoverSearchCriteria` it builds, flattened from
    the `{"clause"/"question": ..., ...}` dicts `brief.compile.md`'s schema
    declares down to the plain strings the dataclass holds, and that they
    then survive `normalized()` too (blanks dropped, same as every other list
    field)."""
    from resume_agent.services.brief_service import CompiledBrief

    compiled = CompiledBrief(
        role_families=["software_engineering"],
        seniority="staff",
        title_positive=["staff", "principal"],
        title_negative=["manager"],
        remote_modes=["remote"],
        include_locations=[],
        exclude_locations=[],
        must_have_keywords=[],
        avoid_keywords=[],
        hard_filters=[
            {"clause": "Staff or above, IC track", "test": "title implies staff or higher, IC ladder"},
            {"clause": "  ", "test": "blank clause must be dropped"},
        ],
        scoring_emphasis=[],
        research_questions=[
            {"question": "What does the on-call rotation look like?", "answerable_from": "the careers page"},
        ],
        core_domain="Backend distributed systems",
        centrality_test="Responsibilities describe owning backend services.",
        unresolved_tensions=[],
        raw={},
    )

    criteria = compiled.build_search_criteria()

    assert criteria.hard_filters == ["Staff or above, IC track"]
    assert criteria.research_questions == ["What does the on-call rotation look like?"]

    normalized = criteria.normalized()
    assert normalized["hard_filters"] == ["Staff or above, IC track"]
    assert normalized["research_questions"] == ["What does the on-call rotation look like?"]
    # The other compiled fields (`scoring_emphasis`, `core_domain`, etc.) are
    # deliberately not on the criteria object at all -- see
    # `CompiledBrief.to_search_criteria_kwargs`'s docstring.
    assert not hasattr(criteria, "scoring_emphasis")
    assert not hasattr(criteria, "core_domain")


# ---------------------------------------------------------------------------
# WP5: search_roles records a sighting per poll and persists freshness
# ---------------------------------------------------------------------------


def _sighting_stub(**overrides) -> dict:
    base = {
        "title": "Senior Backend Engineer",
        "url": "https://example.com/jobs/sighting-1",
        "company": "Sighting Co",
        "location": "Remote - United States",
        "source_domain": "example.com",
        "source_quality": "public_ats",
        "posted_at": "2026-04-20T12:00:00Z",
        "employment_type": "Full-time",
        "apply_url": "https://example.com/jobs/sighting-1/apply",
        "description_text": "Build APIs and backend systems. " * 20,
        "remote_mode": "remote",
        "matched_filters": ["software_engineering"],
        "req_id": "GH-424242",
    }
    base.update(overrides)
    return base


def test_search_roles_records_a_sighting_with_the_threaded_req_id(monkeypatch):
    """Task 1 (ats_provider) and Task 2 (search_roles) meet here: the req_id a
    provider stub carries must actually reach `role_sightings.req_id`, not
    merely exist somewhere on the stub."""
    import hashlib

    monkeypatch.setattr(settings, "discover_enabled", True)
    monkeypatch.setattr(settings, "discover_max_fetches_per_search", 5)
    monkeypatch.setattr(settings, "discover_min_extracted_text_chars", 20)
    user = user_store.upsert_google_user(
        google_sub="discover-sighting-user", email="sighting@example.com", name="Sighting User", picture_url=None,
    )
    stub = _sighting_stub()
    service = DiscoverRolesService(provider=FakeATSProvider([stub]))
    criteria = DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"])

    result = service.search_roles(user["id"], criteria)
    role_id = result["roles"][0]["id"]

    sightings = user_store.list_role_sightings(role_id)
    assert len(sightings) == 1
    assert sightings[0]["req_id"] == "GH-424242"
    assert sightings[0]["source"] == "ats_api"
    expected_hash = hashlib.sha256(result["roles"][0]["raw_text"].encode("utf-8")).hexdigest()
    assert sightings[0]["body_hash"] == expected_hash

    # A second poll of the same posting adds a second sighting rather than
    # replacing the first -- the sighting history is what freshness reads.
    service2 = DiscoverRolesService(provider=FakeATSProvider([stub]))
    service2.search_roles(
        user["id"],
        DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"], refresh=True),
    )
    assert len(user_store.list_role_sightings(role_id)) == 2


def test_search_roles_persists_freshness_evidence_for_the_batch(monkeypatch):
    monkeypatch.setattr(settings, "discover_enabled", True)
    monkeypatch.setattr(settings, "discover_max_fetches_per_search", 5)
    monkeypatch.setattr(settings, "discover_min_extracted_text_chars", 20)
    user = user_store.upsert_google_user(
        google_sub="discover-freshness-user", email="freshness@example.com", name="Freshness User", picture_url=None,
    )
    stub = _sighting_stub(url="https://example.com/jobs/freshness-1", apply_url="https://example.com/jobs/freshness-1/apply")
    service = DiscoverRolesService(provider=FakeATSProvider([stub]))
    criteria = DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"])

    result = service.search_roles(user["id"], criteria)
    role_id = result["roles"][0]["id"]

    stored = user_store.get_discovered_role_for_user(user["id"], role_id)
    freshness = json.loads(stored["freshness_json"] or "{}")
    assert freshness["sighting_count"] == 1
    assert freshness["days_since_first_sighting"] == 0
    assert "summary" in freshness


def test_a_freshness_failure_never_costs_the_search_its_results(monkeypatch):
    """Freshness is evidence decorating a search that already succeeded, not a
    gate on it (plan WP5/Task 2). A raising `compute_freshness_for_roles`
    must degrade to no freshness data, not lose the roles the search found."""
    monkeypatch.setattr(settings, "discover_enabled", True)
    monkeypatch.setattr(settings, "discover_max_fetches_per_search", 5)
    monkeypatch.setattr(settings, "discover_min_extracted_text_chars", 20)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("freshness backend unavailable")

    monkeypatch.setattr("resume_agent.services.discover_roles_service.compute_freshness_for_roles", _boom)

    user = user_store.upsert_google_user(
        google_sub="discover-freshness-failure-user",
        email="freshness-failure@example.com",
        name="Freshness Failure User",
        picture_url=None,
    )
    stub = _sighting_stub(url="https://example.com/jobs/freshness-2", apply_url="https://example.com/jobs/freshness-2/apply")
    service = DiscoverRolesService(provider=FakeATSProvider([stub]))
    criteria = DiscoverSearchCriteria(search_intent="backend", role_families=["software_engineering"])

    result = service.search_roles(user["id"], criteria)

    assert len(result["roles"]) == 1
    role_id = result["roles"][0]["id"]
    stored = user_store.get_discovered_role_for_user(user["id"], role_id)
    assert not stored.get("freshness_json")
    # And the sighting itself -- an independent piece of evidence recorded
    # before freshness is ever computed -- still landed.
    assert len(user_store.list_role_sightings(role_id)) == 1


def _seed_role_for_fit(user_id: int, raw_text: str = "Build applied AI systems in Python."):
    return user_store.save_or_merge_discovered_role_for_user(
        user_id,
        {
            "canonical_url": "https://jobs.example.com/role/fit",
            "source_urls": ["https://jobs.example.com/role/fit"],
            "source_domain": "jobs.example.com",
            "company": "Acme",
            "job_title": "Applied AI Engineer",
            "location": "Remote (US)",
            "remote_mode": "remote",
            "employment_type": "full_time",
            "apply_url": "https://jobs.example.com/role/fit/apply",
            "posted_label": "2 days ago",
            "archetype": "applied_ai_llmops",
            "extraction_confidence": 0.91,
            "raw_text": raw_text,
            "short_tldr": "Build AI systems.",
            "matched_filters": ["remote"],
            "possible_blockers": [],
            "compensation": "$180k - $210k",
            "rank_score": 88,
        },
    )


def _fit_user(sub: str):
    return user_store.upsert_google_user(
        google_sub=sub,
        email=f"{sub}@example.com",
        name="Discover User",
        picture_url=None,
    )


def test_evaluate_role_fit_uses_stored_jd_and_persists_result(monkeypatch):
    user = _fit_user("discover-service-fit")
    role = _seed_role_for_fit(user["id"])
    service = DiscoverRolesService(provider=FakeATSProvider([]))

    calls = {}

    class _StubOrchestrator:
        def __init__(self, **kwargs):
            calls["google_services"] = kwargs.get("google_services")

        def evaluate_fit(self, fit_request, **_kwargs):
            calls["request"] = fit_request
            return Mock(
                evaluation=FitEvaluation(
                    score=8,
                    should_apply=True,
                    confidence=0.9,
                    matching_areas=["python"],
                    missing_areas=["kubernetes"],
                    recommendations=["Lead with the LLM work"],
                ),
                usage={},
                steps=[],
            )

    monkeypatch.setattr("resume_agent.pipelines.ResumeOrchestrator", _StubOrchestrator)

    result = service.evaluate_role_fit(user["id"], role["id"], resume_doc_id="doc-123")

    # The stored posting text is what gets scored: no re-fetch of the apply URL.
    assert calls["request"].jd_text == "Build applied AI systems in Python."
    assert calls["request"].resume_doc_id == "doc-123"
    assert calls["request"].discovered_role_id == role["id"]
    assert result["evaluation"]["score"] == 8
    assert result["role"]["fit_score"] == 8
    assert result["role"]["fit_should_apply"] is True

    stored = user_store.get_discovered_role_for_user(user["id"], role["id"])
    assert stored["fit_evaluation"]["recommendations"] == ["Lead with the LLM work"]

    feedback = user_store.list_discovered_role_feedback_for_user(user["id"], role["id"], limit=5)
    assert feedback[0]["decision"] == "fit_evaluated"

    analytics = service.get_analytics(user["id"])
    assert analytics["funnel"]["fit_evaluated_roles"] == 1
    # Scoring a role is not preference feedback, so it must not unlock suggestions.
    assert analytics["feedback_total"] == 0


def test_evaluate_role_fit_rejects_a_role_without_stored_text(monkeypatch):
    from resume_agent.services.resume_source import ResumeUnavailable

    user = _fit_user("discover-service-fit-empty")
    role = _seed_role_for_fit(user["id"], raw_text="")
    service = DiscoverRolesService(provider=FakeATSProvider([]))

    with pytest.raises(ResumeUnavailable) as excinfo:
        service.evaluate_role_fit(user["id"], role["id"])
    assert excinfo.value.code == "no_jd_text"


def test_evaluate_role_fit_raises_key_error_for_unknown_role():
    user = _fit_user("discover-service-fit-missing")
    service = DiscoverRolesService(provider=FakeATSProvider([]))

    with pytest.raises(KeyError):
        service.evaluate_role_fit(user["id"], 987654)


def test_open_in_tailor_seed_carries_fit_and_role_context():
    user = _fit_user("discover-service-seed")
    role = _seed_role_for_fit(user["id"])
    user_store.save_discovered_role_fit_for_user(
        user["id"],
        role["id"],
        {"score": 7, "should_apply": True, "matching_areas": ["python"], "missing_areas": []},
    )
    service = DiscoverRolesService(provider=FakeATSProvider([]))

    seed = service.open_in_tailor(user["id"], role["id"])["discover_seed"]

    assert seed["discovered_role_id"] == role["id"]
    assert seed["jd_text"] == "Build applied AI systems in Python."
    assert seed["location"] == "Remote (US)"
    assert seed["remote_mode"] == "remote"
    assert seed["compensation"] == "$180k - $210k"
    assert seed["fit_evaluation"]["score"] == 7
    assert seed["fit_evaluation"]["should_apply"] is True


def test_open_in_tailor_seed_has_no_fit_before_evaluation():
    user = _fit_user("discover-service-seed-unscored")
    role = _seed_role_for_fit(user["id"])
    service = DiscoverRolesService(provider=FakeATSProvider([]))

    seed = service.open_in_tailor(user["id"], role["id"])["discover_seed"]

    assert seed["fit_evaluation"] is None


def test_ladder_codes_map_onto_seniority_bands():
    """Companies express the same band differently. A title that states no word
    band but carries a ladder code should still land somewhere sensible instead
    of "unknown", which scores as a mismatch against every request."""
    service = DiscoverRolesService.__new__(DiscoverRolesService)

    assert service._infer_seniority("Software Engineer, IC5", "") == "staff"
    assert service._infer_seniority("Software Engineer L6", "") == "staff"
    assert service._infer_seniority("SDE III", "") == "senior"
    assert service._infer_seniority("Software Engineer (L5)", "") == "senior"
    assert service._infer_seniority("Software Engineer (L2)", "") == "junior"


def test_a_stated_word_band_outranks_a_ladder_code():
    """"Staff Software Engineer (L4)" is staff at that company, whatever L4
    means elsewhere — the word is the company telling you the band directly."""
    service = DiscoverRolesService.__new__(DiscoverRolesService)

    assert service._infer_seniority("Staff Software Engineer (L4)", "") == "staff"
    assert service._infer_seniority("Principal Engineer (L5)", "") == "principal"


def test_roman_numerals_are_not_read_as_mid_level():
    """III used to fall in the "mid" bucket, which pushed Amazon-style senior
    titles below a staff search and stamped them with a mismatch blocker."""
    service = DiscoverRolesService.__new__(DiscoverRolesService)

    assert service._infer_seniority("Software Engineer III", "") == "senior"
    assert service._infer_seniority("Software Engineer II", "") == "mid"


def test_ladder_codes_are_read_from_the_title_only():
    """Bodies mention other roles' levels ("you will report to an L6")."""
    service = DiscoverRolesService.__new__(DiscoverRolesService)

    assert service._infer_seniority("Backend Engineer", "You will report to an L6 and partner with IC5s") == "unknown"


def test_enrichment_budget_describes_the_rest_instead_of_dropping_it():
    """Survivors past the LLM call budget still come back, via the fallback."""
    class _LLM:
        provider_name = model_name = "fake"

        def run_task(self, task, **kwargs):
            items = json.loads(kwargs["postings"])
            return json.dumps([
                {"id": item["id"], "tldr": "modelled", "archetype": "unknown",
                 "seniority": "mid", "remote_mode": "remote", "possible_blockers": []}
                for item in items
            ])

    class _NoCache:
        def get(self, *args, **kwargs):
            return None

        def put(self, *args, **kwargs):
            return None

    service = DiscoverRolesService.__new__(DiscoverRolesService)
    service.llm_service = _LLM()
    service.cache = _NoCache()
    roles = [
        {"canonical_url": f"https://example.com/{index}", "raw_text": "Build APIs. " * 40,
         "raw_text_hash": str(index), "job_title": "Backend Engineer", "company": "Example"}
        for index in range(30)
    ]

    enriched = service._enrich_roles(roles)

    assert len(enriched) == len(roles)
    budget = settings.discover_enrichment_batch_size * settings.discover_max_enrichment_calls
    assert sum(1 for role in enriched if role["tldr"] == "modelled") == budget
    assert all(role.get("tldr") for role in enriched)


def test_archetype_reads_the_title_before_the_body():
    """Almost every posting mentions "software engineer" somewhere in its body."""
    body = "You will work alongside software engineers and product engineers."
    service = DiscoverRolesService.__new__(DiscoverRolesService)

    assert service._cheap_archetype(body, None, "Staff ML Engineer") == "data_ml_ai"
    assert service._cheap_archetype(body, None, "Senior Site Reliability Engineer") == "platform_infrastructure"
    assert service._cheap_archetype(body, None, "Staff Software Engineer, Backend") == "software_engineering"


def test_extraction_confidence_reflects_what_was_actually_resolved():
    service = DiscoverRolesService.__new__(DiscoverRolesService)
    body = "Build APIs. " * 200

    complete = service._ats_extraction_confidence(
        {"locations": ["Boston, MA"], "posted_at": "2026-08-01T00:00:00Z",
         "company": "Example", "title": "Backend Engineer"},
        body,
    )
    unhydrated = service._ats_extraction_confidence(
        {"company": "Example", "title": "Backend Engineer", "hydration_skipped": True}, "",
    )

    assert complete > unhydrated
    assert complete >= 0.85 and unhydrated < 0.5


def _rank(role: dict, **criteria) -> tuple[float, list[str]]:
    service = DiscoverRolesService.__new__(DiscoverRolesService)
    normalized = DiscoverSearchCriteria(**criteria).normalized()
    score, _matched, blockers = service._rank_role(role, normalized)
    return score, blockers


def test_people_management_roles_do_not_outrank_ic_roles_on_an_any_search():
    """Seniority scoring is skipped for "any", which let managers rank top."""
    manager = {"job_title": "Senior Manager, Data Engineering", "raw_text": "Lead a team.",
               "archetype": "data_ml_ai", "remote_mode": "remote"}
    individual = {"job_title": "Staff Machine Learning Engineer", "raw_text": "Build models.",
                  "archetype": "data_ml_ai", "remote_mode": "remote"}

    manager_score, manager_blockers = _rank(manager, search_intent="machine learning", role_families=["data_ml_ai"])
    ic_score, _ = _rank(individual, search_intent="machine learning", role_families=["data_ml_ai"])

    assert manager_score < ic_score
    assert "people management role" in manager_blockers


def test_management_is_not_penalised_when_management_is_what_was_asked_for():
    manager = {"job_title": "Engineering Manager, Platform", "raw_text": "Lead a team.",
               "archetype": "platform_infrastructure", "remote_mode": "remote"}

    _score, blockers = _rank(manager, search_intent="platform", role_families=["platform_infrastructure"],
                             seniority="manager")

    assert "people management role" not in blockers


def test_a_product_manager_is_not_read_as_people_management():
    """"Manager" in a product title is the job, not a report count."""
    product = {"job_title": "Senior Product Manager, Payments", "raw_text": "Own the roadmap.",
               "archetype": "product_technical_product", "remote_mode": "remote"}

    _score, blockers = _rank(product, search_intent="product", role_families=["product_technical_product"])

    assert "people management role" not in blockers


def test_onsite_role_is_still_penalised_on_a_remote_only_search():
    """A wanted location softens a work-mode mismatch; it no longer cancels it."""
    onsite_local = {"job_title": "Senior Software Engineer", "raw_text": "Build services.",
                    "archetype": "software_engineering", "remote_mode": "onsite", "location": "Boston, MA"}
    onsite_far = {"job_title": "Senior Software Engineer", "raw_text": "Build services.",
                  "archetype": "software_engineering", "remote_mode": "onsite", "location": "Dublin"}
    remote = {"job_title": "Senior Software Engineer", "raw_text": "Build services.",
              "archetype": "software_engineering", "remote_mode": "remote", "location": "Boston, MA"}

    criteria = dict(search_intent="backend", role_families=["software_engineering"],
                    remote_modes=["remote"], include_locations=["boston"])
    local_score, local_blockers = _rank(onsite_local, **criteria)
    far_score, _ = _rank(onsite_far, **criteria)
    remote_score, _ = _rank(remote, **criteria)

    assert remote_score > local_score > far_score
    assert "onsite remote mode" in local_blockers


def test_a_country_named_in_the_body_does_not_excuse_a_work_mode_mismatch():
    """`include_hits` also reads the posting body, which is far too loose here."""
    onsite = {"job_title": "Senior Software Engineer", "raw_text": "Our United States offices are hiring.",
              "archetype": "software_engineering", "remote_mode": "onsite", "location": "Dublin"}

    _score, blockers = _rank(onsite, search_intent="backend", role_families=["software_engineering"],
                             remote_modes=["remote"], include_locations=["united states"])

    assert "onsite remote mode" in blockers
