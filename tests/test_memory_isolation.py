"""The machine-wide memory.json must never reach a tailoring prompt or count as verified.

Only the run's own user's confirmed records may. Driven through the real tailor pipeline.
"""

from __future__ import annotations

import json

import pytest

from resume_agent.llm.tasks import get_task
from resume_agent.pipelines import FitRequest, ResumeOrchestrator, TailorRequest
from resume_agent.storage import memory, user_store
from resume_agent.storage.cache_store import get_cache_store
from resume_agent.validation import rules
from tests.tailor_samples import JD_TEXT, RESUME_TEXT, text_for

JUNK = "ZQJUNK-claims ten years leading a team of 87 engineers"


@pytest.fixture(autouse=True)
def _setup():
    get_cache_store().clear_all()
    with open(memory.MEMORY_FILE, "w") as f:  # conftest's temp file, not the real one
        json.dump({"python_experience": JUNK, "metrics_details": "Cut costs by 87%", "user_answers": {"a": "Saved 9999 hours"}}, f)


def _user(sub):
    return user_store.upsert_google_user(google_sub=sub, email=f"{sub}@example.com", name=sub, picture_url=None)["id"]


def _metric(user_id, raw, normalized, line):
    user_store.replace_user_metric_records(
        user_id, [{"raw": raw, "normalized": normalized, "line": line, "category": "count"}], state="confirmed"
    )


class _RecordingLLM:
    """Renders each task's real prompt, keeps it, and gives a canned answer."""

    def __init__(self):
        self.prompts, self.task_ids = [], []

    def run_task(self, task_id, **variables):
        task = get_task(task_id)
        self.prompts.append("\n".join(str(m.content) for m in task.render(**variables)))
        self.task_ids.append(task_id)
        answer = text_for(task_id)
        return json.loads(answer) if task.expects_json else answer


def _all_prompts(user_id) -> str:
    llm = _RecordingLLM()
    common = dict(
        jd_text=JD_TEXT,
        company="Acme Corp",
        job_title="Staff Backend Engineer",
        resume_text=RESUME_TEXT,
        local_user_id=user_id,
    )
    orchestrator = ResumeOrchestrator(llm_service=llm)
    fit = orchestrator.evaluate_fit(FitRequest(**common))
    orchestrator.tailor(TailorRequest(**common), prior=fit)
    assert any(t.startswith("tailor.") for t in llm.task_ids), llm.task_ids  # the tailoring prompt really was rendered
    return "\n".join(llm.prompts)


def test_memory_file_strings_never_appear_in_a_tailor_prompt():
    prompts = _all_prompts(_user("iso-a"))
    for needle in ("ZQJUNK", "python experience", "87%", "9999 hours"):
        assert needle not in prompts, needle


def test_memory_file_numbers_are_flagged_as_unverified():
    tailored = "# Jane\n- Cut costs by 87% and saved 9999 hours"
    for records in (None, []):  # no user bound / a user with nothing confirmed
        _issues, provenance = rules.check_metric_provenance(RESUME_TEXT, tailored, verified_metric_records=records)
        assert "87%" in provenance["flagged"], records


def test_a_users_own_confirmed_metrics_reach_their_prompt_and_nobody_elses_do():
    other = _user("iso-other")
    _metric(other, "61", "count:61", "Reduced p99 latency for 61 services (OTHERPERSONFACT)")
    mine = _user("iso-mine")
    _metric(mine, "4321", "count:4321", "Handled 4321 requests per second (MYFACT)")
    prompts = _all_prompts(mine)
    assert "MYFACT" in prompts
    assert "OTHERPERSONFACT" not in prompts and "61 services" not in prompts
