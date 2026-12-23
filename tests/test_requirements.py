"""Must-haves checked against the posting by code (validation/requirements.py).

The posting is flattened to one line, like the one that motivated this.
"""

from __future__ import annotations

import copy

import pytest

from resume_agent.pipelines import FitRequest, ResumeOrchestrator
from resume_agent.storage.cache_store import get_cache_store
from resume_agent.validation import requirements as rq
from tests.tailor_samples import FIT_EVALUATE_JSON, JD_ANALYZE_JSON, RESUME_PARSE_JSON, RESUME_TEXT

POSTING = (
    "Principal Architect, Capital One. We build cloud-first banking products and need an architect who "
    "can guide several teams from idea to production, working closely with product and design partners "
    "across the business every single day. Basic Qualifications: Bachelor's Degree or higher in Computer "
    "Science or a related quantitative field (or equivalent practical experience) At least 7 years of "
    "experience in all of the following: Software engineering and solution architecture Enterprise "
    "architecture and design patterns Cloud computing (AWS, Microsoft Azure, Google Cloud) Data "
    "architecture Preferred Qualifications: Master's degree in Computer Science At least 3 years of "
    "experience in financial services Capital One is an equal opportunity employer."
)
Q_DEGREE = "Bachelor's Degree or higher in Computer Science or a related quantitative field (or equivalent practical experience)"
Q_SWE = "Software engineering and solution architecture"
Q_ENT = "Enterprise architecture and design patterns"
Q_CLOUD = "Cloud computing (AWS, Microsoft Azure, Google Cloud)"
Q_DATA = "Data architecture"


def _mh(quote, terms, years, kind):
    return {"quote": quote, "terms": terms, "years": years, "kind": kind}


GOOD_LIST = [
    _mh(Q_DEGREE, ["Computer Science"], None, "education"),
    _mh(Q_SWE, ["software engineering", "solution architecture"], 7, "experience"),
    _mh(Q_ENT, ["enterprise architecture", "design patterns"], 7, "experience"),
    _mh(Q_CLOUD, ["Cloud computing", "AWS"], 7, "experience"),
    _mh(Q_DATA, ["Data architecture"], 7, "experience"),
]


# ------------------------------------------------------------------ fixtures / drivers


@pytest.fixture(autouse=True)
def _fresh():
    get_cache_store().clear_all()
    yield


# ------------------------------------------------------------------ A: the list


def test_check_must_haves_validates_terms_years_and_kind():
    bad = [
        _mh(Q_DATA, ["Data architecture", "nonexistent thing"], 7, "experience"),
        _mh(Q_ENT, ["enterprise architecture"], 9, "experience"),
        _mh(Q_SWE, ["a b c d e"], None, "experience"),
        _mh(Q_CLOUD, ["AWS"], 7, "wizardry"),
    ]
    result = rq.check_must_haves(POSTING, bad)
    text = " | ".join(result.problems)
    assert "nonexistent thing" in text and "years 9" in text and "more than 4 words" in text and "kind" in text
    assert result.items == []


def test_numbers_and_whitespace_case_are_matched_loosely():
    flat = rq.check_must_haves(POSTING, [_mh(Q_DATA.upper().replace("DATA", "data  "), ["DATA ARCHITECTURE"], 7, "experience")])
    assert not flat.problems and flat.items[0]["id"] == "M1" and flat.items[0]["quote"] == "Data architecture"


def test_flattened_posting_coverage_names_what_is_left_out():
    result = rq.check_must_haves(POSTING, GOOD_LIST[:2])
    assert result.section_found
    joined = " ".join(result.uncovered)
    assert "Enterprise architecture" in joined
    assert "Master" not in joined and "equal opportunity" not in joined  # preferred / EEO are outside the section
    assert rq.check_must_haves(POSTING, GOOD_LIST).uncovered == []


MULTILINE = """Backend Engineer

About the role
We build things.

What you'll need:
- 5+ years of experience with Python
- Experience with PostgreSQL and Redis
- Bachelor's degree in Computer Science

Nice to have:
- Rust

Benefits
- Free lunch
"""


def test_multiline_bulleted_posting_coverage():
    items = [_mh("5+ years of experience with Python", ["Python"], 5, "experience"),
             _mh("Experience with PostgreSQL and Redis", ["PostgreSQL", "Redis"], None, "skill")]
    result = rq.check_must_haves(MULTILINE, items)
    assert result.section_found and len(result.uncovered) == 1 and "Bachelor" in result.uncovered[0]
    items.append(_mh("Bachelor's degree in Computer Science", ["Computer Science"], None, "education"))
    assert rq.check_must_haves(MULTILINE, items).uncovered == []


def test_posting_without_headings_is_not_rejected():
    text = "We need a Python engineer who knows Kafka. You will build pipelines all day long."
    result = rq.check_must_haves(text, [_mh("Python engineer who knows Kafka", ["Python", "Kafka"], None, "skill")])
    assert not result.problems and not result.section_found and result.uncovered == []


# ------------------------------------------------------------------ B: answering the list


# ------------------------------------------------------------------ C/D: tailor_draft block


# ------------------------------------------------------------------ C: recruiter search, pure


# ------------------------------------------------------------------ E: strictness only on the session path


# ------------------------------------------------------------------ review round: loopholes


def test_all_of_the_following_needs_the_years_on_every_item_after_it():
    partial = [dict(m) for m in GOOD_LIST]
    partial[4]["years"] = None
    partial[2]["years"] = None
    problems = rq.check_must_haves(POSTING, partial).problems
    assert len(problems) == 1 and "Data architecture" in problems[0] and "Enterprise architecture" in problems[0]
    assert "Bachelor" not in problems[0]  # before the lead-in: not governed by it
    assert rq.check_must_haves(POSTING, GOOD_LIST).problems == []


def test_optional_years_inside_the_section_do_not_trip_the_rule():
    text = "Requirements: Python engineer. 10+ years preferred. Knowledge of Kafka and Go."
    items = [_mh("Python engineer", ["Python"], None, "skill"), _mh("Knowledge of Kafka and Go", ["Kafka"], None, "skill")]
    assert rq.check_must_haves(text, items).problems == []


def test_a_lumped_quote_is_rejected():
    text = "Requirements: - Build services in Python. - Run Kafka clusters."
    one = _mh("Build services in Python. - Run Kafka clusters", ["Python"], None, "skill")
    assert any("lumps" in p for p in rq.check_must_haves(text, [one]).problems)
    sent = rq.check_must_haves("Requirements: Python skills. Strong Kafka knowledge.", [_mh("Python skills. Strong Kafka knowledge", ["Kafka"], None, "skill")])
    assert any("lumps" in p for p in sent.problems)
    each = rq.check_must_haves("Requirements: each of the following: Python Go", [_mh("each of the following: Python Go", ["Go"], None, "skill")])
    assert any("lumps" in p for p in each.problems)


# ------------------------------------------------------------------ guardrail hardening


def test_must_have_quotes_match_on_word_boundaries():
    check = rq.check_must_haves("Requirements: Experience with Pythonic code", [_mh("Python", ["Python"], None, "skill")])
    assert check.problems and not check.items


def test_empty_must_haves_are_flagged_only_when_the_posting_has_text():
    check = rq.check_must_haves("Requirements: Python and Go skills needed", [])
    assert check.empty and not check.problems
    assert rq.check_must_haves("", []).empty is False


def test_a_flat_posting_lists_each_uncovered_sentence_separately():
    posting = ("Requirements: " + " ".join(f"You will build system{i} with kafka{i} tooling." for i in range(6)))
    check = rq.check_must_haves(posting, [_mh("You will build system0 with kafka0 tooling.", ["kafka0"], None, "skill")])
    assert len(check.uncovered) == 5 and all(len(u) < 60 for u in check.uncovered)


def test_adversarial_inputs_do_not_crash_and_stay_fast():
    import time
    nasty = ["", None, "(", "[a-z]+*", "C++", "ü", "​", "((((", "\\"]
    for q in nasty:
        rq.check_must_haves("Requirements: Python (3.x) [a-z]+* C++ ü", [{"quote": q, "terms": [q], "years": None, "kind": "skill"}, None, 3, []])
    rq.check_must_haves(None, None)
    big = "Requirements: " + "Know Python well and ship code. " * 1600
    start = time.perf_counter()
    check = rq.check_must_haves(big, [_mh("Know Python well and ship code.", ["Python"], None, "skill")])
    assert time.perf_counter() - start < 1.0 and check.items


class _CannedLLM:
    def __init__(self, answers):
        self.answers, self.seen = answers, {}

    def run_task(self, task_id, **variables):
        self.seen[task_id] = variables
        return copy.deepcopy(self.answers[task_id])


def test_a_bad_must_have_is_dropped_and_good_ones_reach_the_fit_prompt():
    analysis = copy.deepcopy(JD_ANALYZE_JSON)
    analysis["must_haves"] = [GOOD_LIST[1], _mh("a quote that is nowhere in the posting", ["nope"], 99, "wizardry"), "garbage"]
    llm = _CannedLLM({"resume.parse": RESUME_PARSE_JSON, "jd.analyze": analysis, "fit.evaluate": FIT_EVALUATE_JSON})
    fit = ResumeOrchestrator(llm_service=llm).evaluate_fit(FitRequest(jd_text=POSTING, resume_text=RESUME_TEXT))
    assert llm.seen["fit.evaluate"]["must_haves_block"] == f'M1: "{Q_SWE}" [needs 7 years]'
    assert fit.evaluation.score == FIT_EVALUATE_JSON["fit_score"]  # the model's own verdict, untouched


def test_analyzed_jd_cache_is_versioned():
    from resume_agent.utils.agent_cache import get_agent_cache

    cache, store = get_agent_cache(), get_cache_store()
    store.put(cache.ANALYZED_JD_NAMESPACE, cache._hash_jd("some posting"), {"data": {"requirements": {}}})  # an old entry
    assert cache.get_analyzed_jd("some posting") is None
    cache.set_analyzed_jd("some posting", {"must_haves": []})
    assert cache.get_analyzed_jd("some posting") == {"must_haves": []}
