# North Star Discovery — How It Actually Works

**Status: current, as of 2026-09-08.** This describes the system after the
agentic rearchitecture landed (`docs/northstar_implementation_plan.md`,
27 commits, `26cf6c6..HEAD` on `feat/northstar-agentic`; 569 passed, 56
skipped, 0 failed). Commits `a6c71d0` and `e33a2cb` closed every gap the
first version of this document listed in §7, and `79acb75` replaced the
guessed Indeed/Dice schemas with the real ones — see that section for what
is actually true now. For the reasoning
behind these decisions, read
`docs/northstar_agentic_discovery.md` — this document only covers what was
actually built, verified against the source rather than the plan. Where the
plan and the built system disagree, this document follows the code and says
so.

For the pre-rearchitecture design (the closed-catalog search form, saved
searches, rule-based suggestions) and why several of today's rules exist —
in particular the three-dismissal threshold below — read
`docs/discovery_feature.md`, now marked historical where superseded.

---

## 0. The one-sentence version

Criteria live in a brief the user writes and owns, not a form. The server
fetches and filters for free; a Claude session does the judgement a regex
cannot, under the user's own subscription, by answering prompts the server
prepares but never sends anywhere itself. The browser is where anything gets
written or published.

---

## 1. The three planes, as built

The design in `docs/northstar_agentic_discovery.md` §2 names three planes —
universe (recall), judgment (precision), steering (control). Here is what
each one actually is in the source tree today.

### Steering plane — the brief and the plan

- `resume_agent/services/brief_service.py` (`BriefService`) — the North Star
  Brief: prose/YAML the user owns, versioned, immutable once accepted.
  `north_star_briefs` and `brief_edit_proposals` (added in
  `resume_agent/storage/user_store.py`, commit `a16af2a`) back it.
  `save_new_version` / `accept_version` / `accept_proposal` are, per the
  module's own docstring, the *only* places a brief version is ever written —
  `create_brief_proposal` is the only write the dismissal path can reach, so
  a dismissal pattern can never silently become a criteria change.
- `discover.triage`, `brief.compile`, `brief.propose_diff`, `company.evidence`,
  `search.plan` — the five task files in `resume_agent/prompts/library/`
  (commit `9c460db`). **All five are now genuinely rendered and invoked**
  (`brief.compile`/`brief.propose_diff` from `brief_service.py`,
  `discover.triage`/`fit.evaluate` from `discover_roles_service.py`,
  `company.evidence` from `web_research`, `search.plan` from `plan_search`).
  `search.plan` was the exception until commit `a6c71d0`: `plan_search` used
  to build its plan mechanically in Python and tell the session, in a
  comment, to separately go read `search.plan.md`'s RULES itself. It now
  calls `get_llm_service().prepare_task("search.plan", ...)` directly — the
  same two-phase pattern `fit_prepare`/`triage_prepare` use — so the RULES
  file (estimate cost honestly, make skips as visible as includes, never
  propose more than 40 roles, ask at most one clarifying question) actually
  governs the plan the session produces, rather than being separate reading
  material next to a plan Python already built. One consequence: `plan_search`
  no longer calls `ctx.elicit` for approval — there is no finished plan left
  to elicit approval on at the point the tool returns, since the plan now
  only exists after the session answers the rendered prompt. Approval happens
  in the ordinary conversation turn instead, like every other `*_prepare`
  tool in this file.
- The `plan_search` MCP tool (below) is the live instance of "steering": it
  proposes sources, filters and an estimated yield *before* anything is
  fetched, so a sentence from the user can redirect it.

### Universe plane — four tiers, one normalizer

- **Tier A — the tracked catalog.** `resume_agent/services/discovery/
  ats_provider.py` sweeps Greenhouse/Ashby/Lever/SmartRecruiters/Workday for
  companies in the `companies` table (promoted out of
  `config/discovery_sources.yml`, commit `d410761`; the YAML remains the seed
  and export format — `make export-catalog` writes the table back out for a
  reviewable diff). The catalog is 303 companies as of this note (not 304 —
  the YAML listed Wayve twice under different casing; commit `e40423f`
  dropped the duplicate rather than let case-insensitive `upsert_company`
  silently collapse it on every seed). Free, deterministic, zero tokens.
- **Tier B — first-party job APIs (Indeed, Dice MCP).** Session-driven, same
  as Tier C: the session calls those MCPs' own `search_jobs` directly, then
  hands the raw result dicts to the `ingest_jobs(source, jobs)` MCP tool
  (commit `a6c71d0`), which is now Tier B's live entry point — it was missing
  entirely before that commit. `ingest_jobs` selects
  `resume_agent/services/discovery/job_api_provider.py`'s
  `normalize_indeed_job` / `normalize_dice_job` by `source`, reshapes each
  payload into the same stub shape `ats_provider.normalize_stub` produces,
  and runs every job through the identical guardrail-and-persistence path
  `ingest_posting` uses (`_finalize_ingested_stub`).

  Both response shapes were captured from live calls on 2026-09-08 and the
  normalizers rewritten against them (commit `79acb75`); the earlier
  versions guessed, and guessed wrong. **Dice** returns JSON — the apply URL
  is `detailsPageUrl`, remote mode comes from `workplaceTypes` plus
  `isRemote`, `jobLocation` is null, and `id` is a usable stable key.
  **Indeed** returns a single markdown string, not JSON, so `ingest_jobs`
  parses it; its `Job Id` is `JOBSEARCH_nn`, a per-response position index
  that names a different job in the next search, and is therefore never read
  as a `req_id`.

  The consequence that matters: Indeed carries **no description field at
  all**, and body guardrails over empty text return no blockers — which is
  indistinguishable from a genuinely clean posting. A bodyless stub does not
  pass the clearance and discipline exclusions, it bypasses them while
  looking filtered. So `ingest_jobs` refuses anything below
  `discover_min_extracted_text_chars` *before* consulting the guardrails,
  which in practice means every Indeed result is refused and directed to
  `company_add` instead — which is what Tier B was always for: learning
  which companies are hiring, not sourcing postings from them. Dice's
  `summary` is a truncated preview that normally clears the threshold, so
  Dice jobs do save; a clearance requirement stated below that truncation
  would not be visible to the guardrails, and hydrating Dice through
  `ingest_posting(detailsPageUrl)` is the airtight version, not yet enforced.

  `ingest_posting(url)` remains a plain Tier C fetch of a URL and
  still refuses `indeed.com` outright, since scraping Indeed's HTML would be
  exactly the credentialed-scraping pattern this project rules out when the
  same source is already reachable as a Tier B API.
- **Tier C — open web research.** The server has no web search
  (`WebSearch` is not something an MCP server it hosts can call). Two tools
  carry the division of labour: `company_add(name_or_url)` resolves a company
  to a public ATS board via `resume_agent/services/discovery/
  company_resolver.py` and writes a `companies` row (`added_by='session'`);
  `ingest_posting(url)` fetches a specific posting URL the session already
  found, via `job_api_provider.ingest_posting` → `posting_extractor.py`,
  respecting `robots.txt` and refusing LinkedIn/Glassdoor/Indeed HTML
  outright (Indeed is already covered as a Tier B *API*, so scraping its HTML
  too would be exactly the credentialed-scraping pattern this project rules
  out). Both paths run the same title/body guardrails a catalog posting
  would face, and both now thread the extracted `req_id` into
  `role_sightings` (§5, §7) — that wiring was the last of the four gaps
  commit `a6c71d0` closed.
- **Tier D — company evidence.** `web_research(question, budget, urls)`
  renders the `company.evidence` prompt over pages the session fetched for
  it, with a source URL and quote required per claim. As of commit `a6c71d0`
  (and `e33a2cb` for the storage shape), the answer is no longer thrown
  away: `company_research_record(company, token, completion)` is the write
  half — it persists each answer as a `company_evidence` row, refusing the
  *entire* completion if any answer is missing a `source_url` or a `quote`
  — and `company_evidence_get(company)` reads it back, flagging any row
  older than 180 days as stale rather than dropping it. One thing this does
  *not* do: `web_research` itself never consults `company_evidence` before
  preparing a fresh question — there is no automatic cache hit. A session
  gets persisted, cross-session memory only if it deliberately calls
  `company_evidence_get` first and decides not to re-research.

Every tier normalizes into the same stub shape, so `passes_title_gate`,
`blocking_body_matches` and the rest of the ATS-era guardrails
(`docs/discovery_ats_port_plan.md`) apply identically no matter which tier a
posting came from — this is asserted directly in
`tests/test_company_resolver.py` and `tests/test_job_api_provider.py`, which
build one stub from the ATS sweep and one from an ingest path and run both
through the real catalog's own prefilter.

### Judgment plane — a funnel that gets more expensive and sees fewer rows

Stage 0/1 (structural gates, cheap signals) stay exactly what they were:
deterministic, in `ats_provider.py` / `source_catalog.py`, no model. Stage 2
(triage) and stage 3 (fit, tailor) now run in the session via the two-phase
protocol described next. `resume_agent/services/discovery/freshness.py`
(§6) sits alongside all of this as pure evidence, not a stage with a verdict.

---

## 2. The two-phase session protocol, and why it exists

**Why:** MCP sampling (`sampling/createMessage`) is the protocol feature that
would let a server ask the client's already-connected model a question
mid-tool-call. Claude Code does not implement it, and the 2026-07-28 MCP spec
revision deprecated sampling outright in favour of a mechanism Claude Code
also does not document. So there is no server-initiated completion anywhere
in this system — the server cannot, at any point, hand a prompt to a model
itself. **This one constraint is why the protocol below exists at all,** and
it's argued at length in `docs/northstar_agentic_discovery.md` §6.1 and in
`resume_agent/llm/session_executor.py`'s own module docstring.

**The mechanics** (`resume_agent/llm/session_executor.py`, WP1a, commit
`4b97bb3`):

1. `LLMService.prepare_task(task_id, **variables)` renders a registered
   task's prompt — reusing the exact `get_task` / `task.render` path
   `run_task` uses, so the prepared prompt is byte-identical to what the
   headless path would have sent — and returns a `PreparedTask` (`task_id`,
   `tier`, `expects_json`, `system`, `human`, `schema_hint`,
   `prepare_token`). Nothing here touches a provider or the network.
2. The calling session — a Claude Code conversation — reads `system`/`human`
   and answers, in its own turn, under the user's own subscription and
   chosen model.
3. `accept_completion(prepare_token, text)` validates that answer against
   the *specific* preparation it claims to complete (`prepare_token` is an
   HMAC over the task id and a hash of the rendered messages, held in the
   cache store with an hour's expiry — an integrity check against a mismatch,
   not an authentication boundary) and returns what `run_task` would have:
   a parsed dict for `output: json` tasks, stripped text otherwise.

`run_task` and `invoke_structured` are untouched and remain the headless
path (Ollama, or an opt-in API-key provider) — nothing about this protocol
requires removing them.

**For a multi-step pipeline** (fit: 3 model calls; tailor: 7), a single
prepare/record pair is not enough — the session cannot block on itself
mid-tool-call while a multi-step pipeline waits for an answer. WP1b
(`resume_agent/pipelines/resumable.py`, commit `e3b15d3`) extends the same
idea to a whole `Pipeline.run`:

- A step that needs a completion the tape doesn't have raises
  `NeedsCompletion(prepared_task)`. `Pipeline.run(context, only=...)` already
  supports running a named subset of steps — resumable.py never runs a step
  partway and resumes mid-step; it re-runs from the last *fully completed*
  step with `only=` the rest, which is "resume-from-step, not mid-step
  continuation."
- `start_fit` / `start_tailor` / `start_tailor_preview` begin a run and
  return either a `Suspended` (the next `PreparedTask`, plus a `run_id`) or a
  `Finished` result (rare — every call the run needed was already answered on
  the tape, e.g. an agent-level cache hit).
- `resume(run_id, prepare_token, completion_text, services)` rehydrates the
  context from nothing but the stored row (proving a fresh process can pick
  it up — the cross-process test drops every in-memory reference first),
  appends the completion to the tape, and re-runs.
- Completions are matched by `(task_id, Nth occurrence of that task_id)`
  within the tape, not a global sequence number — `understand_inputs` runs
  the resume-parse and JD-analysis calls concurrently, and a global counter
  would replay answers into the wrong calls depending on thread scheduling.

One correctness fix this required: a step raising `NeedsCompletion` used to
be indistinguishable from a step that failed, so the three agents that
degrade gracefully on a real provider error (ATS scoring, humanizing, metric
stripping) were catching the suspension in their `except Exception` and
returning a placeholder score instead of waiting — a run could report a
75/75 ATS score that nothing had actually computed. `PipelineSuspended` (fix
commit `487cd6e`) is now re-raised ahead of that handling.

---

## 3. The MCP tool surface — 30 tools on `northstar-jobs`

`resume_agent/agent/mcp_discovery.py`. Same module path as before the
rearchitecture (so existing `claude mcp add` registrations survive), 30
`@mcp.tool()`-decorated functions as of this note (up from 7 pre-rearchitecture,
27 at the previous revision of this document) — verified directly against the
running server, not assumed:
`.venv/bin/python -c "import asyncio; from resume_agent.agent import mcp_discovery as m; print(len(asyncio.run(m.mcp.list_tools())))"`.
The server's own docstring states the law every tool obeys: **the
deterministic engine does retrieval and filtering for no tokens and no API
cost; the model spends context only on the judgement left over.**
`discover_role` is the only tool that can return a whole posting; everything
else returns compact summaries, capped at roughly `tool_rendering.TOKEN_CAP`
tokens and paginated — cut at a clean boundary with an explicit "N more, call
again with X" note — never silently truncated.

Grouped under the same four headings the design doc's §8 uses (steering /
universe / inbox and judgment / handoff), adapted to what actually shipped —
the tool names and the exact assignment of a few tools differ from §8's
proposal: `discover_web_research` became `web_research`; `sweep_status` was
folded into `discover_status` (placed under Steering below, since it reports
brief state rather than only catalog size); `resume_sync` was never built.
`company_research` maps onto two tools rather than one: `web_research` (above)
already *is* the plan's `company_research_prepare` — its own docstring says
so — and `company_research_record` (commit `a6c71d0`) is the write half that
did not exist until this revision, persisting the answer as `company_evidence`
rather than discarding it. `ingest_jobs` (Tier B's entry point) and
`company_evidence_get` (reading persisted evidence back) are also new since
the previous revision of this document, both from the same commit:

### Steering
| Tool | When to prefer it over a neighbour |
|---|---|
| `discover_status()` | Call first in a new session, or whenever `discover_search` behaves unexpectedly. Cheapest possible call — no search, no model. Reports catalog size, active brief version, last inbox change. |
| `brief_get()` | Call before searching or triaging — the brief is the only place criteria live, and `triage_prepare` reads `core_domain`/`centrality_test` from it by default. |
| `brief_author(body_yaml, note)` | The first brief, or a wholesale rewrite the user fully dictated. Saves a draft; never activates it. |
| `brief_propose_edit(diff, rationale)` | After noticing a real pattern (repeated dismissals, an explicit "yes, drop X"), against an *existing* active brief. Records a proposal only — never merges, never writes a version. |
| `brief_list_proposals(status)` | Recover a `proposal_id` you don't already have from this turn. |
| `brief_adopt_proposal(proposal_id, merged_yaml)` | The only tool that turns a proposal into a new draft version. Still not active. |
| `brief_accept(version)` | Only after the user has read a draft and explicitly approved it. Immutable once called — a further edit is a new, higher version. |
| `plan_search(intent)` | Before every `discover_search`, once per session at least — the workflow's central beat: say what a search would do before running it. Deliberately has no `_record` counterpart (see its own docstring): nothing about a plan needs persisting, its only destinations are the conversation and the `discover_search` call that follows approval. |

### Universe
| Tool | When to prefer it over a neighbour |
|---|---|
| `discover_search(...)` | Tier A only (the tracked catalog) — does not touch Indeed, Dice, or the open web. Prefer `plan_search` first when the brief hasn't been read this session; call this directly for a narrow one-off or a repeat search. |
| `company_add(name_or_url)` | Growing the catalog permanently — a one-time cost that pays off on every future sweep. Prefer a URL over a bare name: a URL is checked deterministically against known ATS patterns; a bare name requires guessing board tokens. |
| `ingest_posting(url)` | A specific posting URL you already found with your own tools (not this server's — it has none). Runs the same hard body guardrails the ATS sweep runs. |
| `ingest_jobs(source, jobs)` | One or more Tier B job payloads you already pulled from the Indeed or Dice MCP yourself. Same guardrails and persistence path as `ingest_posting`, via the shared `_finalize_ingested_stub`. Indeed returns markdown and no body, so its results are refused and routed to `company_add`; Dice saves. Payloads verified live (§7). |
| `web_research(question, budget, urls)` | A genuine research question the posting can't answer (tooling culture, interview format, immigration practice). Call once without `urls` to be told to go search; call again with `urls` to get the sourced, quoted answer. This *is* the plan's `company_research_prepare` — there is no separate tool by that name. |
| `company_research_record(company, token, completion)` | Persist your `web_research` answer as `company_evidence`. All-or-nothing: any answer missing a `source_url` or a `quote` rejects the whole completion, not just that answer. |
| `company_evidence_get(company)` | Read back previously recorded `company_evidence` for a company — free, no fetch, no model. Flags rows older than 180 days as stale rather than hiding them. Does not get consulted automatically by `web_research`; call it yourself before deciding whether to re-research. |

### Inbox / judgment
| Tool | When to prefer it over a neighbour |
|---|---|
| `discover_list(inbox_state, search, limit, offset)` | Re-reading what a sweep already saved — no fetch, no ranking, effectively free. Prefer `discover_search` when you actually want the feeds re-polled. |
| `discover_role(role_id, text_offset)` | The only tool returning a full job description — deliberate, since reading a whole feed into context would filter worse than a regex and cost real money. Includes freshness evidence (§6). |
| `discover_shortlist(role_id, comment)` / `discover_dismiss(role_id, reasons, comment)` | Recording a decision. Cite a reason from what the brief can actually express (level, domain, location, sponsorship, interview format) on dismiss — three or more citing the same reason are what feeds a brief edit proposal. |
| `discover_open_in_tailor(role_id)` | Legacy — hands back a raw seed payload for a caller building its own Tailor request by hand. Prefer `tailor_start` for an actual pipeline run and a reviewable draft. |
| `triage_prepare(role_ids, core_domain, centrality_test)` / `triage_record(role_ids, token, completion)` | Batch judgement over many roles at once ("is this posting's core work central, or a footnote?") — cheaper than reading each with `discover_role`. Defaults `core_domain`/`centrality_test` from the active brief. |
| `fit_prepare(role_id)` / `fit_record(role_id, run_id, token, completion)` | A full fit verdict for one role, persisted through the identical path `evaluate_role_fit` uses so the web UI shows the same score. **Multi-turn** — see §4, this is the tool most likely to surprise you if you expect one round trip. |
| `compare_roles(role_ids, offset)` | Comparing several roles' already-recorded fit/triage/freshness — pure formatting, never calls a model. If a role shows "not evaluated"/"not triaged", the fix is to run the corresponding `*_prepare` tool, not to guess. |

### Handoff
| Tool | When to prefer it over a neighbour |
|---|---|
| `open_in_app(role_id \| run_id, view)` | Get a signed-in deep link into the browser — the only place a role or a draft actually gets approved and published. Checked against the current user first; refuses rather than link to someone else's data. |
| `tailor_start(role_id)` | An actual reviewable, persisted draft (writes a strategy brief row). Multi-turn, same shape as `fit_prepare`/`fit_record`. Never calls Google Docs — publishing only ever happens from the app via `build_publish_pipeline`, after human approval. |
| `tailor_dry_run(role_id)` | "Is this worth tailoring?" without writing anything — a real tailoring pass whose diff is shown and discarded, not a summary of a stored verdict. Not free: still multi-turn. |
| `tailor_record(run_id, token, completion)` | Answers one question of a `tailor_start` **or** `tailor_dry_run` exchange — both funnel through this one tool. |
| `tailor_status(run_id)` | Read-only progress poll. Never advances a run, never consumes a completion — use this to check in without spending anything. |

---

## 4. The keyless path — precisely

The plan's definition of done requires search, triage, fit and tailor to all
complete through the session with `GROQ_API_KEY`, `OPENAI_API_KEY` and
`ANTHROPIC_API_KEY` all unset. `tests/test_northstar_e2e.py` is the
executable proof of this, run inside a `socket.socket` patch that fails any
outbound connection, so "no key, no network, no exception" is the only way
the test passes. It walks the whole workflow and asserts the *exact* ordered
list of task ids the session was asked at each stage:

| Stage | Runs keyless? | Task ids the session answers, in order |
|---|---|---|
| Search (`discover_search` / `DiscoverRolesService.search_roles`) | Yes — no model touched at all. `llm_service=None` forces the deterministic enrichment fallback. | (none) |
| Triage (`triage_prepare`/`triage_record`) | Yes, one round trip. | `discover.triage` |
| Fit — via `DiscoverRolesService.prepare_role_fit` | **No.** See below. | — |
| Fit — via `resumable.start_fit` (what `fit_prepare`/`fit_record` actually drive) | Yes, multi-turn. | `resume.parse`, `jd.analyze`, `fit.evaluate` |
| Tailor — via `resumable.start_tailor` (what `tailor_start` drives) | Yes, multi-turn. | `resume.parse`, `jd.analyze`, `fit.evaluate`, `strategy.build_brief`, `tailor.medium`, `resume.humanize`, `ats.score` |

**The one documented gap:** `DiscoverRolesService.prepare_role_fit` — a
method that exists, is tested, and is used internally — **cannot** complete
keyless, and its own docstring says so. It renders `fit.evaluate` for the
session, but reaching that point requires
`_fit_understanding_context` to run the pipeline's `understand_inputs`
step first, which calls `services.llm_service.run_task(...)` for
`resume.parse` and `jd.analyze` — two real, blocking, headless provider
calls, not `prepare_task` renders — before `fit.evaluate` is ever prepared.
With no API key configured and no Ollama reachable, those two calls fail and
`prepare_role_fit` never gets as far as preparing anything for the session to
answer. `tests/test_northstar_e2e.py::test_prepare_role_fit_cannot_complete_keyless`
pins this failure directly against the real, keyless `LLMService`.

The actual keyless route for a full fit evaluation is
`resume_agent.pipelines.resumable.start_fit`, which suspends on all three
calls (`resume.parse`, `jd.analyze`, `fit.evaluate`) in turn — and this is
what `fit_prepare`/`fit_record` on the MCP server drive (fixed in commit
`99a2eb6`, after `db4f142` shipped `fit_prepare` routing through the
keyless-incapable `prepare_role_fit` by mistake). So: **on the MCP server as
it ships today, `fit_prepare` is genuinely keyless** — the multi-turn
resumable spine, not the single-shot `prepare_role_fit`, is what it calls.
`prepare_role_fit` remains in the codebase as a still-tested, still-real
method; just not the keyless path, and not what any MCP tool calls.

`tailor_start`/`tailor_dry_run` drive the same resumable spine and are
keyless the same way, across all seven task ids the tailor pipeline needs —
including the strategy brief and the tailoring rewrite itself, not only
resume parsing and JD analysis.

---

## 5. Freshness as evidence — and the explicit refusal to say "ghost job"

`resume_agent/services/discovery/freshness.py` (WP5, commit `3e075d6`,
`req_id` wiring commit `0187d29`, fully connected to storage in commit
`a6c71d0`) computes, from `role_sightings` alone (one row per poll — the live
paths that record one, as of this note, are the ATS sweep,
`discover_roles_service.py:830`, and `_finalize_ingested_stub`,
`mcp_discovery.py:1260`, the single shared write path both `ingest_posting`
and `ingest_jobs` call), with **no model call and no network**:

- `days_since_first_sighting` — age from the first time this system actually
  saw the posting, not the ATS's self-reported `posted_at`, which a board
  can bump on every repost and which a single fetch has no way to catch.
- `repost_count` — same company + normalized title reappearing under a new
  `req_id`.
- `board_duplicates` — near-identical open reqs on the same board right now.
- `resurrections` — gaps in the sighting series.
- `body_drift` — the body hash changed without `posted_at` moving.

**It refuses, by design, to ever emit a verdict.** No `is_ghost`, no ghost
score, no `legitimate`/`suspicious` flag — the module's docstring argues this
at length and two tests enforce it structurally (a recursive key scan over
live output, plus a source scan that would catch a verdict field added on a
branch no other test happens to exercise). The reasoning, faithfully:
nobody can actually tell a slow-to-fill req from evergreen-pipeline theatre
from sighting metadata alone; a verdict is sticky in a way evidence is not —
the moment a boolean exists, every downstream caller reads it as ground
truth and stops looking at what it was computed from; and a verdict here
would be this module's opinion wearing a fact's clothes. `discover_role` and
`compare_roles` present the output as a one-line human summary ("open 94
days · reposted 2× · 7 near-identical reqs") and leave the human to decide.

**Known gap, honestly recorded in the commit that shipped freshness, now
closed:** at the time `role_sightings` landed, `normalize_stub` did not yet
emit the ATS's own job id, so `req_id` was always `None` and `repost_count` /
`body_drift` reported `0`/`False` against real data — the metrics were
correct, their input just wasn't wired up. `req_id` wiring (commit `0187d29`)
extracted the id correctly but then `ingest_posting` hardcoded `req_id=None`
into the `record_role_sighting` call regardless — a second instance of the
same class of bug, closed in commit `a6c71d0`. `req_id`'s *availability* is
still uneven across ATS boards and Indeed/Dice payloads, which is a separate,
narrower gap — see §7.

---

## 6. Registering the server, and how a deep link hands off to the browser

Register with:

```
claude mcp add northstar-jobs -- /path/to/.venv/bin/python -m resume_agent.agent.mcp_discovery
```

The user is resolved from `RESUME_AGENT_USER_EMAIL` if set; otherwise
automatically when the local database holds exactly one signed-in (Google
OAuth) user. With several signed-in users and no env var set, every tool
refuses rather than guessing — acting for the wrong user would write to
someone else's inbox. `DISCOVER_ENABLED=true` and `DISCOVER_PROVIDER=ats_api`
must also be set (both default off/`none`) for Tier A search to do anything.

**Handoff.** `open_in_app(role_id=..., view="role")` and
`open_in_app(run_id=..., view="tailor")` build a URL from
`settings.frontend_url` (`FRONTEND_URL`) — `/discover/role/{id}` or
`/tailor/run/{run_id}` — after checking the role or run belongs to the
current user (an unowned or unknown id both come back as "not found," never
a permission error, matching the convention `GET /api/discover/tailor-runs/
{run_id}` already uses in `api/routers/discover.py`). `tailor_start` and
`tailor_record` return the same URL directly once a run exists, so the
session rarely needs to call `open_in_app` for a run it just started.

The frontend drives this from the existing tab state rather than a router
library (commit `1c318b9`): a URL is parsed on load, held in
`sessionStorage` the moment it's seen (because Google sign-in is a
full top-level redirect that would otherwise drop the original path and land
a signed-out visitor on the default tab), and applied once authentication
completes; one effect keeps the URL in sync with what's on screen so a
reload or a copied link lands in the same place. `/tailor/run/{run_id}`
today reports run status only (which step is in flight, whether a completion
is owed) — it does not yet load the draft into `TailorResume.jsx`'s diff
review; that is explicitly out of scope of what shipped (noted in the same
commit).

Publishing is untouched throughout: neither `tailor_start` nor
`tailor_dry_run`'s underlying pipelines have a Google Docs write step at
all — that step exists only in `build_publish_pipeline`, run from the app
after a human reviews and approves.

---

## 7. Known limitations

The four gaps a previous revision of this document documented — `search.plan`
never rendered (§1), Tier B with no entry point, Tier C's `req_id` dropped
before storage, and `company_evidence` never written (all three previously
below, in this section) — were all closed in commits `a6c71d0` and `e33a2cb`.
Each claim below was checked directly against the current source, not
inferred from a commit message. What remains is narrower:

- **Tier B is verified now, and the verification changed the design.** Both
  MCPs were called live on 2026-09-08 and the normalizers rewritten against
  the captured payloads (commit `79acb75`), which are the test fixtures. The
  earlier "unreachable, so these are plausible key names" note was wrong on
  both counts: the MCPs are reachable, and the guesses missed. Dice's apply
  URL is `detailsPageUrl` (so every Dice job had previously normalized with
  no URL and an empty dedupe key) and its remote mode lives in
  `workplaceTypes`/`isRemote`. Indeed returns markdown rather than JSON.

  What genuinely remains: **Dice's `summary` is a truncated preview, not a
  body**, so the guardrails read roughly 500 characters cut mid-word, and a
  clearance requirement stated below that truncation is invisible to them.
  Hydrating Dice through `ingest_posting(detailsPageUrl)` would close it and
  is not enforced. Indeed supplies no body at all, which is why every Indeed
  result is refused rather than saved — see the Tier B entry in §1 for why a
  bodyless stub bypasses the exclusions instead of passing them.

  One asymmetry worth naming: `ingest_posting` (Tier C) applies **no**
  minimum-body floor. That is defensible — it fetched and parsed a real
  page, so the guardrails did read an actual body — but it is now the only
  ingest path without one.
- **Tier C's `req_id` now reaches storage, but its *availability* is
  partial and board-dependent — this was always true and is unchanged by the
  wiring fix.** `_finalize_ingested_stub` (shared by `ingest_posting` and
  `ingest_jobs`) now threads `stub.get("req_id")` into the
  `record_role_sighting(...)` call rather than hardcoding `None` — confirmed
  by reading `mcp_discovery.py` directly. But the id has to exist in the
  fetched page to begin with: confirmed against one live board, an Ashby
  posting's JSON-LD `identifier` matches that same posting's id in the Ashby
  API exactly (commit `0187d29`). Lever's JSON-LD omits the field entirely.
  Greenhouse and SmartRecruiters now render client-side, so their raw HTML
  carries no JSON-LD at all for `ingest_posting`/`ingest_jobs` to read — both
  are already covered by the structured Tier A API path instead, which gets
  its own `req_id` from the feed directly rather than needing JSON-LD. No id
  is ever derived from a URL, because a URL-derived id would manufacture a
  fake repost the moment the URL changed.
- **`prepare_role_fit` still cannot run keyless; `resumable.start_fit` (what
  `fit_prepare` actually drives) remains the keyless route.** Unchanged
  since the previous revision of this document — see §4 for the full
  mechanics. `DiscoverRolesService.prepare_role_fit`
  (`resume_agent/services/discover_roles_service.py:1169`) still exists,
  still runs `_fit_understanding_context` (two blocking, headless
  `llm_service.run_task` calls) before it can prepare anything for the
  session, and still fails with no API key and no Ollama reachable — its own
  docstring says so, and `tests/test_northstar_e2e.py::
  test_prepare_role_fit_cannot_complete_keyless` pins the failure directly.
  No MCP tool calls `prepare_role_fit` (confirmed by searching the tree for
  its callers outside tests): `fit_prepare`/`fit_record` call
  `_service().start_role_fit` / `continue_role_fit`, which route through
  `resumable.start_fit` — the multi-turn, genuinely keyless spine.
- **WP8 (scheduled sweeps) is deliberately unbuilt.** No scheduler, no
  digest-generation code, nothing under a "sweep" name exists in the
  codebase as of this note. The plan gates it on Tier A (universe growth)
  and Tier C (`ingest_posting`, freshness) being in real use first, and that
  gate has not been declared met.
- **The deep-link browser click-through was verified with a locally minted
  test session, never against a real Google sign-in.** The `/discover/
  role/{id}` and `/tailor/run/{run_id}` routes (§6, commits `1c318b9` and
  `9a3982b`) were exercised end to end — signed-in, signed-out (where
  `sessionStorage` holds the link across the OAuth redirect), cross-user
  isolation (a link to another user's role or run 404s rather than leaking
  a permission error), and error states — but every pass used a session
  minted directly for the test rather than a live round trip through
  Google's own sign-in flow. No automated frontend test exercises this at
  all (no test file under `frontend/src` references either route; the
  Playwright suites in `tests/test_frontend_e2e.py` and `tests/
  test_frontend_playwright.py` cover the Tailor form, not the deep-link
  routes), so this verification was manual, and a real Google sign-in
  redirect remains unverified.

---

## 8. Where to look next

- `docs/northstar_agentic_discovery.md` — the design rationale (read this
  for *why*, especially §6.1 on who pays for a model call and §9 on the
  MCP-Apps-vs-deep-link decision).
- `docs/northstar_implementation_plan.md` — the build order, acceptance
  criteria per work package, and the five new prompt files verbatim.
- `docs/discovery_feature.md` — the pre-rearchitecture spec, now marked
  historical where superseded; kept for the rationale behind rules this
  system still follows (the three-dismissal threshold, no hidden
  personalization).
- `docs/discovery_ats_port_plan.md` — the ATS provider layer (Tier A) this
  rearchitecture builds on unchanged: feed quirks per provider, hydration
  budgeting, body pruning.
- `tests/test_northstar_e2e.py` — the executable statement of the keyless
  path; read it before trusting a claim in §4 above over what the test
  actually asserts.
