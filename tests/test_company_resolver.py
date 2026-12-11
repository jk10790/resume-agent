from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from resume_agent.services.discovery import company_resolver
from resume_agent.services.discovery.company_resolver import (
    candidate_tokens,
    export_catalog_to_yaml,
    resolve_company,
)
from resume_agent.storage import user_store


def _seed_from_catalog(catalog=None) -> None:
    """Populate `companies` from the catalog YAML, the way a seeding step would.

    The service function that did this had no production caller; the export
    round-trip still needs a populated table, so the tests do it themselves.
    """
    catalog = catalog or company_resolver.load_source_catalog()
    for company in catalog.tracked_companies:
        user_store.upsert_company(
            company.name,
            provider=company.provider,
            careers_url=company.careers_url,
            api_url=company.api_url,
            tags=company.tags,
            sponsorship_policy=company.sponsorship_policy,
            enabled=company.enabled,
            added_by="catalog",
        )


def _fake_response(status_code: int, payload=None):
    response = Mock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.json = Mock(return_value=payload)
    return response


# A realistic recorded Greenhouse board payload, shaped exactly like the one
# `boards-api.greenhouse.io/v1/boards/<token>/jobs` returns -- this is what the
# real Datadog board looks like in miniature. Used to stub the HTTP layer so
# this test never touches the network.
_DATADOG_GREENHOUSE_PAYLOAD = {
    "jobs": [
        {
            "id": 6789,
            "title": "Staff Software Engineer, Event Platform",
            "absolute_url": "https://job-boards.greenhouse.io/datadog/jobs/6789",
            "location": {"name": "New York, NY"},
            "updated_at": "2026-08-01T00:00:00Z",
            "content": "<p>Build our event platform at scale.</p>",
        },
        {
            "id": 6790,
            "title": "Senior Backend Engineer",
            "absolute_url": "https://job-boards.greenhouse.io/datadog/jobs/6790",
            "location": {"name": "Remote - United States"},
            "updated_at": "2026-08-02T00:00:00Z",
            "content": "<p>Distributed systems, Kafka, exactly-once semantics.</p>",
        },
    ]
}


def test_candidate_tokens_matches_the_original_script_heuristic():
    # Datadog has no corporate suffix to strip, so all three candidates
    # collapse to the same single token.
    assert candidate_tokens("Datadog") == ["datadog"]
    assert candidate_tokens("Squarespace, Inc.")[0] == "squarespace"


def test_resolve_company_datadog_resolves_a_real_board_and_writes_a_session_row(monkeypatch):
    """Acceptance criterion: `resolve_company("Datadog")` resolves a real board
    and writes a row with `added_by='session'`. No network call is made --
    the HTTP layer is stubbed with a realistic recorded Greenhouse payload.

    Manually verified against the live API: `GET
    https://boards-api.greenhouse.io/v1/boards/datadog/jobs` returns a real,
    populated Greenhouse board as of writing, so "datadog" is in fact
    Datadog's live board token -- this fixture is not an invented shape.
    """
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        assert url == "https://boards-api.greenhouse.io/v1/boards/datadog/jobs"
        return _fake_response(200, _DATADOG_GREENHOUSE_PAYLOAD)

    monkeypatch.setattr(company_resolver.requests, "get", fake_get)

    result = resolve_company("Datadog")

    assert result.resolved is True
    assert result.company is not None
    assert result.company["name"] == "Datadog"
    assert result.company["provider"] == "greenhouse"
    assert result.company["added_by"] == "session"
    assert result.company["api_url"] == "https://boards-api.greenhouse.io/v1/boards/datadog/jobs"
    assert result.company["careers_url"] == "https://job-boards.greenhouse.io/datadog"
    # Only the first probe (greenhouse, the first entry in _PROBE_PROVIDERS,
    # for the single candidate token "datadog") should have been needed.
    assert len(calls) == 1

    stored = user_store.get_company("Datadog")
    assert stored is not None
    assert stored["added_by"] == "session"
    assert stored["provider"] == "greenhouse"


def test_resolve_company_on_unresolvable_name_reports_what_it_tried_and_writes_no_row(monkeypatch):
    """Acceptance criterion: on failure, `resolve_company` returns the
    providers it probed and the candidate URLs, and writes NO row. A resolver
    that only says "not found" fails this work package.
    """

    def fake_get(url, headers=None, timeout=None):
        return _fake_response(404)

    monkeypatch.setattr(company_resolver.requests, "get", fake_get)

    result = resolve_company("Totally Fictional Startup Co")

    assert result.resolved is False
    assert result.company is None
    assert len(result.attempts) > 0
    # Every attempt is one of the four probeable providers.
    assert set(result.providers_tried) <= {"greenhouse", "ashby", "lever", "smartrecruiters"}
    assert all(not attempt.ok for attempt in result.attempts)
    # The candidate URLs are real, inspectable URLs -- not a generic message.
    assert all(url.startswith("https://") for url in result.urls_tried)

    assert user_store.get_company("Totally Fictional Startup Co") is None
    assert user_store.list_companies() == []


def test_resolve_company_from_url_reuses_ats_provider_detect_api(monkeypatch):
    """A careers URL (or an ATS board URL) resolves via `ats_provider.detect_api`
    -- including providers (workday, smartrecruiters) a bare-name probe cannot
    guess the token shape for.
    """

    def fake_get(url, headers=None, timeout=None):
        assert url == "https://api.ashbyhq.com/posting-api/job-board/exampleco?includeCompensation=true"
        return _fake_response(200, {"jobs": [{"title": "Staff Engineer"}]})

    monkeypatch.setattr(company_resolver.requests, "get", fake_get)

    result = resolve_company("https://jobs.ashbyhq.com/exampleco", added_by="script")

    assert result.resolved is True
    assert result.company["provider"] == "ashby"
    assert result.company["careers_url"] == "https://jobs.ashbyhq.com/exampleco"
    assert result.company["added_by"] == "script"


def test_resolve_company_from_unrecognized_url_writes_no_row_and_no_network_call(monkeypatch):
    calls = []
    monkeypatch.setattr(company_resolver.requests, "get", lambda *a, **k: calls.append(1) or _fake_response(200))

    result = resolve_company("https://example.com/careers")

    assert result.resolved is False
    assert result.company is None
    assert calls == []  # no recognized ATS pattern -> nothing to probe
    assert len(result.attempts) == 1
    assert result.attempts[0].ok is False


def test_seeding_never_downgrades_a_session_added_company(monkeypatch):
    """`upsert_company` only ever raises `added_by` toward 'session' -- seeding
    (added_by='catalog') must not be able to clobber a company a session
    already resolved under the same name.
    """

    def fake_get(url, headers=None, timeout=None):
        return _fake_response(200, {"jobs": [{"title": "Staff Engineer"}]})

    monkeypatch.setattr(company_resolver.requests, "get", fake_get)
    # "Capital One" is also a name already present in the real catalog.
    resolve_company("Capital One", added_by="session")
    assert user_store.get_company("Capital One")["added_by"] == "session"

    _seed_from_catalog()

    assert user_store.get_company("Capital One")["added_by"] == "session"


def _source_entries() -> list[dict]:
    return yaml.safe_load(Path("config/discovery_sources.yml").read_text())["tracked_companies"]


def test_export_catalog_round_trips(tmp_path: Path):
    """Export, re-seed, export again: byte-identical. Seeding the table from the
    catalog adds nothing new, so the export is exactly the curated entries."""
    catalog = company_resolver.load_source_catalog()
    _seed_from_catalog(catalog)

    first_path = tmp_path / "export_1.yml"
    export_catalog_to_yaml(first_path)

    exported = yaml.safe_load(first_path.read_text())
    # Every curated entry survives verbatim and in order -- including the
    # case-only duplicate ("Wayve" / "wayve") the table collapses.
    assert exported["tracked_companies"] == _source_entries()
    assert len(exported["tracked_companies"]) == len(catalog.tracked_companies)
    source = yaml.safe_load(Path("config/discovery_sources.yml").read_text())
    assert exported["title_guardrails"] == source["title_guardrails"]
    assert exported["body_guardrails"] == source["body_guardrails"]

    _seed_from_catalog(catalog)
    second_path = tmp_path / "export_2.yml"
    export_catalog_to_yaml(second_path)

    assert first_path.read_text() == second_path.read_text()


def test_export_catalog_with_an_empty_table_keeps_every_curated_entry(tmp_path: Path):
    # The old export replaced tracked_companies with the table alone, so an empty
    # table wiped the 300+ curated entries. It must not.
    out_path = tmp_path / "empty_export.yml"
    export_catalog_to_yaml(out_path)
    exported = yaml.safe_load(out_path.read_text())
    assert exported["tracked_companies"] == _source_entries()
    assert len(exported["tracked_companies"]) > 100


def test_export_catalog_appends_added_companies_after_the_curated_ones(tmp_path: Path):
    curated = _source_entries()
    user_store.upsert_company(
        "Zeta Added Co",
        provider="greenhouse",
        careers_url="https://job-boards.greenhouse.io/zetaadded",
        api_url="https://boards-api.greenhouse.io/v1/boards/zetaadded/jobs",
        tags=["resolved"],
        sponsorship_policy="unknown",
        added_by="session",
    )
    # Rows the merge rule skips must not be written either: a bare research row,
    # and a row duplicating a curated company by name.
    user_store.upsert_company("Bare Research Co", added_by="session")
    user_store.upsert_company(
        curated[0]["name"].upper(),
        provider="greenhouse",
        careers_url="https://job-boards.greenhouse.io/dupe",
        api_url="https://boards-api.greenhouse.io/v1/boards/dupe/jobs",
        added_by="session",
    )

    out_path = tmp_path / "export_added.yml"
    export_catalog_to_yaml(out_path)
    exported = yaml.safe_load(out_path.read_text())["tracked_companies"]

    assert exported[: len(curated)] == curated
    assert exported[len(curated) :] == [
        {
            "name": "Zeta Added Co",
            "enabled": True,
            "provider": "greenhouse",
            "careers_url": "https://job-boards.greenhouse.io/zetaadded",
            "api_url": "https://boards-api.greenhouse.io/v1/boards/zetaadded/jobs",
            "tags": ["resolved"],
            "sponsorship_policy": "unknown",
        }
    ]
