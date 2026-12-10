# Architecture

How the system works. This is the only design document — everything else that
described earlier versions has been removed rather than left to rot.

Setup and commands live in [`../README.md`](../README.md).

---

## What it does

Find jobs worth applying to, judge each against what you actually want, tailor
your resume for the ones you pick, and never put a claim in front of an employer
that your resume does not support.

## Two surfaces, one engine

| surface | how you reach it | what it is for |
|---|---|---|
| **Web app** | `make ui`, FastAPI + React | reviewing drafts, approving, Drive save |
| **`northstar-jobs` MCP server** | stdio, from a Claude Code session | discovery and tailoring run under your own subscription, no hosted API key |

Both call the same pipelines and the same prompt library. The MCP server exists
because judgement is the expensive part: running it in your session means the
model you already pay for does the thinking.

---

## The brief is the only place criteria live

You write what you want in prose. That text is compiled once into structured
criteria (`brief.compile`) and stored on the accepted brief version, so every
sweep can enforce it without paying to recompile.

- `brief_service.py` compiles, versions and proposes edits to the brief
- `evaluate_hard_filters` turns its clauses into deterministic accept/reject
- every rejection cites the clause that caused it

There is no search form. Changing what you look for means editing a sentence.

## Discovery tiers

| tier | source | cost |
|---|---|---|
| **A** | ~300 tracked companies' public ATS feeds | free, swept in bulk |
| **B** | Indeed and Dice ingest | free |
| **C** | URLs your session found with its own tools, handed to `ingest_posting` | your search |

The funnel is deliberate: thousands of postings are cut by free deterministic
rules, a few hundred survive to a cheap one-line triage (`discover.triage`), and
per-company research (`company.evidence`) runs **only on roles you point at**.

---

## Prompts and model tiers

Every LLM call is one Markdown file in `resume_agent/prompts/library/`, whose
frontmatter declares its model tier, cache policy and output format. 26 tasks:

| tier | what runs there |
|---|---|
| `simple` | mechanical extraction — `resume.parse`, `jd.analyze`, `jd.extract`, `discover.triage`, `ats.score` |
| `standard` | structured judgement — `brief.compile`, `company.evidence`, `resume.review`, `search.plan` |
| `complex` | anything that writes or judges — `tailor.*`, `fit.evaluate`, `resume.humanize`, `quality.improve` |

The tier is declared, never inferred. The routing provider used to classify by
prompt length, and its length factor saturated at exactly the "simple"
threshold, so whole-resume rewrites landed on the cheap tier while shorter
extraction calls did not. `tests/test_task_registry.py` asserts the policy over
the whole library, so a new prompt is covered the moment it is added.

Adding a task means adding a file. There is no manifest.

## Pipelines

```
evaluate_fit    load_profile → load_resume → understand_inputs → evaluate_fit

tailor_resume   … → evaluate_fit → build_strategy → tailor_resume → humanize
                → score_ats → validate → enforce_grounding → build_review

publish_resume  save_to_google → generate_diff → track_application
```

A step declares what it needs and what it produces, and the engine refuses to
run one whose inputs are absent. That guarantee is why no step re-derives its
own inputs defensively, which is where duplicate LLM calls used to come from.

Cost is attributed per step, so `usage` on a result says which stage spent what.

**`build_strategy` is opt-in** (`TailorRequest.include_strategy_brief`). It
measured at 45% of a tailoring run, and on the streaming path nobody reads the
brief it produces. The job-strategy endpoints, where it *is* reviewed, build it
explicitly.

**Resumable runs.** `resumable.py` and `llm/session_executor.py` let a pipeline
suspend on a prepared prompt and resume when the session hands back a
completion — this is what lets the MCP server run work on your model.

---

## Grounding: the part that must not fail

A tailored resume may contain nothing the source resume and your confirmed facts
do not support. This is enforced deterministically, for free, on every run —
not by asking a model to check another model.

`resume_agent/validation/rules.py`:

| check | catches |
|---|---|
| `check_metric_provenance` | a number not in your resume or confirmed metrics |
| `check_scale_claims` | the same fabrication without digits — "millions of orders" |
| `check_skill_authenticity` | a technology you never claimed (capability phrases are skipped) |
| `check_experience_years` | an inflated year count |
| `check_voice_drift` | first person where your source has none; bullets that grew to explain themselves |
| `check_structure`, `check_jd_leakage` | shape, and job-description text pasted in |

Detection alone is not enough: `enforce_grounding` feeds what the rules flagged
into a targeted removal pass, so a fabricated figure is taken out rather than
reported. It costs nothing when the draft is clean.

Mode is `TAILORING_VALIDATION_MODE` — `rules` (default, no LLM), `full` (adds one
review call), `off`.

**No prompt may show a worked example containing an invented figure.** A prompt
demonstrating "Improved response time by 40%" teaches the model to invent one,
whatever prohibition follows. `test_task_registry.py` fails the build on the
known templates.

---

## Google sign-in: two independent logins

The web app keeps its credentials in the browser session and nowhere else, so a
stdio MCP server cannot see them. The server holds its own
(`agent/google_login.py`): read-only Drive/Docs, saved owner-only to a
git-ignored file, refreshed automatically.

They share one OAuth client, and Google grants per client cumulatively — so the
token response carries the web app's broader scopes. oauthlib treats that as an
error, which is why the exchange relaxes the scope check and reload honours the
scopes in the file rather than the ones requested.

They contend exactly once, over the callback port during the MCP's first
sign-in. It fails before opening a browser and names both ways out: stop the web
app for a few seconds, or set `NORTHSTAR_GOOGLE_REDIRECT_URI` to a second
registered URI.

## Storage

SQLite (`applications.db`), user-scoped throughout: brief versions and their
compiled criteria, discovered roles, sightings and freshness evidence, companies,
strategy briefs, applications, and a cache store with TTLs.

Caching is what makes a sweep affordable — a resume parse is keyed on the
document's version, so it is paid once and reused for every role in the sweep.

---

## Known limitations

What is deliberately not done, and what exists but is not wired. Where a test
pins the entry, it is named, so the entry cannot quietly become false.

- **`prepare_role_fit` cannot run without an API key.** It must run
  `resume.parse` and `jd.analyze` itself before it can render `fit.evaluate`.
  The keyless route is `resumable.start_fit`, which suspends on all three; the
  MCP tools use it. `test_northstar_e2e.py::test_prepare_role_fit_cannot_complete_keyless`.
- **Indeed results are all refused.** Indeed returns markdown with no job body,
  and a bodyless stub passes the exclusion filters vacuously — no text looks
  the same as no blockers. `ingest_jobs` refuses it and points at `company_add`.
  `test_ingest_jobs_refuses_a_bodyless_indeed_result_for_the_no_body_reason`.
- **Dice guardrails read about 500 characters.** Its `summary` is a preview cut
  mid-word, so a clearance requirement stated below the cut is invisible.
  Hydrating through `ingest_posting(detailsPageUrl)` would close it and is not
  enforced. `test_dice_truncated_summary_is_measured_against_the_real_threshold`.
- **Tier C `req_id` depends on the board.** It is read from schema.org JSON-LD
  `identifier`: present on Ashby (checked against one live board), absent on
  Lever, unavailable on Greenhouse and SmartRecruiters, which render
  client-side. Those last two are covered by the Tier A feed, which carries its
  own id. It is never derived from the URL — that would invent a repost the
  moment the URL changed. `test_posting_extractor.py::test_extract_posting_from_html_has_no_identifier_when_json_ld_omits_it`.
- **Freshness gives evidence, never a ghost-job verdict.** Sighting metadata
  cannot tell a slow-to-fill req from evergreen pipeline theatre, and once a
  boolean exists callers treat it as ground truth and stop reading the evidence.
  `test_freshness.py::test_no_function_returns_a_verdict_shaped_key` and
  `test_module_source_has_no_verdict_field_names` enforce it.
- **Scheduled sweeps are not built.** No scheduler, no digest. Gated on the
  discovery tiers being in real use first; that gate is not met.
- **The browser deep links were never run through a real Google sign-in.**
  `/discover/role/{id}` and `/tailor/run/{run_id}` were exercised by hand with a
  locally minted session. No browser test covers either route (the Playwright
  suites cover the Tailor form).
- **`companies.last_polled_at` is never written.** `set_company_polled` exists
  and is called only by a test, so nothing can tell when a feed was last swept.

---

## Tests

585 passing. The ones that encode a decision rather than a behaviour:

- `test_task_registry.py` — tier policy and the no-invented-metrics rule, over every task
- `test_validation.py` — each grounding rule, including the ones added after a live run shipped a fabrication
- `test_pipelines.py` — ordering, no duplicate derivation, per-step cost, and that every deferred import in `steps.py` resolves
- `test_brief_service.py` — that a brief clause actually removes roles from a sweep
- `test_google_login.py` — that the token exchange survives the shared client's broader grant
