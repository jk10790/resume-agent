from __future__ import annotations

import sys
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("openpyxl")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_sponsors  # noqa: E402


@pytest.mark.parametrize(
    "perm, lca, policy",
    [(2, 0, "yes"), (0, 3, "yes"), (0, 40, "yes"), (1, 2, "unknown"), (0, 0, "unknown")],
)
def test_classify_never_returns_no(perm, lca, policy):
    assert build_sponsors.classify(perm, lca)[0] == policy


def test_read_counts_keeps_only_certified_h1b(tmp_path):
    path = tmp_path / "lca.xlsx"
    pd.DataFrame(
        {
            "EMPLOYER_NAME": ["Acme"] * 4,
            "CASE_STATUS": ["Certified", "Certified", "Certified", "Denied"],
            "VISA_CLASS": ["H-1B", "E-3", "H-1B1 Singapore", "H-1B"],
        }
    ).to_excel(path, index=False)
    assert build_sponsors.read_counts([str(path)], "LCA")["acme"] == 1
