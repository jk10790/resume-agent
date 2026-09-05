"""Resolve companies to public ATS boards, and grow the tracked catalog.

This is the importable service behind two scripts that used to be run by hand
(`scripts/resolve_company_boards.py`, `scripts/harvest_ats_companies.py`) and
behind the `company_add` MCP tool (WP2). It answers three questions:

1. Given a bare company name or a careers URL, is there a public ATS board for
   it? (`resolve_company`)
2. Is the `companies` table caught up with `config/discovery_sources.yml`?
   (`seed_companies_from_catalog`)
3. Can the `companies` table be written back out in the YAML's own format, so
   the catalog stays reviewable in a diff? (`export_catalog_to_yaml`)

No credentialed scraping happens here. Every probe below is a plain GET against
a documented, public ATS list endpoint -- the same ones `ats_provider.py`
already reads at search time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests
import yaml

from ...config import settings
from ...storage.user_store import get_company, list_companies, upsert_company
from ...utils.logger import logger
from .ats_provider import detect_api
from .source_catalog import SourceCatalog, TrackedCompany, load_source_catalog

_USER_AGENT = "ResumeAgent-CompanyResolver/1.0"

# Provider probes triable from a bare name -- no careers_url needed yet, just a
# guessed board token. Mirrors scripts/resolve_company_boards.py exactly, which
# this module supersedes as an importable service; the script becomes a thin
# CLI wrapper over `resolve_company`.
#
# Workday is deliberately absent: a Workday board token is a tenant subdomain
# plus a site name (e.g. capitalone.wd12.myworkdayjobs.com/Capital_One), which
# is not guessable from a company name the way "greenhouse.io/<token>" is. A
# Workday board only resolves here once a careers URL is already known --
# `detect_api` reads it via regex, same as the ATS sweep does.
_PROBE_PROVIDERS: tuple[tuple[str, str, str], ...] = (
    (
        "greenhouse",
        "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true",
        "https://job-boards.greenhouse.io/{token}",
    ),
    (
        "ashby",
        "https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true",
        "https://jobs.ashbyhq.com/{token}",
    ),
    (
        "lever",
        "https://api.lever.co/v0/postings/{token}?mode=json",
        "https://jobs.lever.co/{token}",
    ),
    (
        "smartrecruiters",
        "https://api.smartrecruiters.com/v1/companies/{token}/postings",
        "https://jobs.smartrecruiters.com/{token}",
    ),
)


@dataclass(frozen=True)
class ResolutionAttempt:
    """One provider probe, whether it hit or missed.

    Kept even on failure -- this is the whole point. A failed `resolve_company`
    call returns these so the session knows what was already tried and can
    supply a better URL instead of re-guessing the same tokens.
    """

    provider: str
    url: str
    ok: bool
    reason: str = ""
    postings: Optional[int] = None


@dataclass(frozen=True)
class ResolutionResult:
    """Outcome of `resolve_company`.

    `company` is set only when `resolved` is True, and is the row `upsert_company`
    returned -- already persisted. On failure no row is written; `attempts`
    carries everything that was tried instead.
    """

    resolved: bool
    name: str
    attempts: list[ResolutionAttempt] = field(default_factory=list)
    company: Optional[dict[str, Any]] = None

    @property
    def providers_tried(self) -> list[str]:
        return [attempt.provider for attempt in self.attempts]

    @property
    def urls_tried(self) -> list[str]:
        return [attempt.url for attempt in self.attempts]


def candidate_tokens(name: str) -> list[str]:
    """Board tokens a company plausibly uses, most likely first.

    Identical heuristic to `scripts/resolve_company_boards.py`: strip common
    corporate suffixes, then try the words mashed together, hyphenated, and the
    first word alone. Kept as a free function so the CLI script and any future
    caller can inspect what will be tried without making a request.
    """
    cleaned = re.sub(
        r"\b(inc|llc|corp|corporation|ltd|limited|co|company|group|technologies|holdings)\b\.?",
        " ",
        name,
        flags=re.IGNORECASE,
    )
    words = re.findall(r"[A-Za-z0-9]+", cleaned)
    if not words:
        return []
    joined = "".join(words).lower()
    hyphenated = "-".join(word.lower() for word in words)
    return list(dict.fromkeys([joined, hyphenated, words[0].lower()]))


def _looks_like_url(value: str) -> bool:
    return bool(re.match(r"^https?://", value.strip(), re.IGNORECASE))


def _count_postings(payload: Any) -> Optional[int]:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("jobs", "content"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
    return None


def probe_board(provider: str, api_url: str, timeout: int = 15) -> ResolutionAttempt:
    """One GET against a candidate board URL. Never raises.

    Public so other callers that need "does this URL resolve to a live board,
    and how many postings does it carry" -- notably
    `scripts/harvest_ats_companies.py`'s token verification step -- share this
    exact rule (an empty board reads the same as a wrong guess) instead of
    reimplementing it.
    """
    try:
        response = requests.get(api_url, headers={"User-Agent": _USER_AGENT}, timeout=timeout)
    except requests.RequestException as exc:
        return ResolutionAttempt(provider=provider, url=api_url, ok=False, reason=str(exc))
    if not response.ok:
        return ResolutionAttempt(provider=provider, url=api_url, ok=False, reason=f"HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        return ResolutionAttempt(provider=provider, url=api_url, ok=False, reason="response was not JSON")
    postings = _count_postings(payload)
    if not postings:
        # An empty board reads the same as a wrong guess -- a hit must actually
        # contain postings, matching scripts/resolve_company_boards.py's rule.
        return ResolutionAttempt(provider=provider, url=api_url, ok=False, reason="board has no postings", postings=postings)
    return ResolutionAttempt(provider=provider, url=api_url, ok=True, reason=f"{postings} postings", postings=postings)


def _infer_name_from_url(url: str) -> str:
    """A human-readable name derived from a careers URL's board token.

    Ambiguous by construction: a URL carries a board *token* ("Capital_One"),
    not a display name ("Capital One"). This is a best-effort guess, not a
    fact -- good enough to write a row under, and `upsert_company` matches
    case-insensitively so a later correction (e.g. via a `catalog` re-seed)
    updates the same row rather than duplicating it.
    """
    parsed = urlparse(url)
    segments = [part for part in parsed.path.split("/") if part]
    token = segments[-1] if segments else parsed.netloc.split(".")[0]
    name = token.replace("_", " ").replace("-", " ").strip().title()
    return name or url


def resolve_company(
    name_or_url: str,
    *,
    timeout: int = 15,
    added_by: str = "session",
) -> ResolutionResult:
    """Find a public ATS board for a company, and record it if found.

    Two input shapes:

    - A bare name ("Datadog"): candidate board tokens are derived the way
      `scripts/resolve_company_boards.py` does, and each is probed against
      greenhouse / ashby / lever / smartrecruiters.
    - A URL (a careers page, or an ATS board URL): reuses
      `ats_provider.detect_api` so the exact same regex that governs the ATS
      sweep decides whether this URL is a recognized board -- including
      workday and smartrecruiters, whose token shape a bare name cannot guess.

    On success, writes (or updates) a `companies` row via `upsert_company(...,
    added_by=added_by)` and returns it in `ResolutionResult.company`.

    On failure, writes NO row. `ResolutionResult.attempts` (and the
    `providers_tried` / `urls_tried` conveniences) carry every provider and URL
    that was tried, so the session can hand back a better URL instead of
    re-guessing the same tokens. A resolver that only says "not found" gives
    the session nothing to act on -- that is the acceptance bar this satisfies.
    """
    raw = (name_or_url or "").strip()
    if not raw:
        return ResolutionResult(resolved=False, name=raw, attempts=[])

    attempts: list[ResolutionAttempt] = []

    if _looks_like_url(raw):
        synthetic = TrackedCompany(
            name=raw,
            enabled=True,
            provider="",
            careers_url=raw,
            api_url="",
            tags=[],
            sponsorship_policy="unknown",
        )
        detected = detect_api(synthetic)
        if detected is None:
            # detect_api recognized no provider pattern in this URL at all --
            # nothing to probe, so there is only the URL itself to report back.
            return ResolutionResult(
                resolved=False,
                name=raw,
                attempts=[ResolutionAttempt(provider="unknown", url=raw, ok=False, reason="no recognized ATS URL pattern")],
            )
        attempt = probe_board(detected["type"], detected["url"], timeout)
        attempts.append(attempt)
        if not attempt.ok:
            return ResolutionResult(resolved=False, name=raw, attempts=attempts)
        company_name = _infer_name_from_url(raw)
        row = upsert_company(
            company_name,
            provider=detected["type"],
            careers_url=raw,
            api_url=detected["url"],
            tags=["resolved"],
            sponsorship_policy="unknown",
            added_by=added_by,
        )
        logger.info("Resolved company from URL", name=company_name, provider=detected["type"])
        return ResolutionResult(resolved=True, name=company_name, attempts=attempts, company=row)

    for token in candidate_tokens(raw):
        for provider, api_template, careers_template in _PROBE_PROVIDERS:
            api_url = api_template.format(token=token)
            attempt = probe_board(provider, api_url, timeout)
            attempts.append(attempt)
            if attempt.ok:
                row = upsert_company(
                    raw,
                    provider=provider,
                    careers_url=careers_template.format(token=token),
                    api_url=api_url,
                    tags=["resolved"],
                    sponsorship_policy="unknown",
                    added_by=added_by,
                )
                logger.info("Resolved company from name", name=raw, provider=provider, token=token)
                return ResolutionResult(resolved=True, name=raw, attempts=attempts, company=row)

    return ResolutionResult(resolved=False, name=raw, attempts=attempts)


def seed_companies_from_catalog(catalog: Optional[SourceCatalog] = None) -> dict[str, int]:
    """Seed the `companies` table from `config/discovery_sources.yml`.

    Idempotent by construction: `upsert_company` inserts only when a name is
    not already present (case-insensitively), and on an existing name only
    updates the fields given -- so calling this any number of times against an
    unchanged catalog leaves the same row count, it does not duplicate rows.

    NOT wired into application startup. That decision belongs to whichever
    work package owns the startup path (outside WP4's file ownership) -- this
    function is provided so that wiring is a one-line call away, not a design
    decision. Call it explicitly (a CLI entry point, a migration, a future
    startup hook) when you want the table caught up.
    """
    catalog = catalog or load_source_catalog()
    inserted = 0
    updated = 0
    for company in catalog.tracked_companies:
        existing = get_company(company.name)
        upsert_company(
            company.name,
            provider=company.provider,
            careers_url=company.careers_url,
            api_url=company.api_url,
            tags=company.tags,
            sponsorship_policy=company.sponsorship_policy,
            enabled=company.enabled,
            added_by="catalog",
        )
        if existing is None:
            inserted += 1
        else:
            updated += 1
    return {"inserted": inserted, "updated": updated, "total": len(catalog.tracked_companies)}


def _to_yaml_entry(company: dict[str, Any]) -> dict[str, Any]:
    """One `companies` row, shaped exactly like a `tracked_companies` entry.

    Field set and order matches `source_catalog._load_company`'s expectations
    (and the hand-authored YAML's own order) so a round-tripped file loads
    identically to a hand-edited one. Bookkeeping columns the YAML has never
    carried (added_by, added_at, last_polled_at, cap_exempt, id) are dropped.
    """
    return {
        "name": company["name"],
        "enabled": bool(company["enabled"]),
        "provider": company.get("provider") or "",
        "careers_url": company.get("careers_url") or "",
        "api_url": company.get("api_url") or "",
        "tags": list(company.get("tags") or []),
        "sponsorship_policy": company.get("sponsorship_policy") or "unknown",
    }


def export_catalog_to_yaml(path: str | Path, *, source_yaml_path: Optional[str] = None) -> None:
    """Write the `companies` table back out in the catalog YAML's own format.

    Guardrails stay untouched: `title_guardrails` and `body_guardrails` are
    regexes under human review, not data derived from any table, so they are
    read verbatim from the source YAML (default: the configured
    `discovery_sources.yml`) and carried through byte-for-byte as parsed
    values. Only `tracked_companies` is regenerated, from the `companies`
    table, in `list_companies()`'s deterministic (name-sorted) order -- so
    two exports with no intervening writes to `companies` produce identical
    output, which is what `make export-catalog`'s reviewable diff depends on.
    """
    source_path = Path(source_yaml_path or settings.resolved_discover_source_config_path)
    raw_text = source_path.read_text(encoding="utf-8")
    payload = yaml.safe_load(raw_text) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"{source_path} is not a YAML mapping; cannot export a catalog onto it")

    companies = list_companies()
    payload["tracked_companies"] = [_to_yaml_entry(company) for company in companies]

    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, width=1000),
        encoding="utf-8",
    )
    logger.info("Exported catalog", path=str(out_path), companies=len(companies))
