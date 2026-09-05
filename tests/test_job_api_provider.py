from __future__ import annotations

import pytest

from resume_agent.services.discovery import job_api_provider
from resume_agent.services.discovery.ats_provider import (
    blocking_body_matches,
    fetch_greenhouse_jobs,
    normalize_stub,
    prefilter_stub,
)
from resume_agent.services.discovery.job_api_provider import (
    PostingFetchBlocked,
    ingest_posting,
    normalize_dice_job,
    normalize_indeed_job,
)
from resume_agent.services.discovery.source_catalog import TrackedCompany, load_source_catalog

_STUB_KEYS = {
    "title",
    "url",
    "company",
    "location",
    "locations",
    "declared_remote_mode",
    "compensation",
    "source_domain",
    "source_quality",
    "posted_at",
    "employment_type",
    "apply_url",
    "description_html",
    "description_text",
    "provider",
    "sponsorship_policy",
    "req_id",
}

# The same clearance requirement `body_guardrails.exclude` in
# config/discovery_sources.yml already rejects -- see its
# "security clearance|\bTS/SCI\b|..." pattern.
CLEARANCE_TEXT = "This role requires an active security clearance to be considered."


def _greenhouse_company() -> TrackedCompany:
    return TrackedCompany(
        name="Acme",
        enabled=True,
        provider="greenhouse",
        careers_url="https://job-boards.greenhouse.io/acme",
        api_url="https://boards-api.greenhouse.io/v1/boards/acme/jobs",
        tags=[],
        sponsorship_policy="unknown",
    )


def test_normalize_stub_reference_shape_sanity():
    # Anchor _STUB_KEYS against the real normalize_stub, so a future change to
    # its field set fails this test rather than silently diverging from it.
    stub = normalize_stub({"title": "x"}, _greenhouse_company(), "greenhouse")
    assert set(stub.keys()) == _STUB_KEYS


def test_ingest_posting_stub_matches_normalize_stub_shape(monkeypatch):
    html = """
    <html><head><title>Backend Engineer at Acme</title>
    <meta property="og:site_name" content="Acme"></head>
    <body><main><h1>Backend Engineer</h1><p>Build things.</p></main></body></html>
    """
    monkeypatch.setattr(job_api_provider, "fetch_posting_html", lambda url, timeout=20: html)

    stub = ingest_posting("https://careers.example.com/jobs/backend-engineer")

    assert set(stub.keys()) == _STUB_KEYS
    assert stub["company"] == "Acme"
    assert stub["provider"] == "ingest"
    # This page carries no JSON-LD at all, so there is nothing for
    # `posting_extractor._extract_identifier` to read -- genuinely None, not
    # a value this path forgot to set. In particular NOT derived from the
    # URL, which is right there in `stub["url"]` and deliberately unused for
    # this. See `test_ingest_posting_carries_the_json_ld_identifier_as_req_id`
    # below for the case where the page does carry one.
    assert stub["req_id"] is None


def test_ingest_posting_carries_the_json_ld_identifier_as_req_id(monkeypatch):
    """Closes the tier C gap: a session-ingested posting whose page emits
    schema.org JSON-LD with an `identifier` now yields a real `req_id`, the
    same as an ATS-swept posting does -- see
    `posting_extractor._extract_identifier` and `tests/test_posting_extractor.py`
    for the identifier-shape coverage this end-to-end case builds on."""
    html = """
    <html><head><title>Backend Engineer at Acme</title>
    <script type="application/ld+json">
    {"@context": "https://schema.org/", "@type": "JobPosting", "title": "Backend Engineer",
     "identifier": {"@type": "PropertyValue", "name": "req", "value": "REQ-4821"},
     "hiringOrganization": {"@type": "Organization", "name": "Acme"}, "datePosted": "2026-04-01"}
    </script>
    </head>
    <body><main><h1>Backend Engineer</h1><p>Build APIs and distributed services.</p></main></body></html>
    """
    monkeypatch.setattr(job_api_provider, "fetch_posting_html", lambda url, timeout=20: html)

    stub = ingest_posting("https://careers.example.com/jobs/backend-engineer")

    assert set(stub.keys()) == _STUB_KEYS
    assert stub["req_id"] == "REQ-4821"


def test_normalize_indeed_job_matches_stub_shape():
    stub = normalize_indeed_job(
        {
            "title": "Staff Backend Engineer",
            "company": "Example Co",
            "url": "https://www.indeed.com/viewjob?jk=abc123",
            "location": "Remote",
            "description": "Build our event platform.",
            "postedAt": "2026-08-01",
            "jobType": "Full-time",
        }
    )
    assert set(stub.keys()) == _STUB_KEYS
    assert stub["provider"] == "indeed"
    assert stub["title"] == "Staff Backend Engineer"
    assert stub["declared_remote_mode"] == "remote"
    # No "jobkey"/"job_key"/"id" field in this payload -- the `jk=abc123` in
    # the URL must NOT leak into req_id.
    assert stub["req_id"] is None


def test_normalize_indeed_job_carries_the_jobkey_when_present():
    stub = normalize_indeed_job(
        {
            "title": "Staff Backend Engineer",
            "company": "Example Co",
            "url": "https://www.indeed.com/viewjob?jk=abc123",
            "jobkey": "abc123",
        }
    )
    assert stub["req_id"] == "abc123"


def test_normalize_dice_job_matches_stub_shape_and_carries_sponsorship_signal():
    stub = normalize_dice_job(
        {
            "title": "Senior Platform Engineer",
            "company": "Example Co",
            "url": "https://www.dice.com/job-detail/xyz",
            "location": "Austin, TX",
            "description": "Distributed systems work.",
            "postedDate": "2026-08-01",
            "employmentType": "FULLTIME",
            "willingToSponsor": True,
        }
    )
    assert set(stub.keys()) == _STUB_KEYS
    assert stub["provider"] == "dice"
    assert stub["sponsorship_policy"] == "yes"
    # No "id"/"jobId"/"guid"/"positionId" field in this payload -- the "xyz"
    # embedded in the URL must NOT leak into req_id.
    assert stub["req_id"] is None


def test_normalize_dice_job_carries_its_id_when_present():
    stub = normalize_dice_job(
        {
            "title": "Senior Platform Engineer",
            "company": "Example Co",
            "url": "https://www.dice.com/job-detail/xyz",
            "id": "dice-guid-999",
        }
    )
    assert stub["req_id"] == "dice-guid-999"


def test_fetch_posting_html_refuses_out_of_scope_domains():
    with pytest.raises(PostingFetchBlocked):
        job_api_provider.fetch_posting_html("https://www.linkedin.com/jobs/view/12345")


def test_fetch_posting_html_respects_robots_disallow(monkeypatch):
    class _DenyAllParser:
        def can_fetch(self, agent, url):
            return False

    monkeypatch.setattr(job_api_provider, "_robots_parser", lambda url: _DenyAllParser())

    with pytest.raises(PostingFetchBlocked):
        job_api_provider.fetch_posting_html("https://careers.example.com/jobs/1")


def test_ats_and_ingest_paths_reject_the_same_clearance_gated_posting(monkeypatch):
    """The criterion that matters most: a posting ingested via `ingest_posting`
    passes through the identical title and body guardrails as one from the ATS
    sweep, and both reject a posting the real catalog's `body_guardrails`
    already rejects.
    """
    catalog = load_source_catalog()

    # --- Tier A: the ATS sweep path ---
    gh_payload = {
        "jobs": [
            {
                "title": "Senior Backend Engineer",
                "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
                "location": {"name": "Remote - United States"},
                "updated_at": "2026-01-01T00:00:00Z",
                "content": f"<p>{CLEARANCE_TEXT}</p>",
            }
        ]
    }
    ats_stub = fetch_greenhouse_jobs(gh_payload, _greenhouse_company())[0]

    # --- Tier C: the session-found-URL ingest path ---
    html = f"""
    <html><head><title>Senior Backend Engineer at Acme</title>
    <meta property="og:site_name" content="Acme"></head>
    <body><main>
    <h1>Senior Backend Engineer</h1>
    <p>{CLEARANCE_TEXT}</p>
    <p>Build distributed systems at scale.</p>
    </main></body></html>
    """
    monkeypatch.setattr(job_api_provider, "fetch_posting_html", lambda url, timeout=20: html)
    ingest_stub = ingest_posting("https://boards.example.com/careers/acme-backend")

    for stub, label in ((ats_stub, "ats sweep"), (ingest_stub, "session ingest")):
        assert "security clearance" in (stub.get("description_text") or "").lower(), label
        blockers = blocking_body_matches(stub, catalog.body_guardrails)
        assert blockers, f"{label} stub should be blocked by the real body_guardrails, got no blockers"

        # prefilter_stub is what the ATS sweep actually calls: title gate,
        # then body guardrails. Both stubs must be rejected by the exact same
        # function, not just by a hand-picked check.
        filtered = prefilter_stub(stub, {}, catalog.title_guardrails, catalog.body_guardrails)
        assert filtered is None, f"{label} stub should be rejected by prefilter_stub"
