"""Tests for the five North Star agentic discovery prompt task files.

These tasks were added for the North Star rearchitecture (see
`docs/northstar_implementation_plan.md`, "## Prompts"). They follow the same
task-registry convention as every other prompt in `resume_agent/prompts/library/`
-- see `tests/test_task_registry.py` for the library-wide assertions this file
complements rather than duplicates.
"""

from __future__ import annotations

import pytest

from resume_agent.llm.tasks import TIERS, TaskError, get_registry, get_task

# Each task id mapped to the exact variable set its human template (and system
# prompt, where applicable) requires.
TASK_VARIABLES = {
    "discover.triage": {
        "core_domain": "distributed event-driven systems",
        "centrality_test": "the responsibilities section describes building or operating event pipelines",
        "postings": "[{id: 1, text: ...}]",
    },
    "brief.compile": {
        "brief_yaml": "seniority: staff\ntitle: IC track",
        "role_families": "backend, platform, infra",
    },
    "brief.propose_diff": {
        "brief_yaml": "seniority: staff\ntitle: IC track",
        "dismissals": "- role: Foo Corp — Senior SWE\n  reason: fintech",
    },
    "company.evidence": {
        "company": "Acme Corp",
        "questions": "- Does Acme sponsor visas?",
        "pages": "[{url: https://acme.example/careers, text: ...}]",
    },
    "search.plan": {
        "brief_yaml": "seniority: staff\ntitle: IC track",
        "catalog_summary": "304 companies tracked",
        "last_sweep_summary": "last swept 2026-09-01, 12 new postings",
        "intent": "widen the search to include remote-first companies",
    },
}

# One placeholder per task that must survive rendering with a recognisable
# value, so a naming or interpolation mistake shows up as a failed spot-check
# rather than only as a passing-but-empty render.
SPOT_CHECK_PLACEHOLDER = {
    "discover.triage": "core_domain",
    "brief.compile": "brief_yaml",
    "brief.propose_diff": "dismissals",
    "company.evidence": "company",
    "search.plan": "intent",
}


@pytest.mark.parametrize("task_id", sorted(TASK_VARIABLES))
def test_task_loads_and_id_matches_filename(task_id):
    task = get_task(task_id)
    assert task.id == task_id


@pytest.mark.parametrize("task_id", sorted(TASK_VARIABLES))
def test_tier_is_known_and_output_is_json(task_id):
    task = get_task(task_id)
    assert task.tier in TIERS
    assert task.output == "json"


@pytest.mark.parametrize("task_id", sorted(TASK_VARIABLES))
def test_render_succeeds_and_escapes_literal_braces(task_id):
    """The doubled-brace regression test.

    Every JSON response shape in these prompts must have had its literal
    braces doubled (`{{` / `}}`) so `str.format` renders them as single braces
    instead of raising or emitting `{{`. If a brace was left single here, the
    render call itself would already raise `TaskError` (a bogus template
    variable name), so this also indirectly guards frontmatter/body integrity.
    """
    task = get_task(task_id)
    variables = TASK_VARIABLES[task_id]

    rendered = task.render(**variables)
    system_content = rendered[0].content

    assert "{" in system_content
    assert "{{" not in system_content
    assert "}}" not in system_content


@pytest.mark.parametrize("task_id", sorted(TASK_VARIABLES))
def test_missing_variable_raises_task_error_naming_it(task_id):
    task = get_task(task_id)
    variables = dict(TASK_VARIABLES[task_id])
    # Drop one variable and confirm the error names it.
    dropped_key = sorted(variables)[0]
    del variables[dropped_key]

    with pytest.raises(TaskError) as excinfo:
        task.render(**variables)

    assert dropped_key in str(excinfo.value)


@pytest.mark.parametrize("task_id", sorted(TASK_VARIABLES))
def test_spot_check_placeholder_value_appears_in_rendered_output(task_id):
    task = get_task(task_id)
    variables = dict(TASK_VARIABLES[task_id])
    placeholder = SPOT_CHECK_PLACEHOLDER[task_id]
    sentinel = f"__SENTINEL_{task_id.replace('.', '_').upper()}__"
    variables[placeholder] = sentinel

    rendered = task.render(**variables)
    full_text = "\n".join(str(m.content) for m in rendered)

    assert sentinel in full_text


def test_library_loads_with_no_duplicate_id_and_registry_grew_by_exactly_five():
    """24 = 21 tasks that existed before the North Star prompts, plus the 5
    added here (discover.triage, brief.compile, brief.propose_diff,
    company.evidence, search.plan), minus quality.content and quality.impact.

    Those two were deleted once their only callers were: `_analyze_content_llm`
    and `_analyze_impact` in `resume_quality_agent` were unreachable from every
    entry surface, and a prompt nothing renders is a prompt nobody maintains.
    Note `_analyze_content` (still live) is a different, deterministic method
    that renders no template.

    If this assertion starts failing because a task was legitimately added or
    removed, update the number here -- that is the point of hardcoding it: a
    silent change in library size fails loudly.
    """
    registry = get_registry()
    assert len(registry) == 24
    for task_id in TASK_VARIABLES:
        assert task_id in registry
