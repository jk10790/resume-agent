# North Star Discovery — Agentic Rearchitecture

Status: proposal. Supersedes the discovery half of `discovery_feature.md`; leaves
the tailoring half intact.

---

## 0. What the workflow actually looks like

Before any architecture, the thing being built, described the way a user
experiences it.

### Setup, once

Point it at the resume in Google Drive. Write down what you are actually looking
for, in prose. That text is what every role gets checked against, it is editable
at any time, and it is the only place criteria live.

### A session

> **You:** Anything new worth looking at this week?

It reads the brief and the resume, then says what it is about to do *before*
searching:

> **Plan:** sweep the 304 tracked companies plus Dice and Indeed for Staff+
> backend roles where distributed systems is the core of the work. Skipping the
> 12 that came back clearance-only last time. About 6 minutes. Want me to include
> the 40 companies I found last week that talk about Kafka publicly?

> **You:** Yes. And drop anything that isn't remote-first.

No form, no dropdowns. The plan changed because a sentence was said.

### The sweep

Several thousand postings come back and **the user never sees them**. Cheap
deterministic rules discard the obvious rejects first — clearance required, wrong
discipline, intern, manager titles. A few hundred survive, get compressed to
one-line summaries, and the session model reads those and asks one question of
each: *is the brief's core domain the center of this job, or a footnote?*

> **12 worth your time.** Three stand out:
>
> **Datadog — Staff Engineer, Event Platform.** Kafka in the first paragraph, not
> the tech-stack footer. Posted 4 days ago, first sighting. 340 PERM filings, so
> sponsorship is routine. Engineering blog has three posts on exactly-once
> semantics.
>
> **[Company] — Staff, Dispatch Platform.** Marketplace routing, exact Grubhub
> vocabulary. But open 94 days, reposted twice, 7 near-identical reqs on the same
> board. Probably a ghost. Your call.
>
> Dropped 6 for level — all Senior, and the brief says a lateral Senior is a step
> backward. Dropped 4 for hybrid-3-days.

Every reason traces to a clause the user wrote.

### Pushing on one

> **You:** Datadog — do they actually let you use Claude Code, and would they port
> my I-140?

Neither answer is in the posting. So it researches — engineering blog, careers
page, public repos, published hiring process — and returns findings **with their
sources**, so "they said so" is distinguishable from "I inferred it". This is the
expensive step, so it runs only on roles the user pointed at.

### Into the existing flow

> **You:** Evaluate my resume against it.

Happens in the chat: a verdict and the three reasons that mattered.

> **You:** Tailor for it.

It drafts, then returns a link. The browser shows the full posting, the resume
before and after, every changed bullet highlighted. Two edits, approve, publish
to Google Docs.

**The browser is where anything gets written or approved. The chat is where
thinking and deciding happen.** Nobody should approve a resume rewrite by reading
a diff in a terminal.

### What compounds

Four dismissals with reasons. Next session:

> You've passed on 4 roles in 3 weeks, all for "too much people management in the
> scope." Add that to your brief as a hard filter?

Yes puts it in the brief, in writing, visible and deletable. **Nothing about
matching changes unless the user agreed to it.** No silent learning.

### Who does the thinking

The model in the user's own session — their subscription, their choice of model.
The server never calls an AI; it fetches feeds, stores rows, remembers decisions.
That is why this adds no bill. See §6.1 for what that constrains.

### Versus today

An 8-field form, a Search button, and a ranked list from 304 companies with no
explanation. The plan you can argue with, the research into things absent from
the posting, the reasons quoting your own words, the brief that learns out loud —
none of it exists.

---

## 1. What is actually wrong today

The current discovery engine is good at the thing it does and the thing it does
is too small.

`ATSAPIProvider` sweeps 304 hand-listed companies (`config/discovery_sources.yml`)
across Greenhouse / Ashby / Lever / SmartRecruiters / Workday, gates titles with
`ROLE_FAMILY_EXPANSIONS`, gates bodies with clearance/citizenship regexes, ranks,
and writes into `discovered_roles`. It costs nothing, it is deterministic, and
`"\bITAR\b"` filters better than a model does. All of that is worth keeping.

The cap is not precision. It is **recall and steering**:

| Limit | Consequence |
|---|---|
| Closed universe — 304 YAML companies | A company not in the file does not exist. No amount of downstream judgment fixes that. |
| No web search | Cannot find the employer, only re-poll the ones already known. `search_provider.py` / `firecrawl_provider.py` are an unused seam. |
| Filters are dropdowns | `seniority: staff`, `role_families: [...]`. The user's real criteria — "event-driven systems as the core of the job, not a side concern", "a team where Claude Code is normal" — are not expressible. |
| No freshness model | `posted_at` is trusted as-is. 18–27% of listings are ghost jobs by the conservative studies, up to 47% by others. Reposts read as new. |
| Judgment is one-shot | Search runs, ranks, stops. There is no loop that notices "this sweep returned four rows, widen it". |
| Criteria that never appear in a JD | Interview format, AI-tooling culture, I-140 porting practice, whether the backend *is* the product. All decisive. None in the posting text. |

Restated: the system is **retrieval-bounded, not judgment-bounded**. A better
model downstream of a closed corpus returns the same roles, more eloquently.

---

## 2. The reframe: three planes

Discovery is not "search once with filters". It is a steerable research loop with
three separable planes. Today the app has a weak plane 1, a partial plane 2, and
plane 3 is a form.

1. **Universe (recall)** — how a posting enters the system at all.
2. **Judgment (precision)** — turning a posting into a ranked, *explained*
   decision against one person's north star.
3. **Steering (control)** — the live conversation that reshapes 1 and 2 mid-run.

Everything below is an answer to "which plane does this belong to".

---

## 3. Target architecture

One engine. Three faces. No logic in any face.

```
   Steering plane
   ┌──────────────────────────────────────────────────────────┐
   │  Claude session ──► MCP "northstar-jobs" (stdio → HTTP)   │
   │  React web UI  ──► FastAPI /api/*                         │
   │  Scheduled sweep ─► same service layer, no session        │
   └───────────────────────────┬──────────────────────────────┘
                               ▼
                  Service layer  (already exists)
      DiscoverRolesService · task registry · declarative pipelines
                               │
   Universe plane              │              Judgment plane
   ┌───────────┬───────────┬───┴───────┬────────────┐
   ▼           ▼           ▼           ▼            ▼
 Tier A      Tier B      Tier C      Tier D     Fit / Tailor
 ATS         job-API      web        signals     pipelines
 catalog     MCPs       research    (H1B, news,  (existing,
 (304 co.)  (Indeed,   (search +    funding,      untouched)
            Dice)       fetch)      evidence)
   └───────────┴───────────┴───────────┘
                     ▼
              Normalizer  →  posting store + role_sightings
                     ▼
      Funnel: regex gates → cheap signals → model triage → deep research
                     ▼
              Per-user inbox (discovered_roles, existing)
```

The MCP server stays a **projection** of the service layer, exactly as
`mcp_discovery.py` already is. Every new capability lands in the service and is
exposed on all three faces at once.

---

## 4. Universe plane — federated sources, tiered by cost

### Tier A — owned ATS catalog (keep, but promote out of YAML)

Deterministic, free, no rate limits, best precision in the system. The 304-row
YAML becomes a `companies` table plus a `company_evidence` table; the YAML stays
as seed/export format so the repo still has a reviewable diff.

Reason to move: the catalog must become **agent-writable**. Today growing it is a
human editing 2,500 lines of YAML. That is the bottleneck on recall.

### Tier B — first-party job APIs over MCP (new, free recall)

Two are already connected to this workstation:

- **Indeed MCP** — `search_jobs(search, location, country_code, job_type)`.
- **Dice MCP** — `search_jobs(keyword, location, radius, workplace_types,
  posted_date ONE|THREE|SEVEN, employment_types, **willing_to_sponsor**, facets,
  sort=datePosted)`. Tech-only corpus, sponsorship filter, and `facets` returns
  aggregate counts without paging — cheap reconnaissance before a deep sweep.

These are first-party, licensed, and rate-limit-sane. They are the answer to
long-tail recall without touching a scraper. Consume them as *sources*, normalize
into the same posting shape, and let the same gates run.

### Tier C — open web research (the missing capability)

Two distinct jobs, do not conflate them:

1. **Posting discovery** — find postings on boards nobody indexed.
2. **Catalog growth** — find *companies* worth tracking, resolve the company to
   its ATS board, and write it into Tier A permanently.

And two distinct *executors*, which matters more than it looks (see §6):

- **C1 — session-driven (default).** An MCP server cannot call the host's
  `WebSearch`. So the *session* searches, using the subscription the user already
  pays for, and hands the server URLs: `company_add(url)`, `posting_ingest(url)`,
  `evidence_record(company, question, url, quote)`. The server fetches, parses,
  normalizes, persists. No search key, no extra bill.
- **C2 — server-driven (opt-in).** A headless sweep with no session attached
  needs its own search key (Firecrawl, Brave, Serper). Only worth configuring
  once scheduled sweeps exist, and it is the one genuinely new line item in the
  whole design.

Job 2 is the compounding one. `scripts/resolve_company_boards.py` and
`scripts/harvest_ats_companies.py` already do the mechanics; they need to be
callable as tools rather than run by hand. Every good web search then makes the
free, deterministic tier permanently larger. That is the flywheel the current
design has no way to spin.

### Tier D — signal sources (why a role is *actually* a fit)

Not postings. Evidence about employers, cached per company with a source URL, a
capture timestamp, and a confidence:

- **Sponsorship** — `config/sponsors.json` (479KB of PERM data) already exists,
  plus cap-exempt classification and observed I-140-porting behavior.
- **Tooling culture** — engineering blog, careers-page language, public repos,
  explicit "AI assistants allowed in interviews" statements.
- **Interview format** — published loop descriptions, "how we hire" pages.
- **Backend-is-the-product** — architecture talks, conference decks, job-family
  distribution on their own board.
- **Volatility** — funding, layoffs, req churn.

This tier is what nothing on the market has, because it is expensive per company
and worthless unless you know exactly whose north star you are checking against.
It runs **only on shortlist candidates**, never on the sweep.

### Explicitly out of scope

No LinkedIn / Indeed / Glassdoor HTML scraping. JobSpy-class scrapers are a
maintenance treadmill on reverse-engineered endpoints and legally grey. Public
ATS APIs, first-party job APIs, and robots-respecting fetches only. Written down
so it does not get relitigated at 2am.

---

## 5. The North Star Brief — the executable spec

This is the product primitive, and the thing that generalizes beyond one user.

Today's criteria are a `DiscoverSearchCriteria` dataclass filled from a form. It
cannot represent "Staff or above, IC track, no management — a lateral Senior is a
step backward", let alone why.

Replace it with a **versioned, structured, human-editable brief** per user,
compiled into machine criteria on every run:

```yaml
# north_star_brief (v3, user 1)
level:
  floor: staff            # hard
  ladder: ic              # hard — reject people-management titles
  rationale: "Leaving over growth ceiling; lateral Senior wastes the move."
domain:
  core:  [event-driven, kafka, distributed-systems, java, aws]
  must_be_central: true   # 'Kafka' in the perks list does not count
product_context:
  shapes: [two-sided-marketplace, matching, dispatch, routing, entitlements]
  test: "backend is the product, not a cost center"
scope:
  signals: [rfc, cross-team architecture, mentoring without headcount]
tooling_culture:
  requires: [claude-code, cursor, ai-assisted-dev-normalized]
  evidence_required: true   # research, not keyword match
location:
  remote_first: hard
  onsite_ok: [ashburn-va, dc-metro]
  note: "local base is clearance-gated contractors"
immigration:
  h1b_transfer: required
  cap_exempt_ok: true
  i140_porting: strong_bonus     # 5+ yr EB-2 priority date
interview:
  want: [practical-repo-coding, ai-allowed-and-evaluated, architecture-deep-dive]
  avoid: [two-leetcode-mediums, take-home-over-4h, algorithm-recall]
constraints:
  named_tension: "candidate-friendly loops ⟂ settled sponsorship"
  intersection_watchlist: [netflix, stripe, datadog, shopify, gitlab]
```

Properties that matter:

- **Derived, not typed.** The agent compiles the brief into title guardrails,
  body excludes, source selection, scoring weights, and *research questions*. The
  user never picks `seniority: staff` from a dropdown again.
- **Versioned and diffable.** Dismiss feedback proposes a brief diff; the user
  accepts or rejects it. This preserves the existing rule in `discovery_feature.md`
  — no hidden personalization — while making learning real.
- **Auditable.** Every rejected role cites the brief clause that rejected it.
- **Portable.** Someone else's brief is a different YAML. Nothing in the engine
  is about Kafka.

The brief is also the honest place for the tension the user already named:
non-leetcode loops and settled sponsorship pull opposite. Model it as two hard
filters and render the **intersection explicitly** as a small watchlist, rather
than letting a scoring blend quietly hide that the set has five members.

---

## 6. Judgment plane — a funnel with a cost gradient

Each stage is 10–100× more expensive than the last and sees 10–100× fewer rows.

| Stage | Rows in | Runs where | Budget unit |
|---|---|---|---|
| 0. Structural gates | ~5,000 | server, deterministic | wall time |
| 1. Cheap signals | ~800 | server, deterministic | wall time |
| 2. Model triage | ~150 | **session model** | ~6k context tokens |
| 3. Deep role research | ~15 | session model + server fetches | context + fetch quota |
| 4. Tailor | ~3 | app pipeline | see §6.1 |

Stage 0 keeps the existing regex title/body guardrails verbatim. Stage 1 adds
age, repost count, comp band against the floor, level-ladder mapping, sponsorship
prior from PERM data, source reputation — all free, all deterministic.

Stage 2 is the one that does not exist today and is where "Kafka is the core of
the job" stops being a keyword match. One question, batched: *is the brief's core
domain the center of this job or a footnote?* Verdict plus the sentence it relied
on. Stage 3 only ever runs on roles a human pointed at.

A run reports `{postings_seen, gated, triaged, researched, fetches,
context_tokens}` and refuses to exceed the run budget silently.

### 6.1 Who runs the model — and what actually costs money

This is the part worth being precise about, because two very different cost
models were being conflated.

**In a live session, the model is already paid for.** The user's Claude
subscription covers it, they pick the model themselves with `/model`, and the
scarce resource is the **context window and usage limits**, not dollars. Every
judgment step above should therefore run *in the session*: the server returns
compact rows and the structured question, the session model answers. That is why
the funnel's budget column is in tokens.

**The server cannot borrow the session's model.** MCP sampling
(`sampling/createMessage`) was the mechanism for that — server asks the client to
run a completion, client picks the model, server never sees an API key. Claude
Code does not implement it (anthropics/claude-code#1785, still open, labelled
`area:cost`), and the 2026-07-28 spec revision deprecated sampling in favour of
Multi Round-Trip Requests, which Claude Code does not document either. So: **do
not design on sampling.** If the server calls a model, the server pays.

Which leaves three honest options for anything model-shaped:

| Executor | Cost | Use for |
|---|---|---|
| **Session model** (default) | subscription; context tokens | Planning, triage, comparison, synthesis, fit reasoning — everything interactive. |
| **Local model** (`OllamaProvider`, already in the codebase) | free, slow | Headless batch work when nobody is watching. |
| **API key** (`Groq` / `OpenAI` / `Anthropic` / `taut` providers, already in the codebase) | real money | Opt-in only, for scheduled sweeps with no session attached. |

**What this changes about the existing app.** `POST /api/discover/roles/{id}/evaluate-fit`
runs `LLMService` server-side today, so calling it from an MCP tool spends an API
key even though a perfectly good model is sitting in the session. Two ways out,
and they are not exclusive:

- `fit_prepare(role_id)` returns the resume excerpt, the posting, the brief
  clauses and the rubric — the session model evaluates and calls
  `fit_record(role_id, verdict, reasons, evidence)` to persist. Zero API cost;
  the web UI still shows the same `fit_score`.
- `fit_evaluate(role_id)` keeps the current server-side path for headless runs
  and for people who would rather burn a Groq key than context.

Same split applies to tailoring. The pipeline itself is unchanged either way —
only the executor moves.

**The one real new line item** is C2 server-driven web search, and only if
scheduled sweeps get built. Everything else is time, tokens, and a subscription
the user already has.

`elicit` and `elicit_url` *are* supported by Claude Code, and the installed
`mcp` 1.26.0 exposes both on `Context` — so plan-approval dialogs and any
credential-shaped flow work today. Design on those, not on sampling.

---

## 7. Freshness and ghost-job evidence

The schema already has `first_seen_at` / `last_seen_at` and nobody is using them
longitudinally. Add a `role_sightings` table — one row per (role, poll) with the
posting body hash — and derive for free:

- **Age since first sighting** (not the self-reported `posted_at`, which ATSes
  bump).
- **Repost detection** — same company + title reappearing under a new req id.
- **Churn** — how many near-identical open reqs that company is carrying.
- **Resurrection** — req vanished and returned.
- **Body drift** — hash changed without a date change, or the reverse.

Present this as *evidence*, never as a verdict: "open 94 days, reposted twice,
7 near-identical reqs on this board". Do not claim to detect fake postings.
Nobody can. Longitudinal sighting data is a real differentiator precisely because
every competitor queries once and throws the history away.

---

## 8. Agent surface — MCP tool design

Grow `resume_agent/agent/mcp_discovery.py` into the primary agent surface. Its
existing docstring already states the right law: the deterministic engine does
retrieval for zero tokens, the model does only the judgment that is left. Every
new tool obeys it — summaries cross the wire, full postings only on request.
Anthropic's own guidance is the same shape: paginate, filter and truncate
server-side, cap responses (~25k tokens), and let the agent write code against
the tools rather than piping corpora through context.

### Tool surface

**Profile / steering**
- `brief_get()` / `brief_propose_edit(diff, rationale)` / `brief_accept(version)`
- `resume_sync()` — pull the current resume from Google Docs (auth already wired)
- `plan_search(intent)` → returns a *plan* (sources, derived filters, budget,
  expected yield) for approval, does not execute

**Universe**
- `discover_search(plan_id | criteria, refresh)` — Tier A+B, existing path
- `discover_web_research(question, budget)` — Tier C, returns candidate companies
  and postings with citations
- `company_add(name | url)` — resolve to ATS board, write into Tier A
- `company_research(name, questions[])` — Tier D evidence with sources
- `sweep_status()` — coverage, last poll per source, budget remaining

**Inbox / judgment** (mostly exists)
- `discover_list`, `discover_role`, `discover_shortlist`, `discover_dismiss`
- `evaluate_fit(role_ids[])` — batch, in-session
- `compare_roles(role_ids[])` — one table against brief clauses

**Handoff**
- `open_in_app(role_id, view)` → deep link
- `tailor_start(role_id)` → `{run_id, url}`; `tailor_status(run_id)`
- `tailor_dry_run(role_id)` → proposed bullet diffs as text, writes nothing

### Deployment shape

Stdio + local SQLite is correct for one user and should not change yet. For
"others", the shape is a Streamable HTTP MCP server acting as an **OAuth 2.1
resource server** (PKCE, `aud` validated in the server itself, not only at a
gateway), per-user data isolation, Postgres instead of a 106MB SQLite file. Stage
it (§13, Phase 3). Do not pay for it now.

---

## 9. Where the human reviews roles — decision

Two mechanisms, and the answer is both, layered.

**MCP Apps (SEP-1865)** went Final on 2026-01-26 as the first official MCP
extension and is supported by Claude web + desktop, VS Code Insiders, Goose and
Postman. A tool registers a `ui://` HTML resource, references it via
`_meta.ui.resourceUri`, and the host renders it in a sandboxed iframe that talks
back over JSON-RPC — so a **Shortlist** button inside the card calls the MCP tool
directly.

**Deep link** into the existing React app reuses `RoleDetailModal.jsx` and
`TailorResume.jsx` at zero UI cost and works in every client, including ones with
no MCP Apps support.

Decision:

- **MCP App card = triage surface.** The inbox: ranked rows, brief-clause match
  badges, freshness evidence, shortlist / dismiss / evaluate inline. This is the
  thing worth having in the conversation.
- **Web app = workbench.** Full posting, fit report, tailoring, diffs, Google Docs
  publish. Reached by deep link.

Rationale: reimplementing 193KB of `TailorResume.jsx` inside an iframe is the
wrong trade, and MCP Apps support is not universal enough to be the only path.

**Caveat that decides the order of work:** `ui://` is supported by Claude web and
desktop, and is *not* documented as supported by Claude Code. If the primary
driving seat is the Claude Code terminal, the deep link is not the fallback — it
is the shipping path, and the `ui://` card is a Phase 2 nicety for whoever drives
this from the desktop app.

`elicitation` is supported by Claude Code today, including an `Elicitation` hook
for auto-responding. Use form mode for plan approval and **url mode for anything
credential-shaped — the spec forbids form mode there**.

---

## 10. Evaluate and Tailor — in-session or in-app?

The user asked for the debate, so here it is.

**Fit evaluation → run natively in the session.**
- Read-only. Nothing irreversible.
- Fast, and the value is comparative: "evaluate these five" and get one table is
  the entire reason to have an agentic surface.
- Endpoint already exists (`POST /api/discover/roles/{id}/evaluate-fit`), already
  writes `fit_score` / `fit_evaluation_json` back to the row, so the web UI shows
  the same verdict the session produced.
- But run it as `fit_prepare` + `fit_record` (§6.1), so the *session* model does
  the reasoning under the user's own subscription and chosen model, rather than
  the backend spending an API key on a model the user did not pick.
- Against: burns context in the session. Mitigated by returning the verdict plus
  three reasons, not the whole evaluation JSON — full report on request.

**Tailoring → start from the session, approve in the app.**
- It writes. Google Docs publish is outward-facing and hard to reverse.
- It is a multi-step approval pipeline with diffs (`pipelines/approval.py`), and a
  character-level diff review is a bad chat experience and a good UI one.
- SSE progress streaming already exists in the app; duplicating it in chat is
  work with no payoff.
- Against: breaks flow. Mitigated by `tailor_start` returning a run id and deep
  link, `tailor_status` for polling, and `tailor_dry_run` for the cheap "is this
  even tailorable?" question that never crosses the write boundary.

**The general law:** reads and judgment run wherever the user is standing; writes
and approvals happen in one place, with a diff, behind an explicit gate.

---

## 11. Data model changes

New:

- `north_star_briefs(user_id, version, yaml, derived_criteria_json, created_at, accepted_at)`
- `brief_edit_proposals(brief_id, diff, rationale, source_role_id, status)`
- `companies` — promoted from YAML; `+ ats_provider, api_url, tags,
  sponsorship_policy, cap_exempt, added_by, added_at, last_polled_at`
- `company_evidence(company_id, question, answer, source_url, captured_at, confidence)`
- `role_sightings(role_id, seen_at, source, body_hash, req_id)`
- `search_runs(user_id, plan_json, sources_json, counts_json, budget_json, cost)`
- `role_evidence(role_id, clause, verdict, quote, source_url)`

Changed:

- `discovered_roles` gains `freshness_json`, `brief_version`, `triage_verdict`,
  `triage_reason`.
- `DiscoverSearchCriteria` becomes the *compiled output* of a brief rather than a
  form payload. Keep the dataclass — everything downstream of it is fine.

Unchanged: the whole tailoring path, task registry, pipelines, approval, review
bundles, applications tracking.

---

## 12. Prior art — what exists and what to take

| Thing | Take | Leave |
|---|---|---|
| Indeed MCP, Dice MCP (first-party, live) | Use directly as Tier B. Dice's `willing_to_sponsor` and `facets` are genuinely useful. | Their ranking. |
| `aarangop/resume-mcp`, `rajg1011/Resume-MCP-Server`, JobGPT MCP | Confirms the tool shape (tailor / match / interview-prep tools) is conventional. | All of them are stateless wrappers around an LLM call — no inbox, no longitudinal data, no brief. |
| JobSync (self-hosted tracker + MCP, local model option) | Closest architectural relative: local-first, own your data, MCP as a face. | — |
| Fantastic.jobs (10M+ postings/mo, 200k+ sources) | A paid Tier B fallback if ATS + Indeed + Dice recall proves thin. | Paying before proving the gap. |
| Apify ATS aggregators (Greenhouse/Lever/Ashby/Workable) | Backup ingestion if maintaining feed adapters gets annoying. | Nothing here you do not already have. |
| JobSpy (10k★) | Nothing. Reverse-engineered endpoints, breaks per board redesign, legally grey. | All of it. |
| Simplify / Teal / Huntr / Careerflow | Confirms the market gap: they optimize *volume of applications*, not *quality of match*, and they are opaque about why a role surfaced. | Their whole thesis. |
| Deep-research agent literature (plan → retrieve → assess sufficiency → re-retrieve → synthesize) | The loop shape for §6 and `discover_web_research`. Explicit query planning + progress monitoring + targeted extraction beats one-shot retrieval. | Multi-agent orchestration complexity at this scale. |
| Anthropic "code execution with MCP" | Server-side filtering, progressive disclosure, agents writing code against tools. Up to ~98.7% token reduction on data-heavy tool use. | — |

The differentiators nobody in that table has, together: an **auditable editable
brief**, **longitudinal sighting data**, **cited evidence for criteria that never
appear in a JD**, and a **tailoring pipeline that already validates against
rules**.

---

## 13. Build order

**Phase 0 — break the closed universe (days).** Answers ~80% of the complaint.
1. `WebSearchProvider` behind the existing `SearchProvider` seam, with a budget.
2. `company_add` / `company_research` tools wrapping the existing harvest and
   resolve scripts; catalog writes go through the service.
3. Expose `evaluate_fit`, `open_in_app` (deep link) and `tailor_start` on the MCP.
4. Wire Indeed + Dice MCP as Tier B sources behind the same normalizer.

**Phase 1 — brief and planner (weeks).**
5. `north_star_briefs` + compiler to `DiscoverSearchCriteria`.
6. `plan_search` → approve → execute loop.
7. Companies and evidence into SQLite; `role_sightings` + freshness scoring.
8. Stage-2 model triage.

**Phase 2 — surfaces and autonomy.**
9. MCP App (`ui://`) triage card.
10. Company-research deep dives on shortlist only.
11. Scheduled sweeps with a digest, and brief-diff proposals from dismissals.

**Phase 3 — platform for other people.**
12. Streamable HTTP MCP + OAuth 2.1 resource server, per-user isolation, Postgres.
13. Per-user budgets and rate limits; catalog becomes shared infrastructure while
    briefs and inboxes stay private.
14. Cost stays on the user's side by construction: every user brings their own
    session and their own model. The host pays for feed polling and storage, not
    inference — which is only true because §6.1 keeps judgment in the session.

Phase 0 is worth doing even if Phases 1–3 never happen.

---

## 14. Risks

- **Unbounded research.** The budget is context tokens and fetches, not dollars
  (§6.1). Every Tier C run carries both; the agent surfaces what it spent rather
  than absorbing it. Silent context exhaustion mid-sweep is the actual failure
  mode to design against.
- **Evidence rot.** Company evidence is timestamped and expires. A 2024 claim
  about an interview loop is not a fact about 2026.
- **Over-trusting triage.** Stage 2 must quote the sentence it relied on, so a
  wrong verdict is visible rather than merely confident.
- **Hidden personalization creep.** The existing rule stands: learning proposes
  brief diffs, it never silently reweights ranking.
- **Legality.** Public ATS APIs, first-party job APIs, robots-respecting fetch.
  No credentialed scraping, no CAPTCHA work, no auto-apply.
- **Scope.** The tailoring pipeline was just rebuilt on a task registry. Do not
  touch it. This proposal is upstream of it.

---

## 15. Open questions

1. Is the brief authored as YAML in the repo, a Google Doc (auth already exists),
   or a form in the app that renders to YAML?
2. Does Phase 0 web research write into the catalog automatically, or propose
   companies for approval like brief diffs do?
3. Ghost-job evidence: surface on every row, or only when it is bad enough to
   matter?
4. Sweep cadence — on demand only (current rule), or a nightly poll of Tier A now
   that sightings make history valuable?
5. For other users: shared company catalog (better for everyone, leaks nothing
   personal) or per-user catalogs (isolated, and everybody re-pays for discovery)?
6. Do the existing API-key providers stay wired at all, or does the whole thing
   go session-only plus Ollama, and the Groq/OpenAI keys become dead config?
