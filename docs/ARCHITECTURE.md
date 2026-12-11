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
| **`northstar-jobs` MCP server** | stdio, from a Claude Code session | discovery and tailoring run under your own subscription, no hosted API key, and no Google: `resume_save` keeps your resume locally, `tailor_start`/`tailor_record` build a draft, `tailor_draft` shows it in chat |

Both call the same pipelines and the same prompt library. The MCP server exists
because judgement is the expensive part: running it in your session means the
model you already pay for does the thinking.

---

## The brief is the only place criteria live

You write what you want in prose. That text is compiled into structured
criteria (`brief.compile`) and stored on the brief version, so every sweep can
enforce it without paying to recompile. Compiling is a required step, not an
afterthought: the lifecycle is `brief_author` (saves a draft) ->
`brief_compile_prepare` (renders the compile question for your session to
answer) -> `brief_compile_record` (validates and stores the answer on the draft,
and reads the compiled hard filters back) -> `brief_accept` (activates it).
`brief_accept` refuses a version with no compiled criteria, because an accepted
version is immutable and could never be compiled afterwards.

- `brief_service.py` compiles, versions and proposes edits to the brief
- `evaluate_hard_filters` turns its clauses into deterministic accept/reject
- every rejection cites the clause that caused it

There is no search form. Changing what you look for means editing a sentence.

## Discovery tiers

| tier | source | cost |
|---|---|---|
| **A** | ~300 curated companies' public ATS feeds, plus any added with `company_add` (merged in from the `companies` table at search time) | free, swept in bulk |
| **B** | Indeed and Dice ingest | free |
| **C** | URLs your session found with its own tools, handed to `ingest_posting` | your search |

The funnel is deliberate: thousands of postings are cut by free deterministic
rules, a few hundred survive to a cheap one-line triage (`discover.triage`), and
per-company research (`company.evidence`) runs **only on roles you point at**.

---

## Prompts and model tiers

Every LLM call is one Markdown file in `resume_agent/prompts/library/`, whose
frontmatter declares its model tier, cache policy and output format. One file per
task — count them with `ls resume_agent/prompts/library/*.md` rather than trusting
a number here, which has gone stale before:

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

**Must-haves (MCP/session path only).** Code instructs, verifies, rejects and
reports; the model only reads and judges (`validation/requirements.py`, no model
calls). `jd.analyze` also returns `must_haves`; code checks every quote and term
is in the posting, then finds the posting's required section by heading and
rejects a list that leaves required text uncovered (after two such rejections it
is accepted and the leftover shows as "NOT CHECKED"). `fit.evaluate` must answer
every `M<n>` with quotes copied from the resume; code counts years from the
resume's dated jobs, downgrades a short `shown` to `partial`, and caps the score
at 4 (`should_apply=false`) when a years/education/certification must-have is not
shown. The report is stored in the evaluation (`requirement_report`, existing JSON
column). `fit_record` and `tailor_draft` print one code-written block: the
requirement check, a recruiter-search check of the draft (each must-have term
word for word: job title / Skills / elsewhere / nowhere; no score), and what the
draft adds that the original resume lacks. A session tailor run has no
`score_ats`; the web pipeline keeps it and keeps its hosted-model validation
lenient. A rejection leaves the run and token as they were, so the same token
answers the retry. Analyzed-JD cache keys are versioned and split by path.
Ways it can still be fooled: a quote that is real but irrelevant to the
must-have, a posting whose required section has no heading or an unusual one,
dates the parser cannot read ("years unknown" is shown, never guessed), years a
resume states without dating ("13 years stated, not dated"), and a must-have
the model splits or merges differently from the posting's own wording.
Pinned by `test_requirements.py`.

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

## Google and the resume

Google is for the web app only: its sign-in, `storage/google_docs.py` and the
Drive save live in `api/`. The MCP server needs no Google project, login or
OAuth. Its resume is one local text copy (`storage/resume_store.py`, in
`.northstar_resume/`, 0700/0600, git-ignored), saved with `resume_save` from a
file (.txt, .md, .pdf, .docx), pasted text, or text Claude read from a Google
Doc with its own Drive connector. Fit and tailor runs copy that text into the
run's request (`FitRequest.resume_text`), so a run keeps the text it started
with even if the saved resume changes, and the parse cache keys on the text
(there is no Drive version to key on). The MCP user is resolved without a
sign-in: `RESUME_AGENT_USER_EMAIL`, else the one Google user, else the only user
row, else a new local user. `tailor_export` writes an approved draft to local
.docx/.pdf (`storage/resume_export.py`); saving them to Drive is left to the
session's own Drive connector, offered and never automatic.

## Storage

SQLite (`applications.db`), user-scoped throughout: brief versions and their
compiled criteria, discovered roles, sightings and freshness evidence, companies,
strategy briefs, applications, and a cache store with TTLs.

Caching is what makes a sweep affordable — a resume parse is keyed on the
document's version, so it is paid once and reused for every role in the sweep.

---

## Known limitations

What is deliberately not done, and what exists but is not wired. Where a test
pins an entry, it is named, and the entry claims no more than that test checks.
Entries that name no test (scheduled sweeps, browser deep links) are unpinned.

- **Indeed results are all refused.** Indeed returns markdown with no job body,
  and a bodyless stub passes the exclusion filters vacuously — no text looks
  the same as no blockers. `ingest_jobs` refuses it and points at `company_add`.
  `test_ingest_jobs_refuses_a_bodyless_indeed_result_for_the_no_body_reason`.
- **Dice hydration is best-effort.** Dice's `summary` is a ~500-character
  preview cut mid-word. `ingest_jobs` calls `hydrate_stub_body` to fetch the
  real body, but when the fetch is refused, fails, is out of scope, or parses
  to no more than the preview, the preview stays and the guardrails filter only
  that, so a clearance requirement below the cut can still be missed. The
  reply says when this happened rather than hiding it.
  `test_job_api_provider.py::test_hydrate_stub_body_keeps_the_preview_and_says_why_when_the_fetch_fails`.
- **Tier C `req_id` depends on the board.** It is read from schema.org JSON-LD
  `identifier`: present on Ashby (checked by hand against one live board),
  absent on Lever, unavailable on Greenhouse and SmartRecruiters, which render
  client-side. Those last two are covered by the Tier A feed, which carries its
  own id. It is never derived from the URL — that would invent a repost the
  moment the URL changed. Only the "JSON-LD omits it, so the id is `None`" case
  is pinned, against two synthetic HTML fixtures:
  `test_posting_extractor.py::test_extract_posting_from_html_has_no_identifier_when_json_ld_omits_it`.
  The per-board claims above are not tested.
- **Freshness gives evidence, never a ghost-job verdict.** Sighting metadata
  cannot tell a slow-to-fill req from evergreen pipeline theatre, and once a
  boolean exists callers treat it as ground truth and stop reading the evidence.
  `test_freshness.py::test_no_function_returns_a_verdict_shaped_key` scans the
  keys of representative outputs; `test_module_source_has_no_verdict_field_names`
  only scans the module source for a few quoted literals (`"verdict"`,
  `"score"`, `"ghost"` and similar), so a differently named verdict field would
  pass it.
- **Scheduled sweeps are not built.** No scheduler, no digest. Gated on the
  discovery tiers being in real use first; that gate is not met.
- **The web page `/tailor/run/{run_id}` shows only the run's status.** It cannot
  show a draft, so the MCP workflow does not use it: review happens in chat
  (`tailor_draft`). `/discover/role/{id}`
  was exercised by hand with a locally minted session; no browser test covers
  either route.
- **Triage verdicts were missing from `discover_list` and `discover_search`
  output (fixed).** `DISCOVERED_ROLE_LIST_COLUMNS` omitted `triage_verdict` and
  `triage_reason` while `tool_rendering.role_line` reads them, so a triaged role
  listed with no verdict. Fixed in the follow-up to 69e2dac by adding both
  columns to the list SELECT.

---

## Tests

Run `pytest tests/` for the current count; it is deliberately not recorded here. The tests that encode a decision rather than a behaviour:

- `test_task_registry.py` — tier policy and the no-invented-metrics rule, over every task
- `test_validation.py` — each grounding rule, including the ones added after a live run shipped a fabrication
- `test_pipelines.py` — ordering, no duplicate derivation, per-step cost, and that every deferred import in `steps.py` resolves
- `test_brief_service.py` — that a brief clause actually removes roles from a sweep
- `test_resume_store.py`, `test_mcp_resume.py` — the local resume: file parsing and its limits, permissions, a run keeping its own text, fresh install, no Google modules imported
- `test_requirements.py` — must-haves rejected, answered, years counted and score capped by code; recruiter search; strictness only on the session path
- `test_tailor_draft.py` — the chat draft: shown in full, draft_id, and the applied-tracker helper
