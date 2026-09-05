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
