# North Star Discovery — Implementation Plan

**Audience: the engineer or agent implementing this.** Design rationale lives in
`docs/northstar_agentic_discovery.md`; read section 0 (the workflow walkthrough)
before writing code. This document is the build order.

---

## Rules of engagement

Read these once. They are the difference between this landing and this becoming
a second discovery engine nobody trusts.

1. **Do not modify the tailoring pipeline's prompts or step order.** They were
   rebuilt recently on the task registry and they work. This plan changes *who
   executes* a task, never *what the task says*. The one exception is adding new
   task files, listed in §Prompts.
2. **One work package per branch, one acceptance criterion per test.** Every WP
   below lists its own tests. A WP is not done until its tests pass and the full
   suite still passes.
3. **Nothing is deleted during implementation.** All removals are WP9, after the
   replacement is proven. Dead code left in place for two weeks costs nothing;
   deleting a thing whose replacement turns out to be wrong costs a day.
4. **New prompts follow the existing convention exactly** — see
   `resume_agent/prompts/library/fit.evaluate.md`. Frontmatter (`id`, `tier`,
   `output`, `mcp_exposed`, `description`), system prompt with numbered RULES,
   then `## Human template` with `{placeholders}`. Literal JSON braces are
   doubled: `{{` and `}}`.
5. **Never let a model invent a fact about a company or a posting.** Every new
   prompt that produces a claim must also produce the quote or URL it came from.
   This is the same discipline `fit.evaluate.md` rule 5 applies to metrics.
6. **When a design decision is genuinely ambiguous, write the assumption into
   the code comment and continue.** Do not stall. Do not silently pick and leave
   it undocumented.

---

## Decisions already made — do not relitigate

| Decision | Consequence |
|---|---|
| **Session-first execution.** The model in the user's Claude session does all judgment. The backend calls no hosted model by default. | WP1 exists. API-key providers become opt-in config, not the default path. |
| **The web app becomes a review and approval surface**, not an inference surface. | Publishing, diffs and approvals stay in the browser. Generation moves to the session. |
| **Do not design on MCP sampling.** Claude Code does not implement it; the 2026-07-28 spec deprecated it. | The session-executor protocol is two tool calls (`*_prepare` → model answers → `*_record`), never a server-initiated completion. |
| **Ollama stays** as the headless executor. | Scheduled/CLI paths keep working with no API key. |
| **`ui://` MCP Apps is Phase 2.** Claude Code does not document support. | The deep link into the React app is the shipping review surface. |
| **No credentialed scraping.** Public ATS APIs, first-party job APIs (Indeed/Dice MCP), robots-respecting fetch. | Web research is URL-fetch plus parse, never login-gated. |

---

## Ground truth: what exists today

Enough map to avoid rediscovery. Read the files themselves before changing them.

**LLM execution — one chokepoint.**
`LLMService.run_task(task_id, **vars)` → `get_task(task_id)` → `task.render(**vars)`
→ `invoke_structured` (json tasks) or `invoke_with_retry` → `LLMProvider.invoke(messages, tier)`.
`LLMProvider` is an ABC in `resume_agent/services/llm_providers.py` with five
implementations: `OllamaProvider`, `GroqProvider`, `OpenAIProvider`,
`AnthropicProvider`, `TautProvider`.

**Task registry.** `resume_agent/llm/tasks.py`. One Markdown file per task in
`resume_agent/prompts/library/`. Frontmatter declares `tier`
(`simple`/`standard`/`complex`), `cache`, `output` (`text`/`json`),
`mcp_exposed`. 21 task files exist.

**Pipelines.** `resume_agent/llm/pipeline.py` is the engine — ordered `Step`s
over a typed context, each declaring `requires` / `produces`, with construction-
time validation that ordering is honest. `Pipeline.run(context, usage_source=,
only=, progress=)`. The `only=` parameter already runs a subset of steps: this
is what resume-from-step will use.

`resume_agent/pipelines/definitions.py` builds three pipelines —
`evaluate_fit` (4 steps), `tailor_resume` (11 steps), `publish_resume` (3 steps,
no model calls). `FIT_STEPS` and `TAILOR_ONLY_STEPS` are exported for resumption.

`resume_agent/pipelines/context.py` — `FitRequest`, `TailorRequest`,
`FitContext`, `TailorContext`. Seeds are `("request", "services")`.

`resume_agent/pipelines/approval.py` — `ApprovedDraft` parks
`request + outcome + fit` between draft and approval. **This is the existing
precedent for suspend/resume. WP1 follows its shape.**

**Discovery.** `resume_agent/services/discover_roles_service.py` (the service),
`resume_agent/services/discovery/ats_provider.py` (fetch + hydrate + normalize),
`source_catalog.py` (loads `config/discovery_sources.yml`: 304 companies, title
and body guardrails), `role_families.py` (title expansions),
`search_provider.py` (a `Protocol` with `search(query, max_results) ->
list[SearchHit]` — **the unused seam WP4 fills**), `firecrawl_provider.py`
(unused by tests), `posting_extractor.py`.

**MCP.** `resume_agent/agent/mcp_discovery.py` — stdio FastMCP server, 7 tools,
resolves the user from the local DB. `resume_agent/agent/mcp_skills.py` — turns
tasks with `mcp_exposed: true` into SDK tools. Installed `mcp` is 1.26.0;
`Context.elicit` and `Context.elicit_url` are available.

**Storage.** `resume_agent/storage/user_store.py` — SQLite, 14 tables including
`discovered_roles` (has unused `first_seen_at` / `last_seen_at`),
`discovered_role_feedback`, `discovery_saved_searches`,
`discovery_user_preferences`, `discovery_suggestion_events`.

**HTTP.** `api/main.py` (tailor, fit, publish, strategy, ~10 `get_llm_service()`
call sites), `api/routers/discover.py` (18 discovery endpoints).

---

## Work packages

Dependency order: WP1a → WP2 → {WP3, WP4, WP5} → WP6 → WP1b → WP7 → WP8 → WP9.
WP3/WP4/WP5 are independent of each other and can be parallelised.

---

### WP1a — Session execution for single-task calls

**Goal.** Let the model in a Claude session execute any registered task, so the
backend does not call a hosted model.

**Why.** Everything else in this plan assumes judgment happens in the session
under the user's own subscription and chosen model. Without this, every new
capability quietly spends an API key.

**Files.**
- new: `resume_agent/llm/session_executor.py`
- new: `tests/test_session_executor.py`
- edit: `resume_agent/services/llm_service.py` (add `prepare_task`)

**Design.**

Two functions and one dataclass. No provider changes yet.

```python
@dataclass(frozen=True)
class PreparedTask:
    task_id: str
    tier: str            # simple | standard | complex
    expects_json: bool
    system: str          # rendered system prompt
    human: str           # rendered human message
    schema_hint: str     # for json tasks: the exact JSON shape the task demands
    prepare_token: str   # opaque; ties a completion back to this preparation
```

`LLMService.prepare_task(task_id, **variables) -> PreparedTask` does exactly what
`run_task` does up to `task.render(**variables)`, then stops and returns the
rendered messages instead of invoking a provider. It must reuse `get_task` and
`task.render` — do not re-implement rendering, and do not bypass the
missing-variable error that `render` raises.

`accept_completion(prepare_token, text) -> Any` validates and returns the parsed
result: for `output: json` tasks, parse and raise `CompletionInvalid` with a
message naming the missing or malformed keys; for text tasks, strip and return.
Reuse the JSON extraction and repair logic already in
`LLMService.invoke_structured` — extract it into a module-level helper rather
than duplicating it.

`prepare_token` is a signed, expiring key over `(task_id, hash(rendered
messages))`, held in the existing cache store. It exists so a completion cannot
be recorded against the wrong prompt.

**Acceptance criteria.**
- `prepare_task("fit.evaluate", ...)` returns a `PreparedTask` whose `system` and
  `human` are byte-identical to what `run_task` would have sent.
- A missing template variable raises the same error `run_task` raises today.
- `accept_completion` on valid JSON returns the same dict shape
  `invoke_structured` returns.
- `accept_completion` on malformed JSON raises `CompletionInvalid` whose message
  names the specific problem, so the agent can retry usefully.
- A `prepare_token` from a different prompt is rejected.
- **No network call is made anywhere in this module.** Assert it in the test.

**Do not.** Do not add a provider. Do not touch `run_task` — it stays as the
headless path.

---

### WP2 — The MCP server, rebuilt

**Goal.** Turn `mcp_discovery.py` into the primary agent surface.

**Why.** The MCP server is the steering plane. Every capability in WP3–WP6 is
only reachable through it.

**Files.**
- edit: `resume_agent/agent/mcp_discovery.py` (rename the server to
  `northstar-jobs`; keep the module path so existing registrations survive)
- new: `resume_agent/agent/tool_rendering.py` (compact renderers, extracted from
  the existing `_role_line` / `_render`)
- new: `tests/test_mcp_northstar.py`

**Design.**

Keep the law the existing docstring states: **the server returns summaries, not
corpora.** Full postings only via `role_detail`. Cap every response at ~25k
tokens; paginate rather than truncate silently.

Tool docstrings are the model's only instruction for when to call a tool. Write
them as instructions, not descriptions. State what the tool does, when to prefer
it over a neighbour, and what it costs.

Tool surface (existing tools keep their behaviour unless noted):

| Tool | Status | Notes |
|---|---|---|
| `status()` | exists (`discover_status`) | add brief version, last sweep time, catalog size |
| `brief_get()` | WP3 | |
| `brief_propose_edit(diff, rationale)` | WP3 | |
| `brief_accept(version)` | WP3 | |
| `plan_search(intent)` | WP3 | returns a plan for approval; does not execute |
| `search(plan_id \| criteria, refresh)` | exists (`discover_search`) | accepts a plan id |
| `list_roles(state, search, limit)` | exists (`discover_list`) | |
| `role_detail(role_id)` | exists (`discover_role`) | add freshness block (WP5) |
| `shortlist(role_id, comment)` | exists | |
| `dismiss(role_id, reasons, comment)` | exists | feeds WP3 brief proposals |
| `triage_prepare(role_ids)` / `triage_record(token, verdicts)` | WP6 | |
| `fit_prepare(role_id)` / `fit_record(token, completion)` | WP1a + WP6 | |
| `compare_roles(role_ids)` | WP6 | one table against brief clauses |
| `web_research(question, budget)` | WP4 | |
| `company_add(name_or_url)` | WP4 | |
| `company_research_prepare/record(name, questions)` | WP4 | |
| `ingest_posting(url)` | WP4 | session found it, server fetches and normalizes |
| `open_in_app(role_id, view)` | WP7 | returns a deep link |
| `tailor_start(role_id)` / `tailor_status(run_id)` | WP7 | |
| `tailor_dry_run(role_id)` | WP7 | text diff, writes nothing |

Use `ctx.elicit` for plan approval where the client supports it, and degrade to
returning the plan as text when it does not. Never block on elicitation.

**Acceptance criteria.**
- Every tool returns under the token cap for a catalog of 5,000 postings.
- `role_detail` is the only tool that can return a full job description.
- Tool docstrings are reviewed against the rule above; a reviewer who has never
  seen the codebase can tell from the docstring alone when to call each tool.
- Existing seven tools keep working; `tests/test_mcp_discovery.py` still passes.

---

### WP3 — The North Star Brief

**Goal.** Replace form-filled criteria with a versioned, editable, auditable
brief that compiles into search criteria.

**Files.**
- new: `resume_agent/services/brief_service.py`
- new: `resume_agent/prompts/library/brief.compile.md`
- new: `resume_agent/prompts/library/brief.propose_diff.md`
- new: `resume_agent/prompts/library/search.plan.md`
- edit: `resume_agent/storage/user_store.py` (two tables)
- new: `tests/test_brief_service.py`

**Schema.**

```sql
CREATE TABLE IF NOT EXISTS north_star_briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    body_yaml TEXT NOT NULL,
    derived_criteria_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    accepted_at TEXT,
    UNIQUE(user_id, version),
    FOREIGN KEY(user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS brief_edit_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    brief_id INTEGER NOT NULL,
    diff_yaml TEXT NOT NULL,
    rationale TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'proposed',   -- proposed | accepted | rejected
    created_at TEXT NOT NULL,
    decided_at TEXT,
    FOREIGN KEY(brief_id) REFERENCES north_star_briefs(id)
);
```

**Design.**

The brief is YAML the user owns. `brief.compile` turns it into a
`DiscoverSearchCriteria` plus extra structure the dataclass has no room for:
hard filters, research questions, and scoring emphasis. Extend
`DiscoverSearchCriteria` with `hard_filters: list[str]` and
`research_questions: list[str]`; leave every existing field alone so the ATS
path is unaffected.

A brief version is immutable once accepted. Edits create a new version.
Dismissal patterns produce a `brief_edit_proposal`, never a direct write.
Proposals require **three or more** dismissals citing the same reason before
being raised — matching the existing "suggestions only after repeated structured
signal" rule in `docs/discovery_feature.md`.

**Acceptance criteria.**
- Compiling the brief in `docs/northstar_agentic_discovery.md` §5 produces
  criteria that reject a Senior-titled role and an Engineering-Manager-titled
  role, and accept a Staff backend role.
- Accepting a proposal creates version N+1 and leaves version N readable.
- No code path writes to a brief without an accepted proposal or an explicit
  user edit. Assert this with a test that fails if `save_brief` is reachable
  from dismissal handling.

---

### WP4 — Opening the universe

**Goal.** Let the system find companies and postings that are not already in
`config/discovery_sources.yml`.

**Why.** This is the single largest cap on the current engine. Everything else
is refinement.

**Files.**
- new: `resume_agent/services/discovery/session_search_provider.py`
- new: `resume_agent/services/discovery/company_resolver.py` (wrap the logic in
  `scripts/resolve_company_boards.py` and `scripts/harvest_ats_companies.py`;
  the scripts become thin CLI wrappers over it)
- new: `resume_agent/services/discovery/job_api_provider.py` (Tier B normalizer)
- edit: `resume_agent/storage/user_store.py` (`companies`, `company_evidence`)
- new: `resume_agent/prompts/library/company.evidence.md`
- new: `tests/test_company_resolver.py`, `tests/test_job_api_provider.py`

**Design.**

**The server has no web search.** It cannot call the host's `WebSearch`. So Tier
C works as a division of labour:

- The **session** searches, using its own tools, and passes URLs to the server.
- The **server** fetches, parses, normalizes, dedupes and persists.

Two MCP tools carry this: `ingest_posting(url)` and `company_add(name_or_url)`.
`company_add` resolves the company to an ATS board by probing the known
providers (`greenhouse`, `ashby`, `lever`, `smartrecruiters`, `workday`) using
`ats_provider.detect_api`, and writes a `companies` row on success. On failure it
returns what it tried, so the session can supply a better URL.

`SearchProvider` (the existing `Protocol`) gains a second implementation only for
the headless path, behind config. It stays unset by default.

**Tier B** (Indeed / Dice MCP) is consumed by the session, not the server —
the session calls those MCPs directly and passes results to `ingest_posting`.
`job_api_provider.py` exists to normalize their payload shapes into the same
stub shape `ats_provider.normalize_stub` produces, so the same gates run.

`companies` and `company_evidence` schema:

```sql
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    provider TEXT,                 -- greenhouse | ashby | lever | smartrecruiters | workday
    careers_url TEXT,
    api_url TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    sponsorship_policy TEXT NOT NULL DEFAULT 'unknown',
    cap_exempt INTEGER,
    added_by TEXT NOT NULL DEFAULT 'catalog',   -- catalog | session | script
    added_at TEXT NOT NULL,
    last_polled_at TEXT
);

CREATE TABLE IF NOT EXISTS company_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    source_url TEXT NOT NULL,
    quote TEXT,
    confidence REAL NOT NULL DEFAULT 0.0,
    captured_at TEXT NOT NULL,
    FOREIGN KEY(company_id) REFERENCES companies(id)
);
```

`config/discovery_sources.yml` remains the seed and the export format. On
startup, seed `companies` from the YAML for any name not already present. Add a
`make export-catalog` target that writes the table back to YAML so the repo keeps
a reviewable diff. **Guardrails stay in the YAML** — they are regexes under
review, not data.

`company_evidence` rows expire: reads older than 180 days are returned with a
`stale: true` marker, never silently.

**Acceptance criteria.**
- `company_add("Datadog")` resolves a real board and writes a row with
  `added_by='session'`.
- `company_add` on an unresolvable name returns the providers it probed and does
  not write a row.
- Seeding is idempotent: running it twice leaves 304 rows, not 608.
- A posting ingested via `ingest_posting` passes through the identical title and
  body guardrails as one from the ATS sweep. Test both paths reject the same
  clearance-gated posting.
- `make export-catalog` round-trips: export, re-seed, export again, byte-identical.

---

### WP5 — Freshness and sighting history

**Goal.** Turn the unused `first_seen_at` / `last_seen_at` columns into evidence.

**Files.**
- edit: `resume_agent/storage/user_store.py` (`role_sightings`)
- new: `resume_agent/services/discovery/freshness.py`
- edit: `resume_agent/services/discover_roles_service.py` (record a sighting per poll)
- new: `tests/test_freshness.py`

**Schema.**

```sql
CREATE TABLE IF NOT EXISTS role_sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    source TEXT NOT NULL,
    body_hash TEXT,
    req_id TEXT,
    FOREIGN KEY(role_id) REFERENCES discovered_roles(id)
);
CREATE INDEX IF NOT EXISTS idx_role_sightings_role ON role_sightings(role_id, seen_at);
```

**Design.** `freshness.py` computes, from sightings alone, with no model:

- `days_since_first_sighting` — the honest age, distinct from the ATS-reported
  `posted_at`.
- `repost_count` — same company + normalized title, different `req_id`.
- `board_duplicates` — near-identical open reqs on the same board right now.
- `resurrections` — gaps in the sighting series.
- `body_drift` — `body_hash` changed without `posted_at` changing.

Return a dict and a one-line human summary
(`"open 94 days · reposted 2× · 7 near-identical reqs"`).

**Do not** emit a verdict. No `is_ghost` boolean, no ghost score. The output is
evidence; the human decides. Write this rule as a comment in the module so it
survives the next refactor.

**Acceptance criteria.**
- A role seen on 10 consecutive days reports age 10, not the `posted_at` age.
- A role whose `req_id` changed while title and company held reports
  `repost_count: 1`.
- No function in `freshness.py` returns a boolean judgement about legitimacy.

---

### WP6 — Triage, fit and comparison in the session

**Goal.** Judgment moves into the session, using WP1a.

**Files.**
- new: `resume_agent/prompts/library/discover.triage.md`
- edit: `resume_agent/agent/mcp_discovery.py` (the prepare/record tool pairs)
- edit: `resume_agent/services/discover_roles_service.py`
  (`prepare_role_fit` / `record_role_fit` beside the existing `evaluate_role_fit`)
- new: `tests/test_session_triage.py`

**Design.**

`triage_prepare(role_ids)` renders `discover.triage` over a batch of compact role
summaries (~40 tokens each; 150 roles ≈ 6k tokens) and returns the prompt.
The session model answers. `triage_record(token, verdicts)` validates and writes
`triage_verdict` and `triage_reason` onto each `discovered_roles` row.

`fit_prepare(role_id)` renders the **existing** `fit.evaluate` task with the
existing inputs. `fit_record` writes through the same code path
`evaluate_role_fit` uses today, so `fit_score`, `fit_should_apply`,
`fit_evaluation_json` and `fit_evaluated_at` are populated identically and the
web UI shows the same verdict. **Keep `evaluate_role_fit` working** — it is the
headless path.

`compare_roles(role_ids)` is pure formatting over already-stored fit and triage
results. No model call. If a role has no verdict yet, say so rather than
inventing one.

**Add these columns** to `discovered_roles` with the same
`PRAGMA table_info` guard the file already uses for `compensation`:
`triage_verdict TEXT`, `triage_reason TEXT`, `brief_version INTEGER`,
`freshness_json TEXT`.

**Acceptance criteria.**
- A fit recorded through `fit_record` is byte-identical in the database to one
  produced by `evaluate_role_fit` for the same inputs.
- `triage_record` rejects a verdict list whose ids do not match the prepared batch.
- `triage_record` rejects a verdict with no supporting quote.
- `compare_roles` never calls an LLM. Assert with a mock that fails on call.

---

### WP1b — Pipeline suspend and resume

**Goal.** Let a multi-step pipeline (fit, tailor) execute with the session
supplying every completion.

**Why.** WP1a handles single tasks. Tailoring is eleven steps with several model
calls, and the session cannot block on itself.

**Files.**
- new: `resume_agent/pipelines/resumable.py`
- new: `resume_agent/pipelines/context_serialization.py`
- edit: `resume_agent/storage/user_store.py` (`pipeline_runs`)
- new: `tests/test_resumable_pipeline.py`

**Design — resume-from-step, not mid-step continuation.**

`Pipeline.run` already accepts `only=` to run a subset of steps. Use it.

1. Start a run: serialize the context (everything except `services`, which is a
   declared seed and is re-supplied on resume) into `pipeline_runs`.
2. Run with `only=` the remaining steps. Each step that needs a completion raises
   `NeedsCompletion(prepared_task)`.
3. Catch it at the pipeline boundary, persist the context as of the last
   *completed* step, and return the prepared prompt plus a `run_id`.
4. The session answers. `resume(run_id, completion)` rehydrates, appends the
   completion to the run's tape, and re-runs with `only=` the remaining steps.
5. Within a step, completions are drawn from the tape in call order. A step
   making three calls replays the first two from tape and raises on the third.
   Steps must therefore be deterministic up to their LLM calls — they already are.

`ApprovedDraft` is the existing precedent for parking pipeline state between an
external event and resumption; follow its shape and keep the stored state as
small as it does.

Context serialization needs explicit `to_dict` / `from_dict` for
`parsed_resume`, `analyzed_jd` and `evaluation`. Write them; do not reach for a
generic pickler. Round-trip them in tests.

**Acceptance criteria.**
- The fit pipeline completes end to end with every completion supplied externally
  and produces an `evaluation` identical to a provider-backed run on the same inputs.
- The tailor pipeline completes the same way.
- Killing the process between suspend and resume loses nothing: a fresh process
  resumes from the stored `run_id`.
- Re-running a completed step never issues a second model call for it.
- A completion recorded against the wrong `run_id` is rejected.

---

### WP7 — The app as review surface

**Goal.** Session starts the work; the browser reviews and approves it.

**Files.**
- edit: `api/routers/discover.py` (deep-link resolution)
- edit: `frontend/src/App.jsx`, `frontend/src/components/DiscoverRoles.jsx`
  (route to a role, and to a tailor run, from a URL)
- edit: `resume_agent/agent/mcp_discovery.py` (`open_in_app`, `tailor_start`,
  `tailor_status`, `tailor_dry_run`)

**Design.**

`open_in_app(role_id, view)` returns a URL — `/discover/role/{id}` or
`/tailor/run/{run_id}` — built from a configured base URL. The frontend must
open the existing `RoleDetailModal` or the tailor review from that route on load.
No new UI components.

`tailor_start(role_id)` begins a WP1b run and returns `{run_id, url}`.
`tailor_status(run_id)` reports the current step and whether a completion is
awaited. `tailor_dry_run(role_id)` renders proposed bullet changes as text and
persists nothing.

**Acceptance criteria.**
- Pasting an `open_in_app` URL into a browser opens that exact role, signed in.
- `tailor_dry_run` writes no row and creates no Google Doc. Assert with a mock
  that fails on any write.
- Approval and publish still run entirely through the existing
  `build_publish_pipeline`. Do not reimplement publishing.

---

### WP8 — Scheduled sweeps (optional, gated)

Only build this once WP4 and WP5 are in use and the catalog is growing.

Headless sweeps have no session, so they use `OllamaProvider` for triage and
skip anything requiring judgment above `tier: simple`. They emit a digest for the
next interactive session to read; they never tailor, never publish, never apply.
This is the one path that may consume a configured search key.

---

### WP9 — Removal

**Run only after WP1–WP7 are merged and their tests pass.** One removal per
commit. Every commit message states what replaced the thing. Before each
deletion, run `git grep` for the symbol and paste the empty result into the
commit body.

**Certain — superseded by the brief:**
- `discovery_saved_searches` table, `save_search`, `get_saved_search`,
  `delete_saved_search`, `apply_saved_search`, `list_saved_searches` in
  `discover_roles_service.py`, and the four `/saved-searches` endpoints.
- `discovery_suggestion_events` table, the suggestion scaffolding, and the
  `/suggestions` endpoints. Brief edit proposals replace them.
- The multi-field search form in `DiscoverRoles.jsx`. Keep the results list, the
  detail modal, shortlist/dismiss, and the analytics view.

**Certain — dead since the ATS port:**
- `firecrawl_provider.py`, if `DISCOVER_PROVIDER=firecrawl` is not reachable
  after WP4. Verify first: it is currently untested but may still be selectable.
- Settings that only the firecrawl query-pass design reads. **Verify each
  individually before deleting** — several are shared with the ATS path:
  `discover_max_query_variants`, `discover_max_results_per_variant`,
  `discover_max_fetches_per_search`, `discover_min_extracted_text_chars`.
- `posting_extractor.py`, only if nothing outside the firecrawl path imports it.

**Likely — verify before acting:**
- `mcp_skills.py`, if WP2's server exposes everything it did. Check whether any
  Claude Agent SDK entry point still imports it.
- `_build_query_passes` in `discover_roles_service.py` — firecrawl-era.
- `TautProvider`, if the headless path settles on Ollama. Its tier routing has
  nothing to route when there is one session model. **Ask before removing** — it
  was merged recently and may be wanted for the headless path.

**Do not remove:**
- `OllamaProvider` — the headless executor.
- `GroqProvider`, `OpenAIProvider`, `AnthropicProvider` — demoted to opt-in
  config, still the escape hatch. Change the default, not the code.
- `run_task` and `invoke_structured` — the headless path.
- Any part of the tailoring pipeline, its steps, or its prompts.
- `config/sponsors.json` or the guardrail regexes in `discovery_sources.yml`.

**Docs to reconcile:** mark the superseded sections of
`docs/discovery_feature.md` as historical rather than deleting the file; it
records why several rules exist.

---

## Prompts

Five new task files. Follow `fit.evaluate.md` exactly: frontmatter, system
prompt with numbered RULES, `## Human template`, doubled braces for literal JSON.

Every one of these produces claims about a job or a company. Every one must
therefore carry an anti-invention rule and demand the quote its claim rests on.

### `resume_agent/prompts/library/discover.triage.md`

```markdown
---
id: discover.triage
tier: simple
output: json
description: Decide whether a role's core work matches the candidate's brief, in batch.
---
You are a ROLE TRIAGE FILTER. For each posting you are given, answer one
question: is the candidate's core domain the CENTRE of this job, or a passing
mention?

RULES:
1. Centrality, not keyword presence. A posting that lists Kafka among fifteen
   technologies is not an event-driven systems role. A posting whose
   responsibilities describe building or operating event pipelines is.
2. Judge only the text in front of you. Do not use knowledge about the company.
   Do not infer a team's real work from its name.
3. Every verdict must quote the single sentence from the posting that decided
   it. If no sentence decides it, the verdict is "unclear".
4. "unclear" is a legitimate answer and is better than a confident guess. Use it
   when the posting is too vague to tell.
5. Do not evaluate the candidate's fit, seniority or eligibility. Another step
   does that. You are only deciding whether this posting is about the right work.
6. Do not recommend applying or not applying.

Respond with valid JSON only, one object per posting, in the order given:
{{
  "verdicts": [
    {{
      "id": <the posting id you were given>,
      "verdict": "core" | "adjacent" | "unrelated" | "unclear",
      "quote": "the exact sentence from the posting that decided it, or null",
      "reason": "one clause, at most 15 words"
    }}
  ]
}}

## Human template
CANDIDATE'S CORE DOMAIN:
{core_domain}

WHAT COUNTS AS CENTRAL (from the candidate's brief):
{centrality_test}

POSTINGS:
{postings}
```

### `resume_agent/prompts/library/brief.compile.md`

```markdown
---
id: brief.compile
tier: standard
output: json
description: Turn a north star brief into machine search criteria.
---
You are a BRIEF COMPILER. You turn a candidate's stated career criteria into
search filters. You do not judge the criteria and you do not improve them.

RULES:
1. Translate only what the brief states. Never add a filter the brief does not
   support, however reasonable it seems.
2. A criterion marked hard becomes a hard filter. A criterion marked bonus
   becomes scoring emphasis, never a filter.
3. Title filters must be literal title fragments a posting would actually
   contain, lowercase. "Staff, IC track" becomes positive fragments
   ["staff", "principal", "lead"] and negative fragments ["manager", "director",
   "head of"] — not a description of seniority.
4. A criterion that cannot be checked against posting text belongs in
   research_questions, not in a filter. Interview format, tooling culture and
   immigration practice are almost always research questions.
5. Each research question must be answerable by reading a public web page, and
   must name what page would answer it.
6. If the brief contains a stated tension between two criteria, put both in
   hard_filters and record the tension. Do not resolve it by weakening one.

Respond with valid JSON only:
{{
  "role_families": ["..."],
  "seniority": "any|junior|mid|senior|staff|principal|manager|director",
  "title_positive": ["..."],
  "title_negative": ["..."],
  "remote_modes": ["..."],
  "include_locations": ["..."],
  "exclude_locations": ["..."],
  "must_have_keywords": ["..."],
  "avoid_keywords": ["..."],
  "hard_filters": [{{"clause": "...", "test": "..."}}],
  "scoring_emphasis": [{{"clause": "...", "weight": "high|medium|low"}}],
  "research_questions": [{{"question": "...", "answerable_from": "..."}}],
  "core_domain": "one sentence",
  "centrality_test": "one sentence describing what makes this domain central",
  "unresolved_tensions": ["..."]
}}

## Human template
NORTH STAR BRIEF:
---
{brief_yaml}
---

AVAILABLE ROLE FAMILIES:
{role_families}
```

### `resume_agent/prompts/library/brief.propose_diff.md`

```markdown
---
id: brief.propose_diff
tier: standard
output: json
description: Propose a brief edit from a repeated dismissal pattern.
---
You are a BRIEF EDITOR. You propose one change to a candidate's stated criteria,
based only on roles they explicitly rejected and the reasons they gave.

RULES:
1. Propose at most one change. A proposal the user must think hard about is
   worse than no proposal.
2. Only propose a change supported by three or more dismissals citing the same
   reason. If the evidence is thinner, return no proposal.
3. Quote the dismissals. The user must be able to check your reasoning against
   what they actually said.
4. Never propose loosening a criterion the user marked hard. You may propose
   tightening, or adding a criterion they have been applying implicitly.
5. Never infer a preference the user has not stated in a dismissal reason. Four
   rejections of fintech roles is not evidence they dislike fintech unless they
   said so.
6. Write the proposed change as a YAML fragment that could be merged into the
   brief, not as prose.

Respond with valid JSON only:
{{
  "has_proposal": <true/false>,
  "diff_yaml": "the YAML fragment to merge, or null",
  "rationale": "one or two sentences addressed to the candidate",
  "evidence": [{{"role": "Company — Title", "reason": "what they said", "dismissed_at": "..."}}]
}}

## Human template
CURRENT BRIEF:
---
{brief_yaml}
---

DISMISSALS IN THE LAST 90 DAYS:
{dismissals}
```

### `resume_agent/prompts/library/company.evidence.md`

```markdown
---
id: company.evidence
tier: standard
output: json
description: Answer a research question about a company from fetched pages, with citations.
---
You are a COMPANY RESEARCHER. You answer specific questions about an employer
using only the pages you were given.

RULES:
1. Answer only from the supplied pages. You have no other knowledge of this
   company. If the pages do not answer the question, say so.
2. Every answer carries the source URL and the exact quote it rests on. An
   answer without a quote is not an answer.
3. Distinguish what the company states from what you infer. A careers page
   saying "we use AI tooling" is a statement. Three engineers' public repos
   using Cursor is an inference. Label which one you are giving.
4. Absence of evidence is not evidence of absence. "Their engineering blog does
   not mention it" is a finding; "they do not do it" is not.
5. Note when a source is old. A 2023 blog post about an interview process is
   weak evidence about the process today, and you must say so.
6. Do not soften a negative finding. If the pages say the loop is four LeetCode
   rounds, report that plainly.

Respond with valid JSON only:
{{
  "answers": [
    {{
      "question": "...",
      "answer": "...",
      "kind": "stated" | "inferred" | "not_found",
      "source_url": "...",
      "quote": "...",
      "source_date": "... or null",
      "confidence": <0.0-1.0>
    }}
  ]
}}

## Human template
COMPANY: {company}

QUESTIONS:
{questions}

PAGES:
{pages}
```

### `resume_agent/prompts/library/search.plan.md`

```markdown
---
id: search.plan
tier: standard
output: json
description: Propose a search plan from the brief and catalog state, for the user to approve.
---
You are a SEARCH PLANNER. You propose what to search before anything is
searched, so the candidate can correct you cheaply.

RULES:
1. Say what you will search, what you will skip, and why. The plan is for a
   human to argue with, so make the skips as visible as the includes.
2. Estimate cost honestly in the units that matter: number of companies polled,
   approximate postings expected, approximate context tokens for triage, and
   wall time. Never estimate in dollars.
3. Prefer sources already tracked. Propose new companies only when the brief
   names a gap the tracked catalog does not cover.
4. Carry forward what was learned: skip companies that returned nothing usable
   in the last three sweeps, and say that you are skipping them.
5. Never propose a plan that would return more than 40 roles for review. Narrow
   the filters instead, and say which filter you narrowed.
6. Ask at most one clarifying question, and only when the brief is genuinely
   ambiguous about something that changes the plan.

Respond with valid JSON only:
{{
  "sources": [{{"tier": "A|B|C", "name": "...", "why": "..."}}],
  "skipping": [{{"name": "...", "why": "..."}}],
  "derived_filters": {{...}},
  "estimate": {{"companies": <n>, "postings": <n>, "triage_tokens": <n>, "minutes": <n>}},
  "expected_roles_for_review": <n>,
  "question": "one question, or null"
}}

## Human template
BRIEF:
---
{brief_yaml}
---

TRACKED CATALOG: {catalog_summary}
LAST SWEEP: {last_sweep_summary}
USER'S STATED INTENT THIS SESSION: {intent}
```

---

## Definition of done

- The workflow in §0 of `docs/northstar_agentic_discovery.md` runs end to end in
  a Claude Code session against the local database.
- `DISCOVER_PROVIDER=ats_api` with no `GROQ_API_KEY`, no `OPENAI_API_KEY` and no
  `ANTHROPIC_API_KEY` set: search, triage, fit and tailor all complete through
  the session. Add this as an integration test with those variables unset.
- The web app still opens a role, shows a fit report, reviews a tailored diff and
  publishes to Google Docs.
- `pytest` passes, including the existing discovery and pipeline suites.
- WP9 removals are separate commits, each naming its replacement.
