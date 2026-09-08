# Discovery ATS Port Plan

The ATS-first discovery path keeps the existing Discover inbox, ranking, feedback loop, and Tailor handoff intact while replacing the expensive source-acquisition layer with curated public ATS feeds.

## Why ATS-first

- Public ATS feeds are cheaper and more stable than paid search APIs.
- The app already has the product shell and persistence; the missing piece is a cheaper provider layer.
- Structured ATS payloads let discovery prefilter aggressively before fetching detail pages.

## How `ats_api` Differs From `firecrawl`

> **UPDATE (2026-09-08).** The `firecrawl` provider described below was
> removed in commit `035cae0` (WP9), superseded by `ats_api` plus the
> session-driven Tier C path (`docs/northstar_discovery.md`). `DISCOVER_PROVIDER=firecrawl`
> is no longer a valid option, and `resume_agent/services/discovery/firecrawl_provider.py`
> no longer exists. Kept below as the rationale for why `ats_api` was built
> the way it was.

- `firecrawl` started with query search results and extracted structure from fetched pages.
- `ats_api` starts with a checked-in source catalog and direct Greenhouse, Ashby, or Lever feeds.
- `ats_api` keeps detail-page fetches only for the top surviving stubs after rule-based prefiltering.

## LLM Enrichment

- LLM enrichment is optional and off by default.
- `ollama` is supported as the local, low-cost enrichment path.
- Remote providers remain explicit opt-ins and are not used for discovery itself.

## Playwright

Playwright is intentionally deferred. If added later, it should be a separate provider with an explicit allowlist and manual, low-concurrency execution rather than a default discovery path.

## Feed Field Handling

Field choices that are not obvious from the provider docs, each one a bug that
was live before:

- **`first_published`, not `updated_at`.** Greenhouse bulk-refreshes
  `updated_at`, so on a typical board nearly every posting reports the same
  recent day — including ones first published two years earlier. Ranking on it
  scored stale postings as fresh.
- **Lever `createdAt` is epoch milliseconds.** Read as a string it never parses,
  so every Lever role took the "no date" ranking penalty.
- **Locations are a list.** Providers report one primary location plus a
  separate list (`offices`, `secondaryLocations`, `categories.allLocations`).
  Filtering on the primary alone dropped multi-site roles, and include/exclude
  rules are applied per location so a role open in both London and Remote (US)
  survives.
- **`workplaceType`, not `isRemote`.** Ashby reports `isRemote: true` on plainly
  hybrid postings; only `workplaceType` is trustworthy.
- **Greenhouse is fetched without `?content=true`.** With it, the feed carries
  every job body on the board -- 8.4 MB for a single company, and 425 MB of
  cached feeds across the catalog, to display twenty results. The list is
  fetched thin and bodies come from the per-posting endpoint during hydration,
  the same two-phase path Workday and SmartRecruiters use. A board's feed drops
  roughly 20x. Ashby has no equivalent flag and stays inline.

## Two-Phase Providers

Ashby and Lever resolve everything from one list call. Greenhouse, Workday and
SmartRecruiters do not — their list endpoints return a title and little else
(Greenhouse by choice, see above), so they are fetched in two phases:

1. The title gate runs against every stub. It is cheap and discards most of the
   feed.
2. Detail pages are fetched only for title-gate survivors, under a shared budget
   (`DISCOVER_MAX_HYDRATION_FETCHES`). The budget is spent in round-robin order
   across companies, because one large Workday board can otherwise produce more
   survivors than the rest of the catalog combined and crowd it out.

Stubs past the budget are flagged `hydration_skipped` rather than dropped. They
take a ranking penalty for each thing hydration would have confirmed — location
and body — and carry a matching "not verified" blocker, because a body that was
never fetched could not be screened against `body_guardrails` at all. A skipped
stub is unchecked, not cleared.

## Feed Body Pruning

Ashby serves every posting's description inline and offers no flag to turn it
off, so its feeds were the cache after Greenhouse went thin: 184 MB, of which
74% belonged to postings that fail even the widest possible title gate.

Bodies are pruned before a feed is cached. The gate used is the widest one --
the configured positives plus every role family -- so it is a superset of any
individual search's gate, and a posting pruned here could not have passed a
narrower one either. Stubs are kept whole; only the body is dropped. The feed
cache key carries the catalog hash, so editing the guardrails re-fetches
instead of reusing a feed pruned under the old rules.

Measured across the catalog: 425 MB of cached feeds before, 82 MB after this
and the Greenhouse change together.

## Hard Exclusions

`body_guardrails.exclude` in the source catalog holds regexes for requirements
no amount of tailoring can satisfy — an active security clearance, citizenship-
only eligibility, or an explicit refusal to sponsor. These are hard drops rather
than score penalties. This matters most around Northern Virginia, which is dense
with cleared government work that is permanently inaccessible on an H-1B.

## Catalog Breadth

Discovery can only surface roles at companies the catalog lists, so breadth —
not extraction quality — is the ceiling. `scripts/harvest_ats_companies.py`
reads board tokens out of the Common Crawl URL index (no scraping) and emits a
catalog fragment to merge by hand. `scripts/build_sponsors.py` fills
`sponsorship_policy` from DOL PERM disclosure data; PERM rather than LCA,
because LCA volume shows an employer files H-1Bs while PERM volume shows it
moves people toward a green card.

Both harvest scripts now resolve boards through
`resume_agent/services/discovery/company_resolver.py` (`probe_board` /
`resolve_company`) rather than their own logic (WP4, commit `d410761`), and
the catalog they write into is a `companies` table rather than only the YAML
file — `make export-catalog` writes it back out for a reviewable diff. The
`company_add` MCP tool is the live, per-name equivalent of running
`resolve_company_boards.py` by hand; see `docs/northstar_discovery.md`.

## Not Ported

Recruitee has an adapter shape in the public docs but no board in the catalog
resolved during testing, so it was left out rather than shipped unverified.

## Driving Discovery From a Claude Session

> **UPDATE (2026-09-08).** This section described the state before the north
> star agentic rearchitecture (`docs/northstar_agentic_discovery.md`,
> `docs/northstar_implementation_plan.md`). The server is still
> `resume_agent/agent/mcp_discovery.py`, still stdio, still projects the same
> underlying service — but it registers under a different name, carries 30
> tools instead of 7, and most judgement (fit, triage) now runs as a two-phase
> exchange answered by the session's own model rather than a single call into
> this backend. See `docs/northstar_discovery.md` for the current tool
> surface, the two-phase protocol, and what does and does not run keyless.
> What follows below is updated in place rather than marked historical, since
> the underlying claims (division of labour, summaries-not-corpora, inbox
> state in SQLite) are still accurate.

`resume_agent/agent/mcp_discovery.py` is a stdio MCP server exposing the same
service the web UI uses. Register it with:

```
claude mcp add northstar-jobs -- /abs/path/to/.venv/bin/python -m resume_agent.agent.mcp_discovery
```

It resolves the local user from `RESUME_AGENT_USER_EMAIL`, or automatically when
the database holds exactly one signed-in user. It refuses to guess between
several, because acting for the wrong user writes to someone else's inbox.

The division of labour is the point. Fetching and filtering thousands of
postings across the catalog (303 tracked companies as of this note) costs no
tokens and no API spend, and rule-based filters beat a model at this:
`\bITAR\b` either matches or it does not. What is left — is this role worth
applying to, given this background — is what the model is for.

So the tools return compact summaries, capped and paginated rather than
truncated. `discover_list` gives one line per role plus its id; only
`discover_role` returns a full job description, and only for a role that was
asked for by id. Reading a whole feed into a conversation would cost real
money per run and filter worse.

Inbox state (shortlisted, dismissed, opened in Tailor, plus the newer
triage/fit verdicts and freshness evidence) lives in SQLite, so decisions made
in a session persist and are visible in the web UI, and a later session does
not re-triage the same roles.

Note that `mcp_discovery` is separate from `mcp_skills.py`, which is an
in-process server for the Claude Agent SDK rather than a stdio server a Claude
Code session can connect to.
