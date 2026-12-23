# Architecture

How the system works. This is the only design document — everything else that
described earlier versions has been removed rather than left to rot.

Setup and commands live in [`../README.md`](../README.md).

---

## What it does

Judge a job posting against your resume, tailor the resume for it, and never put a
claim in front of an employer that your resume does not support.

## The web app, and the plugin that left

This repo is the web app: `make ui`, FastAPI + React, for pasting a posting,
checking fit, reviewing and approving drafts, saving to Drive and tracking
applications. It does not search for jobs.

Job search lives in a separate Claude Code plugin,
[jk10790/job-search-mcp](https://github.com/jk10790/job-search-mcp), with its own
code, brief, resume and database (`~/.job-search`). The two share nothing at run
time. An `applications.db` from before the split keeps its old search tables
(`discovered_roles`, `north_star_briefs`, `companies` and others); nothing here
reads or writes them.

---

## Prompts and model tiers

Every LLM call is one Markdown file in `resume_agent/prompts/library/`, whose
frontmatter declares its model tier, cache policy and output format. One file per
task — count them with `ls resume_agent/prompts/library/*.md` rather than trusting
a number here, which has gone stale before:

| tier | what runs there |
|---|---|
| `simple` | mechanical extraction — `resume.parse`, `jd.analyze`, `jd.extract`, `ats.score` |
| `standard` | structured judgement — `resume.review` |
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

**Must-haves.** `jd.analyze` also returns `must_haves`, the things the posting
requires. Code (`validation/requirements.py`, no model calls) drops any entry whose
quote, terms or years are not in the posting and numbers the rest, and
`fit.evaluate` is asked to judge against that list. The score is the model's own.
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

The web app reads resumes from Google Docs and saves to Drive, through its own
Google sign-in: `storage/google_docs.py` and the Drive save in `api/`. A run can
also carry its resume as text (`FitRequest.resume_text`), and then the parse cache
keys on the text, there being no Drive version to key on.

## Storage

SQLite (`applications.db`), user-scoped throughout: confirmed skills and metrics,
strategy briefs, applications, and a cache store with TTLs. A resume parse is keyed
on the document's version, so it is paid once and reused for every role.
`python -m scripts.prune_cache --vacuum` drops expired entries and shrinks the file.

---

## Tests

Run `pytest tests/` for the current count; it is deliberately not recorded here. The tests that encode a decision rather than a behaviour:

- `test_task_registry.py` — tier policy and the no-invented-metrics rule, over every task
- `test_validation.py` — each grounding rule, including the ones added after a live run shipped a fabrication
- `test_pipelines.py` — ordering, no duplicate derivation, per-step cost, and that every deferred import in `steps.py` resolves
- `test_requirements.py` — must-haves not found in the posting are dropped before fit is judged
