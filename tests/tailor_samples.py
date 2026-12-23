"""A sample resume, posting and canned model answers, shared by pipeline tests."""

from __future__ import annotations

import json
from typing import Any, Dict

RESUME_TEXT = (
    "Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "Experience:\n"
    "- Staff Engineer, Example Corp (2019-2024): built event-driven services "
    "in Python on Kafka and AWS.\n\n"
    "Skills: Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
    "Education: BSc Computer Science, Example University (2015).\n"
)

# Long enough (>= discover_min_extracted_text_chars, 350) to satisfy the ATS
# stub's own-body fast path (`_structured_from_ats_stub`) without ever
# falling back to `_structured_from_hit`, which would fetch the URL over the
# (blocked) network.
JD_TEXT = (
    "We are hiring a Senior Backend Engineer to build distributed systems in "
    "Python. Required: Python, distributed systems, AWS. Preferred: Kafka, "
    "Kubernetes. Responsibilities describe building and operating "
    "event-driven pipelines end to end, owning the Kafka topics that carry "
    "order events between services, and being the person on call when a "
    "partition rebalances badly. This is the centre of the job, not a "
    "footnote in the tech-stack list. " * 2
)

RESUME_PARSE_JSON: Dict[str, Any] = {
    "skills": {
        "programming_languages": ["Python"],
        "frameworks": [],
        "tools": [],
        "databases": ["PostgreSQL"],
        "cloud_platforms": ["AWS"],
        "testing_tools": [],
        "other_technologies": ["Kafka", "Kubernetes"],
        "methodologies": [],
    },
    "experience": {
        "total_years": 5,
        "years_mentioned": ["2019-2024"],
        "job_titles": ["Staff Engineer"],
        "companies": ["Example Corp"],
        "summary": "Staff engineer building event-driven backend services.",
    },
    "education": [],
}

JD_ANALYZE_JSON: Dict[str, Any] = {
    "requirements": {
        "required_skills": ["Python", "distributed systems", "AWS"],
        "preferred_skills": ["Kafka", "Kubernetes"],
        "required_experience_years": 4,
        "required_education": [],
    },
    "responsibilities": ["Build distributed backend services"],
    "technologies": {"technologies": ["Python"], "tools": [], "frameworks": []},
    "role_info": {
        "job_title": "Senior Backend Engineer",
        "company": "Acme Corp",
        "role_type": "Full-time",
        "location": "Remote",
        "industry": "Software",
        "team_size": "8",
        "summary": "Own backend services end to end.",
    },
}

FIT_EVALUATE_JSON: Dict[str, Any] = {
    "fit_score": 8,
    "should_apply": True,
    "confidence": 0.85,
    "recommendations": ["Emphasise Kafka experience"],
    "matching_areas": ["Python: 5 years building backend services"],
    "missing_areas": ["No explicit distributed-systems keyword"],
}

JD_ANALYZE_JSON["must_haves"] = [
    {"quote": "Python", "terms": ["Python"], "years": None, "kind": "skill"},
    {"quote": "distributed systems", "terms": ["distributed systems"], "years": None, "kind": "skill"},
    {"quote": "AWS", "terms": ["AWS"], "years": None, "kind": "skill"},
]
FIT_EVALUATE_JSON["requirement_checks"] = [
    {"id": "M1", "status": "shown", "resume_quotes": ["built event-driven services in Python on Kafka and AWS"]},
    {"id": "M2", "status": "not_shown", "resume_quotes": []},
    {"id": "M3", "status": "shown", "resume_quotes": ["built event-driven services in Python on Kafka and AWS"]},
]

STRATEGY_BUILD_BRIEF_JSON: Dict[str, Any] = {
    "archetype": "software_engineering",
    "target_alignment": "primary",
    "role_summary": "Strong backend match; lead with Kafka and AWS experience.",
    "gating_decision": "proceed",
    "requirement_evidence": [
        {
            "requirement": "Python",
            "status": "matched",
            "evidence": "Staff Engineer role built services in Python for five years",
            "source_section": "experience",
        }
    ],
    "gap_assessments": [],
    "positioning_strategy": ["Lead with distributed systems ownership"],
    "tailoring_directives": [
        {
            "id": "dir_1",
            "section": "summary",
            "action": "Foreground Kafka and AWS experience",
            "rationale": "Matches the role's preferred skills",
            "enabled": True,
        }
    ],
    "interview_seeds": ["Describe the Kafka pipeline you built"],
    "risk_notes": [],
}

# Deliberately consistent with RESUME_TEXT (same employer, years, skills), so
# the rules-based validator finds no unsupported claim and `enforce_grounding`
# never has a reason to call a model of its own.
TAILORED_RESUME_TEXT = (
    "# Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "# Professional Experience\n"
    "**Staff Engineer**, Example Corp (2019-2024)\n"
    "- Built event-driven backend services in Python on Kafka and AWS.\n\n"
    "# Skills\n"
    "Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

HUMANIZED_RESUME_TEXT = (
    "# Jane Doe\n"
    "Senior Backend Engineer\n\n"
    "# Professional Experience\n"
    "**Staff Engineer**, Example Corp (2019-2024)\n"
    "- Built and operated event-driven backend services in Python, running on Kafka and AWS.\n\n"
    "# Skills\n"
    "Python, Kafka, AWS, Kubernetes, PostgreSQL\n"
)

ATS_SCORE_JSON: Dict[str, Any] = {
    "format_score": 88,
    "content_score": 82,
    "recommendations": ["Lead with the Kafka pipeline work"],
}

_JSON_TASK_IDS = {
    "resume.parse",
    "jd.analyze",
    "fit.evaluate",
    "strategy.build_brief",
    "ats.score",
}


def text_for(task_id: str) -> str:
    """The raw text a model would answer for `task_id`."""
    canned: Dict[str, Any] = {
        "resume.parse": RESUME_PARSE_JSON,
        "jd.analyze": JD_ANALYZE_JSON,
        "fit.evaluate": FIT_EVALUATE_JSON,
        "strategy.build_brief": STRATEGY_BUILD_BRIEF_JSON,
        "ats.score": ATS_SCORE_JSON,
    }
    if task_id in canned:
        return json.dumps(canned[task_id])
    if task_id == "resume.humanize":
        return HUMANIZED_RESUME_TEXT
    if task_id.startswith("tailor."):
        return TAILORED_RESUME_TEXT
    raise AssertionError(f"no canned answer for task_id {task_id!r}")
