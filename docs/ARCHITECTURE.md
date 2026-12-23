# Architecture

How the web app works and why. Setup and commands are in the
[README](../README.md).

## Scope

You bring a job posting. The app judges it against your resume, tailors the
resume, and lets you review and approve the draft before it is saved to Drive.

Job search is a separate Claude Code plugin,
[job-search-mcp](https://github.com/jk10790/job-search-mcp), with its own code and
data. A database from before the split keeps its old search tables
(`discovered_roles`, `north_star_briefs`, `companies` and others). Nothing here
reads or writes them.

## Pipelines

```
evaluate_fit    load_profile → load_resume → understand_inputs → evaluate_fit

tailor_resume   … → evaluate_fit → build_strategy → tailor_resume → humanize
                → score_ats → validate → enforce_grounding → build_review

publish_resume  save_to_google → generate_diff → track_application
```

Defined in `pipelines/definitions.py`; the engine is `llm/pipeline.py`.

- **Steps declare what they need and produce.** The engine refuses to run a step
  whose inputs are missing, so no step re-derives them and pays for a second model call.
- **Cost is recorded per step.**
- **Publishing is separate** because it runs only after you approve, and calls no model.
- **`build_strategy` is optional** (`TailorRequest.include_strategy_brief`). It was
  45% of a measured run, so it runs only where the strategy is shown for review.

**Must-haves.** `jd.analyze` lists what the posting requires.
`validation/requirements.py` drops any entry whose quote, terms or years are not in
the posting. `fit.evaluate` then judges against that list. The score is the model's own.

**Failures.** A fit check that fails raises an error; it never returns a made-up
score. Steps that only polish a draft (humanize, ATS score) can fail without losing it.

## Prompts and model tiers

Each model task is one Markdown file in `resume_agent/prompts/library/`. Its
frontmatter sets the model tier, caching and output format. To add a task, add a file.

| Tier | Used for | Tasks |
|---|---|---|
| `simple` | extraction and small edits | `resume.parse`, `jd.*`, `ats.score`, `skills.*`, `quality.strip_metrics`, `quality.dequote` |
| `standard` | structured review | `resume.review` |
| `complex` | writing and judging | `fit.evaluate`, `strategy.*`, `tailor.*`, `resume.humanize`, `quality.improve` |

The tier is declared, not guessed. Guessing from prompt length once sent
whole-resume rewrites to the cheapest model. Tiers choose a model only with
`LLM_PROVIDER=taut`; other providers use one model for everything.

**No prompt may contain an example with an invented figure.** Showing "Improved
response time by 40%" teaches the model to invent one.

## Grounding

A tailored resume should claim nothing that your resume and confirmed facts do not
support. Rules in `validation/rules.py` check every draft without a model call:

| Check | Catches |
|---|---|
| `check_metric_provenance` | a number not in your resume or confirmed metrics |
| `check_scale_claims` | scale without digits, such as "millions of orders" |
| `check_skill_authenticity` | a technology you never claimed |
| `check_experience_years` | an inflated year count |
| `check_voice_drift` | first person your resume does not use; bloated bullets |
| `check_structure` | an empty draft, no clear header, or an odd length |
| `check_jd_leakage` | job-description text pasted in |

If a number is unsupported, `enforce_grounding` runs one targeted edit to remove it,
then checks again. Everything else is flagged for you to judge, so read the draft
before approving it.

`TAILORING_VALIDATION_MODE` is `rules` (default), `full` (adds one model review) or `off`.

## Storage

Resumes live in Google Drive, reached through the web app's own sign-in.

Everything else is in SQLite (`applications.db`): confirmed skills and metrics,
strategies, applications, and a cache with expiry times. Personal data is kept per
user. A parsed resume is cached against the document's version, so it is parsed
once until you edit it.

## Tests that guard decisions

- `test_task_registry.py`: tier policy and the no-invented-figures rule, for every prompt
- `test_validation.py`: each grounding rule
- `test_pipelines.py`: step order, no duplicate work, cost per step
- `test_requirements.py`: must-haves not in the posting are dropped
- `test_memory_isolation.py`: one user's facts never reach another user's prompt
- `test_fit_evaluation_failure.py`: a failed fit check never becomes a score
