"""Tier B normalizer, and the fetch side of Tier C posting ingest.

Two distinct jobs share this module because they both end at the same place:
a stub dict shaped exactly like `ats_provider.normalize_stub` produces, so that
`ats_provider.passes_title_gate`, `blocking_body_matches` and `prefilter_stub`
-- the guardrails -- run on it identically, regardless of which tier the
posting came from.

1. **Tier B (first-party job APIs).** Indeed and Dice are connected to this
   workstation as MCP servers and are consumed BY THE SESSION, not by this
   server -- the session calls `search_jobs` on those MCPs directly, under the
   session's own model and subscription, and the raw results never touch this
   backend as a search call. What lands here is the *payload*: the session
   hands one job dict from either MCP to the caller, and `normalize_indeed_job`
   / `normalize_dice_job` reshape it into the common stub. Neither MCP's exact
   response schema is pinned down anywhere in this codebase yet, so the field
   lookups below are deliberately defensive (several plausible key names tried
   per field) rather than assuming one exact shape -- see the docstring on
   each function for the assumption being made.

2. **Tier C ingest (`ingest_posting`).** The session searches the open web with
   its own tools and hands this server a URL. This module fetches it --
   respecting robots.txt, refusing any host this project has decided is
   login-gated or out of scope -- parses it with the existing
   `posting_extractor`, and normalizes the result into the same stub shape.

No credentialed scraping happens anywhere in this file. No login flow, no
reverse-engineered endpoint, no CAPTCHA handling. If a posting can only be
reached by signing in, `ingest_posting` refuses it.
"""

from __future__ import annotations

from typing import Any, Optional
from urllib import robotparser
from urllib.parse import urlparse

import requests

from ...utils.logger import logger
from .posting_extractor import ExtractedPosting, extract_posting_from_html

_USER_AGENT = "ResumeAgent-PostingIngest/1.0"

# Sites this project has decided never to fetch for postings: LinkedIn and
# Glassdoor gate job detail behind a login wall for anything beyond the teaser,
# and Indeed is already covered as a Tier B *API* (consumed by the session, see
# module docstring) -- scraping its HTML in addition would be the exact
# "credentialed scraping" / "JobSpy-class scraper" pattern
# docs/northstar_agentic_discovery.md §4 rules out. This is a hard refusal, not
# a robots.txt check, because relying on robots.txt alone would let a future
# change to one of these sites' robots.txt silently re-open scraping we
# deliberately don't want.
_OUT_OF_SCOPE_DOMAINS = {"linkedin.com", "glassdoor.com", "indeed.com"}

_robots_cache: dict[str, robotparser.RobotFileParser] = {}


class PostingFetchBlocked(RuntimeError):
    """Raised when a fetch is refused: robots.txt disallow, or an out-of-scope host."""


def _domain(url: str) -> str:
    return urlparse(url).netloc.lower()


def _is_out_of_scope(domain: str) -> bool:
    return any(domain == blocked or domain.endswith(f".{blocked}") for blocked in _OUT_OF_SCOPE_DOMAINS)


def _robots_parser(url: str) -> robotparser.RobotFileParser:
    origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    parser = _robots_cache.get(origin)
    if parser is None:
        parser = robotparser.RobotFileParser()
        parser.set_url(f"{origin}/robots.txt")
        try:
            parser.read()
        except Exception:
            # Unreachable robots.txt: urllib's own convention on a fetch error
            # is to leave the parser with no rules loaded, which `can_fetch`
            # treats as allow-all. Made explicit here rather than relying on
            # that being the observed behaviour on every Python version.
            parser.parse([])
        _robots_cache[origin] = parser
    return parser


def _check_fetch_allowed(url: str) -> None:
    domain = _domain(url)
    if _is_out_of_scope(domain):
        raise PostingFetchBlocked(f"{domain} is out of scope for ingest (see module docstring)")
    parser = _robots_parser(url)
    if not parser.can_fetch(_USER_AGENT, url):
        raise PostingFetchBlocked(f"robots.txt disallows fetching {url}")


def fetch_posting_html(url: str, *, timeout: int = 20) -> str:
    """Fetch one posting page. Public GET only -- no auth header, ever.

    Raises `PostingFetchBlocked` before making any request if the host is out
    of scope or robots.txt disallows the path. This is the only place in the
    ingest path that touches the network.
    """
    _check_fetch_allowed(url)
    response = requests.get(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.text


def _stub_from_extracted(posting: ExtractedPosting) -> dict[str, Any]:
    """`ExtractedPosting` reshaped into the `normalize_stub` field set.

    Field-for-field mapping so the guardrails (`passes_title_gate`,
    `blocking_body_matches`, `prefilter_stub`) -- all written against
    `normalize_stub`'s keys -- work on this unchanged.
    """
    locations = [posting.location] if posting.location else []
    return {
        "title": posting.job_title,
        "url": posting.canonical_url,
        "company": posting.company,
        "location": posting.location or "",
        "locations": locations,
        "declared_remote_mode": posting.remote_mode if posting.remote_mode != "unknown" else "",
        "compensation": None,
        "source_domain": posting.source_domain,
        "source_quality": posting.source_quality,
        "posted_at": posting.posted_at,
        "employment_type": posting.employment_type,
        "apply_url": posting.apply_url or posting.canonical_url,
        "description_html": None,
        "description_text": posting.raw_text or None,
        "provider": "ingest",
        "sponsorship_policy": "unknown",
        # schema.org `JobPosting.identifier`, when the page's JSON-LD carries
        # one -- see `posting_extractor._extract_identifier`, which reads
        # both shapes the field legitimately takes (bare string and
        # `PropertyValue`). `None` when the page has no JSON-LD JobPosting
        # node, or that node has no `identifier`. Never derived from `url`,
        # for the same reason `ats_provider._extract_req_id` never is.
        "req_id": posting.identifier,
    }


def ingest_posting(url: str, *, user_id: Optional[int] = None) -> dict[str, Any]:
    """Fetch, parse and normalize a session-supplied posting URL.

    This is the server half of the Tier C division of labour described in
    docs/northstar_agentic_discovery.md §4: the session searched and found the
    URL, this function does what `ATSAPIProvider` does for a catalog posting --
    fetch, parse, normalize into the same stub shape -- so the identical
    guardrails apply regardless of which tier a posting came from.

    `user_id` is accepted so a caller can attribute the ingest, but nothing is
    persisted here -- exactly like `ats_provider`, this module only produces
    stubs. Writing into `discovered_roles` (via the same path the ATS sweep
    uses) is the caller's job, e.g. the `ingest_posting` MCP tool (WP2).
    """
    html = fetch_posting_html(url)
    posting = extract_posting_from_html(url, html)
    stub = _stub_from_extracted(posting)
    logger.info("Ingested posting", url=posting.canonical_url, company=posting.company, title=posting.job_title)
    return stub


def _first_present(job: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = job.get(key)
        if value not in (None, ""):
            return value
    return None


def normalize_indeed_job(job: dict[str, Any]) -> dict[str, Any]:
    """One Indeed MCP `search_jobs` result, normalized to the common stub shape.

    ASSUMPTION (the Indeed MCP's exact response schema is not pinned down
    anywhere in this codebase, and the tool is not reachable from this
    environment to inspect live): field names below follow the ones the plan
    document's own tool signature implies (`search_jobs(search, location,
    country_code, job_type)`) plus the conventional job-listing key names
    ("title"/"jobTitle", "company"/"companyName", "url"/"link", "description"/
    "snippet"). If the live schema differs, only the `_first_present` lookups
    here need updating -- the stub shape and the guardrails downstream do not
    change.

    `req_id` ASSUMPTION: Indeed's own posting key ("jobkey" in its public web
    UI, where it also happens to appear as the `jk=` query parameter on
    `viewjob` URLs) is read from a *payload field* ("jobkey"/"job_key"/"id"),
    never parsed out of `url` -- reading the same value from two places would
    make it look sourced from the payload while actually being URL-derived,
    which is exactly what `ats_provider._extract_req_id` refuses to do.
    Unconfirmed against a live response; `None` if none of these keys are
    present, which is the honest answer until the schema is verified.
    """
    title = str(_first_present(job, "title", "jobTitle", "job_title") or "").strip()
    company = str(_first_present(job, "company", "companyName", "company_name") or "").strip()
    url = str(_first_present(job, "url", "link", "jobUrl", "job_url") or "").strip()
    location = str(_first_present(job, "location", "formattedLocation") or "").strip()
    description = str(_first_present(job, "description", "snippet", "jobDescription") or "").strip()
    posted_at = _first_present(job, "postedAt", "posted_at", "datePosted")
    employment_type = str(_first_present(job, "jobType", "job_type", "employmentType") or "unknown").strip() or "unknown"
    domain = urlparse(url).netloc.lower() if url else "indeed.com"
    req_id = _first_present(job, "jobkey", "job_key", "jobKey", "id")
    return {
        "title": title,
        "url": url,
        "company": company,
        "location": location,
        "locations": [location] if location else [],
        "declared_remote_mode": "remote" if "remote" in location.lower() else "",
        "compensation": _first_present(job, "salary", "compensation"),
        "source_domain": domain,
        "source_quality": "aggregator",
        "posted_at": str(posted_at) if posted_at else None,
        "employment_type": employment_type,
        "apply_url": url or None,
        "description_html": None,
        "description_text": description or None,
        "provider": "indeed",
        "sponsorship_policy": "unknown",
        "req_id": str(req_id) if req_id not in (None, "") else None,
    }


def normalize_dice_job(job: dict[str, Any]) -> dict[str, Any]:
    """One Dice MCP `search_jobs` result, normalized to the common stub shape.

    ASSUMPTION: same caveat as `normalize_indeed_job` -- the plan document
    names Dice's parameters (`keyword, location, radius, workplace_types,
    posted_date, employment_types, willing_to_sponsor, facets`) but not its
    result field names. `willing_to_sponsor` is carried into
    `sponsorship_policy` when present, since Dice's own filter for it is named
    in the plan as a first-class, structured signal worth keeping rather than
    discarding at normalization time.

    `req_id` ASSUMPTION: Dice job listings are conventionally keyed by a GUID
    ("id"/"jobId"/"guid" in similar public job-board payloads); read the same
    way as Indeed's, from a payload field only, never parsed out of `url`.
    Unconfirmed against a live response -- `None` when none of these keys are
    present.
    """
    title = str(_first_present(job, "title", "jobTitle", "positionTitle") or "").strip()
    company = str(_first_present(job, "company", "companyName", "employerName") or "").strip()
    url = str(_first_present(job, "url", "link", "detailUrl", "jobUrl") or "").strip()
    location = str(_first_present(job, "location", "jobLocation") or "").strip()
    description = str(_first_present(job, "description", "jobDescription", "summary") or "").strip()
    posted_at = _first_present(job, "postedDate", "posted_date", "datePosted")
    employment_type = str(_first_present(job, "employmentType", "employment_type") or "unknown").strip() or "unknown"
    workplace_type = str(_first_present(job, "workplaceType", "workplace_type") or "").strip().lower()
    sponsors = job.get("willingToSponsor")
    if sponsors is None:
        sponsors = job.get("willing_to_sponsor")
    sponsorship_policy = "yes" if sponsors is True else "no" if sponsors is False else "unknown"
    domain = urlparse(url).netloc.lower() if url else "dice.com"
    req_id = _first_present(job, "id", "jobId", "job_id", "guid", "positionId")
    return {
        "title": title,
        "url": url,
        "company": company,
        "location": location,
        "locations": [location] if location else [],
        "declared_remote_mode": "remote" if workplace_type == "remote" or "remote" in location.lower() else "",
        "compensation": _first_present(job, "salary", "payRate", "compensation"),
        "source_domain": domain,
        "source_quality": "aggregator",
        "posted_at": str(posted_at) if posted_at else None,
        "employment_type": employment_type,
        "apply_url": url or None,
        "description_html": None,
        "description_text": description or None,
        "provider": "dice",
        "sponsorship_policy": sponsorship_policy,
        "req_id": str(req_id) if req_id not in (None, "") else None,
    }
