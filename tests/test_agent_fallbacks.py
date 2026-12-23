"""An agent that only polishes a draft keeps the draft when the provider fails."""

from __future__ import annotations

from resume_agent.agents.ats_scorer_agent import ATSScorerAgent
from resume_agent.agents.resume_humanizer_agent import ResumeHumanizerAgent
from resume_agent.agents.resume_tailor_agent import ResumeTailorAgent
from resume_agent.models.agent_models import AnalyzedJD
from tests.tailor_samples import JD_TEXT, RESUME_TEXT, TAILORED_RESUME_TEXT


class _UnreachableLLM:
    def run_task(self, _task_id, **_variables):
        raise RuntimeError("provider unreachable")


def test_ats_scorer_uses_a_neutral_score():
    analyzed_jd = AnalyzedJD(job_title="Senior Backend Engineer", raw_text=JD_TEXT)
    score = ATSScorerAgent(_UnreachableLLM())._calculate_detailed_score(RESUME_TEXT, analyzed_jd, {}, [])
    assert score == {"format_score": 75, "content_score": 75, "recommendations": []}


def test_humanizer_returns_the_draft_unchanged():
    assert ResumeHumanizerAgent(_UnreachableLLM()).humanize(RESUME_TEXT, TAILORED_RESUME_TEXT) == TAILORED_RESUME_TEXT


def test_metric_removal_reports_that_it_could_not_run():
    assert ResumeTailorAgent(_UnreachableLLM()).strip_unverified_metrics(TAILORED_RESUME_TEXT, ["99.9% uptime"]) is None
