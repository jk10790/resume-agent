"""Resolve company names to public ATS boards.

Job-aggregator connectors (Indeed, Dice) are poor sources of *postings* for this
tool: they return a title, a company and a tracking redirect, with no job body,
so the clearance, sponsorship and discipline filters cannot run on them, and
their pool skews heavily toward staffing agencies.

They are useful for a different job — telling you which *companies* are hiring
for your profile. This script takes those company names, finds the public ATS
board for each via `resume_agent.services.discovery.company_resolver.resolve_company`
(candidate-token probing across greenhouse / ashby / lever / smartrecruiters),
and writes a resolved company into the `companies` table (`added_by='script'`)
so it is picked up the next time the catalog is exported or a search runs.

    python scripts/resolve_company_boards.py --names "Alarm.com" "Squarespace" \
        --out config/resolved_companies.yml

    python scripts/resolve_company_boards.py --names-file names.txt --merge

The resolution logic itself (candidate tokens, provider probes, the
"a hit must actually have postings" rule) lives in `company_resolver.py`; this
script is only the CLI shell around it, plus the optional YAML review file
(`--out`) and catalog merge (`--merge`) that predate the `companies` table and
are kept for anyone still reviewing catalog growth as a file diff.
"""

from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml  # noqa: E402

from resume_agent.services.discovery.company_resolver import (  # noqa: E402
    ResolutionResult,
    resolve_company,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--names", nargs="*", default=[])
    parser.add_argument("--names-file", help="one company name per line")
    parser.add_argument("--catalog", default="config/discovery_sources.yml")
    parser.add_argument("--out", default="config/resolved_companies.yml")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--merge", action="store_true", help="also merge resolved companies into --catalog")
    args = parser.parse_args()

    names = list(args.names)
    if args.names_file:
        names.extend(
            line.strip() for line in Path(args.names_file).read_text().splitlines() if line.strip()
        )
    names = list(dict.fromkeys(names))
    if not names:
        parser.error("give --names or --names-file")

    resolved: list[ResolutionResult] = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(resolve_company, name, timeout=args.timeout, added_by="script"): name
            for name in names
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                print(f"  {'error':16}       | {name}: {exc}", file=sys.stderr)
                continue
            if result.resolved and result.company:
                provider = result.company.get("provider", "")
                print(f"  {provider:16}       | {name}", file=sys.stderr)
                resolved.append(result)
            else:
                tried = ", ".join(result.providers_tried) or "no candidate tokens"
                print(f"  {'no board found':16}       | {name} (tried: {tried})", file=sys.stderr)

    print(f"\nresolved {len(resolved)} of {len(names)} (written to the companies table, added_by='script')", file=sys.stderr)
    if not resolved:
        return 0

    entries = [
        {
            "name": result.company["name"],
            "enabled": True,
            "provider": result.company["provider"],
            "careers_url": result.company["careers_url"],
            "api_url": result.company["api_url"],
            "tags": list(result.company.get("tags") or ["resolved"]),
            "sponsorship_policy": result.company.get("sponsorship_policy") or "unknown",
        }
        for result in resolved
    ]
    Path(args.out).write_text(
        yaml.safe_dump({"version": 1, "tracked_companies": entries}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    print(f"wrote {args.out}", file=sys.stderr)

    if not args.merge:
        return 0

    catalog_path = Path(args.catalog)
    raw = yaml.safe_load(catalog_path.read_text())
    known = {company.get("api_url") for company in raw["tracked_companies"]}
    added = 0
    for entry in entries:
        if entry["api_url"] in known:
            continue
        raw["tracked_companies"].append(entry)
        added += 1
    catalog_path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, width=1000), encoding="utf-8"
    )
    print(f"merged {added} new companies into {catalog_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
