"""Per-company H-1B / PERM filing counts: loading, the summary line, and where it is shown."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from resume_agent.agent import mcp_discovery
from resume_agent.agent.tool_rendering import sponsorship_summary
from resume_agent.services.discovery.source_catalog import (
    SourceCatalogError,
    TrackedCompany,
    load_source_catalog,
)

PERIOD = "Oct 2025 - Sep 2026"


def _company(name="Acme", policy="yes", h1b=None, perm=None) -> TrackedCompany:
    return TrackedCompany(
        name=name, enabled=True, provider="greenhouse", careers_url="u", api_url="a", tags=[],
        sponsorship_policy=policy, h1b_filings=h1b, perm_filings=perm,
    )


# -- loading ----------------------------------------------------------------

def _write_catalog(tmp_path, **extra):
    company = {
        "name": "Acme", "provider": "greenhouse", "careers_url": "https://x/acme",
        "api_url": "https://x/api/acme", "sponsorship_policy": "yes", **extra.pop("company", {}),
    }
    payload = {
        "version": 1,
        "title_guardrails": {"positive": ["engineer"], "negative": [], "seniority_boost": []},
        "tracked_companies": [company],
        **extra,
    }
    path = tmp_path / "catalog.yml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return str(path)


def test_catalog_parses_counts_and_period(tmp_path):
    catalog = load_source_catalog(
        _write_catalog(tmp_path, sponsorship_period=PERIOD, company={"h1b_filings": 12, "perm_filings": 0})
    )
    assert catalog.sponsorship_period == PERIOD
    assert (catalog.tracked_companies[0].h1b_filings, catalog.tracked_companies[0].perm_filings) == (12, 0)


def test_catalog_counts_default_to_none(tmp_path):
    catalog = load_source_catalog(_write_catalog(tmp_path))
    assert catalog.sponsorship_period == ""
    assert catalog.tracked_companies[0].h1b_filings is None


@pytest.mark.parametrize("bad", [-1, "many", 2.5, True])
def test_catalog_rejects_invalid_counts(tmp_path, bad):
    with pytest.raises(SourceCatalogError):
        load_source_catalog(_write_catalog(tmp_path, company={"h1b_filings": bad}))


# -- summary ----------------------------------------------------------------

@pytest.mark.parametrize(
    "h1b, perm, tail",
    [
        (237, 0, "237 H-1B filings, 0 green card (PERM) certifications. Files H-1Bs, but few green cards."),
        (40, 1, "Files H-1Bs, but few green cards."),
        (40, 2, "Files green cards."),  # 2*20 is not < 40
        (10, 5, "Files green cards."),
        (1, 2, "Files green cards."),
        (2, 1, "Too few filings to judge."),
        (2, 0, "Too few filings to judge."),
    ],
)
def test_summary_closing_phrase(h1b, perm, tail):
    line = sponsorship_summary(_company(h1b=h1b, perm=perm), PERIOD)
    assert line.startswith(f"sponsorship (US Labor Dept, {PERIOD}): {h1b} H-1B filings, {perm} green card")
    assert line.endswith(tail)


def test_summary_without_counts():
    assert sponsorship_summary(_company(policy="unknown"), PERIOD) == (
        "sponsorship: no Labor Dept filings matched; ask the employer."
    )
    assert sponsorship_summary(_company(policy="yes"), PERIOD) == (
        "sponsorship: marked as a sponsor, but no recent Labor Dept filings matched; ask the employer."
    )


def test_summary_omitted_for_uncatalogued_company():
    assert sponsorship_summary(None, PERIOD) == ""


# -- wiring -----------------------------------------------------------------

def _provider(*companies):
    catalog = SimpleNamespace(tracked_companies=list(companies), sponsorship_period=PERIOD)
    return SimpleNamespace(catalog=catalog)


class _Service:
    def __init__(self, provider, company="Acme"):
        self.provider = provider
        self._company = company

    def get_role_detail(self, user_id, role_id):
        return {"id": role_id, "company": self._company, "job_title": "Engineer", "raw_text": "jd"}

    def continue_role_fit(self, *args, **kwargs):
        return {
            "role": {"id": 7, "company": self._company},
            "evaluation": {"score": 8, "should_apply": True, "matching_areas": [], "missing_areas": []},
        }


@pytest.fixture
def wired(monkeypatch):
    def _install(service):
        monkeypatch.setattr(mcp_discovery, "_service", lambda: service)
        monkeypatch.setattr(mcp_discovery, "resolve_user_id", lambda: 1)
        monkeypatch.setattr(mcp_discovery, "_saved_resume_text", lambda: "Jane Doe resume")
        monkeypatch.setattr(mcp_discovery, "compute_freshness_for_roles", lambda roles: {})

    return _install


EXPECTED = "sponsorship (US Labor Dept, Oct 2025 - Sep 2026): 237 H-1B filings, 0 green card"


def test_fit_record_shows_sponsorship_line(wired):
    wired(_Service(_provider(_company("acme", h1b=237, perm=0))))  # casefold match
    out = mcp_discovery.fit_record(7, "run", "tok", "{}")
    assert out.startswith("fit recorded for [7]: 8/10")
    assert EXPECTED in out


def test_discover_role_shows_sponsorship_line(wired):
    wired(_Service(_provider(_company("Acme", h1b=237, perm=0))))
    assert EXPECTED in mcp_discovery.discover_role(7)


def test_company_missing_from_catalog_is_omitted(wired):
    wired(_Service(_provider(_company("Other", h1b=5, perm=5))))
    assert "sponsorship" not in mcp_discovery.fit_record(7, "run", "tok", "{}")
    assert "sponsorship" not in mcp_discovery.discover_role(7)


def test_lookup_failure_never_fails_a_recorded_fit(wired):
    wired(_Service(SimpleNamespace()))  # provider without a catalog
    assert "fit recorded for [7]" in mcp_discovery.fit_record(7, "run", "tok", "{}")
    wired(_Service(SimpleNamespace(catalog=object())))  # catalog that blows up on lookup
    assert "fit recorded for [7]" in mcp_discovery.fit_record(7, "run", "tok", "{}")


# -- build_sponsors --apply -------------------------------------------------

def test_build_sponsors_apply_writes_counts(tmp_path, monkeypatch):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("openpyxl")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_sponsors

    perm, lca = tmp_path / "perm.xlsx", tmp_path / "lca.xlsx"
    pd.DataFrame({"EMPLOYER_NAME": ["Acme Inc"] * 2 + ["Held Inc"] * 2, "CASE_STATUS": ["Certified"] * 4}).to_excel(
        perm, index=False
    )
    pd.DataFrame(
        {
            "EMPLOYER_NAME": ["Acme Inc"] * 5 + ["Held Inc"] * 4,
            "CASE_STATUS": ["Certified"] * 9,
            "VISA_CLASS": ["H-1B"] * 9,
        }
    ).to_excel(lca, index=False)
    catalog = tmp_path / "catalog.yml"
    catalog.write_text(
        yaml.safe_dump(
            {
                "sponsorship_period": PERIOD,
                "tracked_companies": [
                    {"name": "Acme", "sponsorship_policy": "unknown"},
                    # policy already 'yes' (hand-set), counts differ: must still be written
                    {"name": "Held", "sponsorship_policy": "yes", "h1b_filings": 1, "perm_filings": 0},
                    # nothing matched: existing values stay
                    {"name": "Nobody", "sponsorship_policy": "unknown", "h1b_filings": 7, "perm_filings": 3},
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv",
        ["build_sponsors", "--perm", str(perm), "--lca", str(lca), "--catalog", str(catalog),
         "--sponsors-out", str(tmp_path / "sponsors.json"), "--apply"],
    )
    assert build_sponsors.main() == 0
    rows = {c["name"]: c for c in yaml.safe_load(catalog.read_text())["tracked_companies"]}
    assert (rows["Acme"]["h1b_filings"], rows["Acme"]["perm_filings"], rows["Acme"]["sponsorship_policy"]) == (5, 2, "yes")
    assert (rows["Held"]["h1b_filings"], rows["Held"]["perm_filings"]) == (4, 2)
    assert (rows["Nobody"]["h1b_filings"], rows["Nobody"]["perm_filings"]) == (7, 3)
