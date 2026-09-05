"""Stdio MCP server exposing role discovery to a Claude session -- `northstar-jobs`.

The split this exists to enforce: the deterministic engine does retrieval and
filtering -- fetching thousands of postings across the catalog, applying the
title, location and body guardrails, ranking -- for no tokens and no API
cost. The model does the judgement that is left over, on the handful of
roles that survive.

Reading a whole feed into a conversation would cost real money per run and
filter *worse* than a regex: "\\bITAR\\b" either matches or it does not. So
every tool here deliberately returns compact summaries rather than raw
postings, and the full job description only when asked for one specific
role (`discover_role`). Every response is soft-capped at roughly
`tool_rendering.TOKEN_CAP` tokens; where a result could plausibly exceed
that (a long role list, a big triage batch), it is paginated -- cut at a
clean boundary with an explicit "N more, call again with X" note -- never
truncated without saying so. See `tool_rendering.py` for the mechanism.

WHO CALLS A MODEL, AND WHERE
-----------------------------
This server never calls a model and never will (see
docs/northstar_agentic_discovery.md section 6.1: MCP sampling is not
implemented by Claude Code and the spec deprecated it). Every tool that
needs judgement instead follows the two-phase protocol WP1a ships
(`resume_agent/llm/session_executor.py`):

1. A `*_prepare` tool renders a registered prompt and returns it, unsent --
   `system`, `human`, and a signed `prepare_token` tying the two calls
   together. Nothing here touches a provider or the network.
2. The calling session reads that prompt and answers it itself, under the
   user's own subscription and chosen model.
3. A `*_record` tool validates that answer against the exact preparation it
   claims to complete and persists it through the identical code path the
   headless equivalent would have used.

`fit_prepare`/`fit_record` and `triage_prepare`/`triage_record` are this
shape. `plan_search` is a deliberate, documented exception -- see its own
docstring for why it has no `_record` counterpart.

Register it with:

    claude mcp add northstar-jobs -- /path/to/.venv/bin/python -m resume_agent.agent.mcp_discovery

The user is resolved from RESUME_AGENT_USER_EMAIL, or automatically when the
local database holds exactly one user.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict
from html import unescape
from typing import Optional
from urllib.parse import urlparse

import requests
from mcp import types
from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel

from ..config import settings
from ..llm.session_executor import CompletionInvalid, PreparedTask
from ..pipelines import resumable
from ..services.brief_service import BriefError, BriefService
from ..services.discover_roles_service import (
    DiscoverConfigError,
    DiscoverRolesService,
    DiscoverSearchCriteria,
)
from ..services.discovery.ats_provider import blocking_body_matches
from ..services.discovery.company_resolver import resolve_company
from ..services.discovery.freshness import compute_freshness_for_roles
from ..services.discovery.job_api_provider import PostingFetchBlocked, fetch_posting_html
from ..services.discovery.job_api_provider import ingest_posting as fetch_and_normalize_posting
from ..services.discovery.posting_extractor import normalize_url, relative_posted_label
from ..services.discovery.role_families import classify_archetype
from ..services.discovery.source_catalog import SourceCatalogError, load_source_catalog
from ..services.llm_service import get_llm_service
from ..services.resume_source import ResumeUnavailable
from ..storage.user_store import (
    create_brief_proposal,
    get_db_connection,
    list_companies,
    record_role_sighting,
    save_or_merge_discovered_role_for_user,
)
from .tool_rendering import (
    COMPARE_TABLE_HEADER,
    TOKEN_CAP,
    compare_row_block,
    estimate_tokens,
    paginate_text_blocks,
    render_resolution,
    render_role_detail,
    render_role_list,
    role_line,
)

mcp = FastMCP("northstar-jobs")

# Sanity ceiling on how many role_ids a single compare_roles/triage_prepare
# call will even attempt to look up, independent of the token cap below --
# this is about not hammering the database with a pathological request, not
# about the response size (which is enforced separately, and per-call, since
# it depends on how much text each role actually carries).
_MAX_ROLE_IDS_PER_CALL = 2000


class UserResolutionError(RuntimeError):
    pass


def resolve_user_id() -> int:
    """Find the local user these tools act for.

    The HTTP API reads this from a Google session, which a stdio MCP server has
    no access to, so it is resolved from the database instead.
    """
    email = os.environ.get("RESUME_AGENT_USER_EMAIL", "").strip()
    conn = get_db_connection()
    if email:
        row = conn.execute("SELECT id FROM users WHERE lower(email) = ?", (email.lower(),)).fetchone()
        if not row:
            raise UserResolutionError(f"No local user with email {email!r}.")
        return int(row["id"])

    rows = conn.execute("SELECT id, email FROM users WHERE google_sub IS NOT NULL").fetchall()
    if len(rows) == 1:
        return int(rows[0]["id"])
    if not rows:
        raise UserResolutionError("No signed-in local user. Sign in through the web UI once first.")
    addresses = ", ".join(str(row["email"]) for row in rows)
    raise UserResolutionError(f"Several local users ({addresses}). Set RESUME_AGENT_USER_EMAIL.")


def _service() -> DiscoverRolesService:
    # llm_service is wired in (not left None) so prepare_role_fit/prepare_triage
    # have something to call .prepare_task on -- prepare_task never touches the
    # network or a provider (see session_executor.py), so this costs nothing
    # even for tools that never end up calling it.
    return DiscoverRolesService(llm_service=get_llm_service())


def _brief_service() -> BriefService:
    return BriefService(get_llm_service())


# Kept for tests/test_mcp_discovery.py, which imports these two names directly.
# The actual renderers now live in tool_rendering.py (WP2); these are the same
# function objects, not reimplementations, so `mcp_discovery._render(...)` and
# `mcp_discovery._role_line(...)` behave exactly as they did before this file
# grew a second module.
_role_line = role_line
_render = render_role_list


def _render_prepared(prepared: PreparedTask) -> str:
    """A `PreparedTask` as text: what a `*_prepare` tool actually hands back.

    The session reads `system`/`human` as its own next input and answers them
    directly -- this is not a summary of the prompt, it IS the prompt, because
    anything less would make the session's answer non-reproducible against
    what `run_task` would have sent a provider (WP1a's own acceptance bar).
    """
    return (
        f"task: {prepared.task_id} (tier: {prepared.tier})\n"
        f"prepare_token: {prepared.prepare_token}\n\n"
        f"--- system ---\n{prepared.system}\n\n"
        f"--- human ---\n{prepared.human}"
    )


def _capped_prepared_response(prepared: PreparedTask, batch_size: int, retry_verb: str) -> str:
    """`_render_prepared`, refused instead of returned when it would blow the token cap.

    Exists because `discover.triage`'s per-posting text is not as compact as
    the plan's own design section estimates ("~40 tokens each") -- the actual
    `prepare_triage` implementation carries up to 2000 characters of raw
    posting text per role, ~500 tokens once JSON overhead is counted. A fixed
    batch-size constant chosen from the design doc's estimate would still
    blow the cap in practice, so this measures the real rendered size instead
    of assuming one, and tells the caller a batch size that would actually
    fit -- computed from what THIS batch measured, not guessed.
    """
    rendered = _render_prepared(prepared)
    tokens = estimate_tokens(rendered)
    if tokens <= TOKEN_CAP:
        return rendered
    suggested = max(1, int(batch_size * TOKEN_CAP / tokens * 0.9))
    return (
        f"Refusing to return this: {batch_size} role_ids rendered to ~{tokens} tokens, over the "
        f"~{TOKEN_CAP}-token cap. Returning it anyway would mean either truncating the prompt the "
        f"model is meant to answer (silently dropping roles from the end) or blowing the budget outright "
        f"-- neither is acceptable. {retry_verb} batches of about {suggested} role_ids instead."
    )


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def _last_sweep_at(user_id: int) -> Optional[str]:
    """Best-effort "when did this user's inbox last change" -- no dedicated table for it.

    `discovered_roles.last_seen_at` is bumped by every save_or_merge (a fresh
    ATS sweep, or a session `ingest_posting`), so its max across a user's rows
    is a reasonable stand-in for "last sweep" without adding a table WP2 does
    not own. Returns None on any failure (including "no roles yet") rather
    than raising -- `discover_status` must not break because this one extra
    line could not be computed.
    """
    try:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT MAX(last_seen_at) AS last_seen FROM discovered_roles WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return row["last_seen"] if row else None
        finally:
            conn.close()
    except Exception:
        return None


@mcp.tool()
def discover_status() -> str:
    """Check before a sweep: is discovery configured, how big is the catalog, is there a brief yet.

    Call this first in a new session, or whenever `discover_search` behaves
    unexpectedly (empty results, a `Discovery not available` error) -- it is
    the cheapest possible call (no search, no model, one small query) and
    tells you whether the problem is configuration rather than criteria.
    Also reports the active North Star Brief's version (see `brief_get`) and
    a best-effort "last sweep" time, so you know whether to expect a cold,
    slower run from `discover_search` or a cached one.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    service = _service()
    status = service.get_status()
    lines = [
        f"enabled: {status['enabled']}",
        f"provider: {status['provider']}",
        f"user_id: {user_id}",
    ]
    if status.get("reason"):
        lines.append(f"reason: {status['reason']}")

    provider = service.provider
    if provider is not None and getattr(provider, "catalog", None) is not None:
        catalog = provider.catalog
        companies = catalog.supported_companies()
        sponsors = sum(1 for company in catalog.tracked_companies if company.sponsorship_policy == "yes")
        lines.append(f"catalog (YAML seed): {len(companies)} companies, {sponsors} PERM-confirmed sponsors")

    try:
        tracked = list_companies(enabled=True)
        session_added = sum(1 for company in tracked if company.get("added_by") == "session")
        lines.append(f"catalog (companies table, agent-writable): {len(tracked)} enabled, {session_added} added by a session")
    except Exception as exc:
        lines.append(f"catalog (companies table): unavailable ({exc})")

    brief = _brief_service().get_active_brief(user_id)
    if brief:
        lines.append(f"brief: v{brief['version']} active (accepted {brief.get('accepted_at')})")
    else:
        lines.append("brief: none accepted yet -- call brief_get()")

    lines.append(f"last inbox change: {_last_sweep_at(user_id) or 'no roles recorded yet'}")

    try:
        analytics = service.get_analytics(user_id)
        funnel = analytics["funnel"]
        lines.append(
            f"inbox: {funnel['discovered_roles']} roles saved, {funnel['shortlisted_roles']} shortlisted, "
            f"{funnel['fit_evaluated_roles']} fit-evaluated"
        )
    except Exception:
        pass

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Universe: search, list, role detail
# ---------------------------------------------------------------------------


@mcp.tool()
def discover_search(
    search_intent: str = "",
    role_families: Optional[list[str]] = None,
    seniority: str = "any",
    remote_modes: Optional[list[str]] = None,
    include_locations: Optional[list[str]] = None,
    exclude_locations: Optional[list[str]] = None,
    must_have_keywords: Optional[list[str]] = None,
    avoid_keywords: Optional[list[str]] = None,
    prefer_visa_sponsorship: bool = False,
    refresh: bool = False,
) -> str:
    """Search the tracked company catalog (Tier A) for roles and save them to the inbox.

    Runs entirely on public ATS feeds with no model calls. A cold run over the
    whole catalog takes around a minute; results are cached after that, and
    `refresh` forces the feeds to be re-fetched. Prefer running `plan_search`
    first when you have not already read the user's North Star Brief this
    session -- it tells you what this call would search and lets the user
    correct it in one sentence before anything is fetched; call this
    directly once you already know the criteria (e.g. re-running the same
    search, or a narrow one-off lookup).

    Results are capped server-side (`settings.discover_max_display_results`,
    typically 20) and every result is also saved to the inbox regardless of
    the cap -- use `discover_list` afterwards to see more of what was saved.
    This tool covers Tier A (and Tier A only): it does not search Indeed,
    Dice, or the open web -- for those, search with your own tools and hand
    results to `ingest_posting` / `company_add`.

    role_families: software_engineering, platform_infrastructure, data_ml_ai,
    applied_ai_llmops, product_technical_product, solutions_customer_engineering.
    seniority: any, junior, mid, senior, staff, principal, manager, director.
    remote_modes: remote, hybrid, onsite.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    criteria = DiscoverSearchCriteria(
        search_intent=search_intent,
        role_families=role_families or [],
        seniority=seniority,
        remote_modes=remote_modes or [],
        include_locations=include_locations or [],
        exclude_locations=exclude_locations or [],
        must_have_keywords=must_have_keywords or [],
        avoid_keywords=avoid_keywords or [],
        prefer_visa_sponsorship=prefer_visa_sponsorship,
        page_size=settings.discover_max_display_results,
        refresh=refresh,
    )
    try:
        result = _service().search_roles(user_id, criteria)
    except DiscoverConfigError as exc:
        return f"Discovery not available: {exc}"
    except ValueError as exc:
        return f"Bad criteria: {exc}"

    roles = result.get("roles") or []
    warnings = result.get("warnings") or []
    header = f"Found {len(roles)} roles (source: {result.get('result_source')})"
    rendered = render_role_list(roles, header)
    if warnings:
        rendered += "\n\nwarnings: " + "; ".join(str(item) for item in warnings)
    return rendered


_OFFSET_NOTE_RE = re.compile(r"call again with offset=(\d+)")


def _shift_offset_note(rendered: str, base_offset: int) -> str:
    """Rebase a `render_role_list`/`paginate_text_blocks` "call again with offset=N" note.

    `render_role_list` speaks in offsets local to whatever `roles` list it was
    handed; `discover_list` below hands it one already-paged window fetched
    at `base_offset` (see `list_discovered_roles_for_user`'s new `offset`
    param). Left un-rebased, a caller that dutifully followed a page-2 note
    from a page-3 response would jump BACKWARDS to a within-page index
    instead of the actual next row in the inbox -- this adds `base_offset`
    back in so the number in the note is always a valid `discover_list(offset=...)`
    argument, not a local one that only made sense before this page was sliced.
    """
    if base_offset <= 0:
        return rendered
    return _OFFSET_NOTE_RE.sub(lambda m: f"call again with offset={base_offset + int(m.group(1))}", rendered)


@mcp.tool()
def discover_list(inbox_state: str = "active", search: str = "", limit: int = 40, offset: int = 0) -> str:
    """List saved roles from the inbox -- the default way to see what a sweep already found.

    Prefer this over `discover_search` when you just want to re-read what is
    already saved (no fetch, no ranking, effectively free); prefer
    `discover_search` when you want the feeds re-polled. inbox_state: active
    (discovered + shortlisted), shortlisted, dismissed, or all.

    `limit` is capped at 100 per call, but `offset` is a real pagination
    cursor into the store (`list_discovered_roles_for_user`'s `OFFSET`) -- it
    reaches every saved role, not just the top 100. When a page comes back
    completely full (exactly `limit` roles), there may be more behind it;
    this appends a note suggesting `offset + limit` for the next call rather
    than asserting more roles definitely exist (the store is not asked for a
    total count, so this is a heuristic, not a guarantee, and is only ever
    "there may be more", never a promise of exactly how many).
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    capped_limit = max(1, min(int(limit), 100))
    safe_offset = max(0, int(offset))
    try:
        roles = _service().list_roles(
            user_id,
            inbox_state=inbox_state,
            search=search or None,
            limit=capped_limit,
            offset=safe_offset,
        )
    except ValueError as exc:
        return f"Bad request: {exc}"

    rendered = _shift_offset_note(render_role_list(roles, f"{inbox_state} roles"), safe_offset)
    if len(roles) == capped_limit and "call again with offset=" not in rendered:
        rendered += (
            f"\n\nThis page is full ({capped_limit} roles) -- there may be more; call discover_list "
            f"again with offset={safe_offset + capped_limit} to check."
        )
    return rendered


@mcp.tool()
def discover_role(role_id: int, text_offset: int = 0) -> str:
    """Full detail for one role, including the complete job description and freshness evidence.

    The ONLY tool in this server that returns a whole posting -- that is the
    expensive part, so read one deliberately here rather than pulling the
    feed into context via `discover_list`. Also includes a freshness summary
    (age, repost count, near-identical open reqs, whether the text changed
    without the posted date moving -- see `resume_agent/services/discovery/
    freshness.py`) as EVIDENCE, never a verdict: this tool will never say a
    posting "is a ghost job", only what was observed. Decide that yourself.

    If the job description is long, it is windowed rather than silently cut
    -- a trailing note tells you how many characters remain and what
    `text_offset` to pass to keep reading; most postings fit in one page.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    role = _service().get_role_detail(user_id, role_id)
    if not role:
        return f"No role {role_id}."

    freshness_summary = None
    try:
        evidence_by_role = compute_freshness_for_roles([role])
        evidence = evidence_by_role.get(int(role_id))
        if evidence:
            freshness_summary = evidence.get("summary")
    except Exception:
        freshness_summary = None
    freshness_summary = freshness_summary or "no sighting history recorded for this role yet"

    return render_role_detail(role, freshness_summary=freshness_summary, text_offset=max(0, int(text_offset)))


@mcp.tool()
def discover_shortlist(role_id: int, comment: str = "") -> str:
    """Mark a role as shortlisted. The decision is remembered across sessions."""
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    role = _service().shortlist_role(user_id, role_id, comment=comment or None)
    return f"shortlisted [{role_id}] {role.get('company')} — {role.get('job_title')}" if role else f"No role {role_id}."


@mcp.tool()
def discover_dismiss(role_id: int, reasons: Optional[list[str]] = None, comment: str = "") -> str:
    """Dismiss a role. Give real reasons -- repeated ones become the evidence for a brief edit proposal.

    Prefer citing a reason that matches something the North Star Brief could
    actually express (level, domain, location, sponsorship, interview
    format) over a generic one; three or more dismissals citing the same
    reason are what `brief_propose_edit` and the automatic dismissal-pattern
    path draw on to suggest a brief change later.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    role = _service().dismiss_role(user_id, role_id, reasons=reasons or [], comment=comment or None)
    return f"dismissed [{role_id}] {role.get('company')} — {role.get('job_title')}" if role else f"No role {role_id}."


@mcp.tool()
def discover_open_in_tailor(role_id: int) -> str:
    """Hand a role to the tailoring flow, returning its seed payload.

    This is currently the only tailoring handoff this server exposes --
    `tailor_start`/`tailor_status`/`tailor_dry_run`/`open_in_app` are a later
    work package (WP7) and are not built yet. Until then, read the seed this
    returns and continue the existing tailoring flow with it directly.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    try:
        seed = _service().open_in_tailor(user_id, role_id)["discover_seed"]
    except KeyError:
        return f"No role {role_id}."
    except PermissionError as exc:
        return str(exc)
    return "\n".join(
        f"{name}: {value}"
        for name, value in seed.items()
        if name != "jd_text" and value not in (None, "")
    )


# ---------------------------------------------------------------------------
# North Star Brief
# ---------------------------------------------------------------------------


@mcp.tool()
def brief_get() -> str:
    """Read the user's active North Star Brief -- call this before searching or triaging.

    The brief is the only place criteria live (see
    docs/northstar_agentic_discovery.md section 5): it is what
    `triage_prepare` reads `core_domain`/`centrality_test` from by default,
    and what a thoughtful `plan_search` should be built around. If there is
    no accepted brief yet, this tells you how to create one rather than
    just saying "none" -- read that message rather than guessing the format.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    service = _brief_service()
    brief = service.get_active_brief(user_id)
    if brief:
        return (
            f"active brief v{brief['version']} (accepted {brief.get('accepted_at')}):\n\n"
            f"{brief['body_yaml']}"
        )

    versions = service.list_brief_versions(user_id)
    if versions:
        latest = versions[0]
        return (
            f"No accepted brief yet. Draft v{latest['version']} exists but is not active -- "
            f"read it, confirm with the user, then call brief_accept(version={latest['version']}):\n\n"
            f"{latest['body_yaml']}"
        )
    return (
        "No North Star Brief yet. Write one in prose/YAML covering level, domain, product context, "
        "location, immigration and interview preferences -- see docs/northstar_agentic_discovery.md "
        "section 5 for the shape (level.floor, domain.core, location.remote_first, immigration.h1b_transfer, "
        "interview.want/avoid, and a `rationale` for each). Then call "
        "brief_author(body_yaml=<the full YAML>, note='initial brief') to save it as a draft, "
        "then brief_accept(version=1) once the user has read it back and approved."
    )


@mcp.tool()
def brief_author(body_yaml: str, note: str = "") -> str:
    """Save a COMPLETE, user-authored brief as a new draft version. Never activates it.

    Use this for the very first brief (there is nothing yet to propose an
    edit against -- `brief_propose_edit` refuses without one) and for any
    wholesale rewrite the user dictated or fully approved themselves, where
    routing through `brief_propose_edit` + `brief_adopt_proposal` would only
    be ceremony around YAML nobody needs to review a second time.
    `body_yaml` must be the WHOLE brief, not a diff -- see `brief_propose_edit`
    for the diff-against-an-existing-brief path.

    Never makes the version active by itself -- read the saved YAML back to
    the user, then call `brief_accept(version=<the version this returns>)`
    once they explicitly approve it.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    try:
        saved = _brief_service().save_new_version(user_id, body_yaml)
    except BriefError as exc:
        return f"Not saved: {exc}"
    note_suffix = f" ({note})" if note else ""
    return (
        f"saved as v{saved['version']} (not active){note_suffix}. Read it back to the user, then call "
        f"brief_accept(version={saved['version']}) once they approve."
    )


@mcp.tool()
def brief_propose_edit(diff: str, rationale: str) -> str:
    """Record a reviewable proposal against the ACTIVE brief. Never writes a version, ever.

    One behaviour, always: stores `diff` + `rationale` as a citeable
    `brief_edit_proposal` row against the active brief -- nothing about
    matching changes, nothing merged, the active brief is completely
    untouched. This mirrors the rule in docs/discovery_feature.md: no hidden
    personalization, ever -- every change is visible, diffable YAML the user
    explicitly promoted.

    Requires an active (accepted) brief to propose against -- if there is
    none yet, this refuses and points you at `brief_author` instead; there is
    nothing yet to diff.

    To actually adopt what this recorded: merge `diff` into the active
    brief's YAML yourself, then call `brief_adopt_proposal(proposal_id=<the
    id in this response>, merged_yaml=<the FULL merged YAML>)`, then
    `brief_accept(version=<the new draft's version>)`. Use
    `brief_list_proposals` if you need to find a proposal's id again later.

    Use this after noticing a real pattern (repeated dismissals citing the
    same reason, an explicit "yes, drop X" from the user) -- not for a
    speculative tweak nobody asked for.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    active = _brief_service().get_active_brief(user_id)
    if active is None:
        return (
            "No active brief to propose a change against -- there is nothing yet to diff. Use "
            "brief_author(body_yaml=<the full YAML>) to write the first draft, then "
            "brief_accept(version=...) once the user approves it."
        )

    try:
        proposal = create_brief_proposal(user_id, active["id"], diff, rationale, [])
    except Exception as exc:
        return f"Not saved: {exc}"
    return (
        f"proposal [{proposal['id']}] against active brief v{active['version']}: {rationale}\n\n"
        f"diff:\n{diff}\n\n"
        "This does not change the active brief by itself. To adopt it: merge this diff into the "
        f"current YAML yourself, then call brief_adopt_proposal(proposal_id={proposal['id']}, "
        "merged_yaml=<the FULL merged YAML>), then brief_accept(version=<the new draft's version>)."
    )


@mcp.tool()
def brief_list_proposals(status: str = "") -> str:
    """List recorded brief-edit proposals -- how you find a `proposal_id` for `brief_adopt_proposal`.

    `status`: "proposed" (the default review queue -- nothing decided yet),
    "accepted", "rejected", or "" for every status. Needed whenever the
    proposal you want to adopt did not come from a `brief_propose_edit` call
    earlier in THIS conversation -- e.g. one the automatic
    dismissal-pattern path recorded, or one from an earlier session.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    normalized_status = status.strip().lower() or None
    proposals = _brief_service().list_brief_proposals(user_id, status=normalized_status)
    if not proposals:
        return f"No proposals{f' with status {status!r}' if normalized_status else ''}."

    lines = [f"{len(proposals)} proposal(s){f' with status {status!r}' if normalized_status else ''}:"]
    for proposal in proposals:
        lines.append(
            f"  [{proposal['id']}] status={proposal['status']} against brief_id={proposal['brief_id']} "
            f"(created {proposal.get('created_at')}): {proposal.get('rationale') or '(no rationale given)'}"
        )
        diff_text = str(proposal.get("diff_yaml") or "").strip()
        if diff_text:
            lines.append("      diff:")
            lines.extend(f"      {line}" for line in diff_text.splitlines())
    return "\n".join(lines)


@mcp.tool()
def brief_adopt_proposal(proposal_id: int, merged_yaml: str) -> str:
    """Turn a recorded proposal into a new draft brief version. The ONLY tool that does this.

    This is the step `brief_propose_edit` describes but cannot itself
    perform: `merged_yaml` must be the FULL brief YAML with the proposal's
    diff already merged in and reviewed. Marks the proposal `accepted` and
    creates a new, unaccepted draft version from `merged_yaml` in one atomic
    step (`BriefService.accept_proposal`) -- the prior version is never
    touched. Still does NOT make the new version active by itself: call
    `brief_accept(version=<the version this returns>)` once the user has
    read the new draft back and approved it. If you do not already have
    `proposal_id` in hand, call `brief_list_proposals` first.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    try:
        result = _brief_service().accept_proposal(user_id, proposal_id, merged_yaml)
    except (BriefError, ValueError) as exc:
        return f"Not adopted: {exc}"

    proposal = result["proposal"]
    brief = result["brief"]
    return (
        f"proposal [{proposal['id']}] marked {proposal['status']}; merged into new draft v{brief['version']} "
        f"(not active yet). Read it back to the user, then call brief_accept(version={brief['version']})."
    )


@mcp.tool()
def brief_accept(version: int) -> str:
    """Make a draft brief version the active one. A brief is immutable once accepted -- this cannot undo.

    Call this only after the user has read the draft (from `brief_get`,
    `brief_author`, or `brief_adopt_proposal`'s response) and explicitly
    approved it in the conversation -- never on the strength of your own
    judgement alone. Once accepted, a version never changes again; a further
    edit creates a new, higher version instead.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    try:
        accepted = _brief_service().accept_version(user_id, version)
    except ValueError as exc:
        return f"Not accepted: {exc}"
    return f"brief v{accepted['version']} is now active (accepted {accepted.get('accepted_at')})."


# ---------------------------------------------------------------------------
# plan_search
# ---------------------------------------------------------------------------


class _PlanApproval(BaseModel):
    """Elicitation schema for `plan_search`'s approval step -- primitive fields only, per the MCP spec."""

    approve: bool
    adjustment: str = ""


def _build_plan_text(user_id: int, intent: str) -> str:
    """A mechanical, zero-token search plan: sources, filters, caps, and what is NOT polled.

    See `plan_search`'s docstring for why this is deterministic rather than
    model-authored.
    """
    service = _service()
    status = service.get_status()
    lines = [f"Plan for: {intent or '(no stated intent -- reading the active brief as-is)'}"]

    if not status.get("enabled"):
        lines.append(f"discovery is not available on this instance: {status.get('reason')}")
        return "\n".join(lines)

    provider = service.provider
    if provider is not None and getattr(provider, "catalog", None) is not None:
        companies = provider.catalog.supported_companies()
        lines.append(f"sources: Tier A -- {len(companies)} tracked companies (public ATS feeds, this server polls these directly)")
    else:
        lines.append("sources: Tier A catalog unavailable")
    lines.append(
        "NOT included: Tier B (Indeed, Dice) and Tier C (open web) -- this server cannot search "
        "either. Search those yourself with your own tools if you want them, then hand results to "
        "ingest_posting(url) / company_add(url)."
    )

    brief = _brief_service().get_active_brief(user_id)
    derived = (brief or {}).get("derived_criteria") or {}
    role_families = derived.get("role_families") or []
    seniority = derived.get("seniority") or "any"
    if role_families or seniority != "any":
        lines.append(f"filters from the active brief (v{brief['version']}): role_families={role_families or 'any'}, seniority={seniority}")
    else:
        lines.append("no compiled brief filters available -- call brief_get() first, or pass filters directly to search(...)")

    hard_filters = derived.get("hard_filters") or []
    if hard_filters:
        lines.append(f"{len(hard_filters)} hard filter(s) from the brief will reject roles outright (see brief_get)")
    research_questions = derived.get("research_questions") or []
    if research_questions:
        lines.append(f"{len(research_questions)} research question(s) in the brief -- these need web_research on shortlisted roles, not a search filter")

    display_cap = settings.discover_max_display_results
    lines.append(f"review set capped at {display_cap} roles (rule: never surface more than 40 for one review pass)")
    lines.append(
        "This is a mechanical estimate (company counts, brief filters), not a model's judgement -- "
        "for the fuller reasoning search.plan.md describes (which companies to skip and why, whether "
        "the brief is ambiguous enough to ask one clarifying question), read "
        "resume_agent/prompts/library/search.plan.md's RULES yourself and improve on this before "
        "presenting it. There is no plan_search_record call: nothing here is persisted, so once the "
        "plan is approved (by the user, or via the elicitation below), call search(...) yourself with "
        "the criteria you settled on."
    )
    return "\n".join(lines)


@mcp.tool()
async def plan_search(intent: str, ctx: Context) -> str:
    """Propose what a search would do BEFORE running it -- call this before discover_search, every time.

    This is the workflow's central beat (docs/northstar_agentic_discovery.md
    section 0): the user gets a chance to correct scope in one sentence
    ("drop anything not remote-first") before anything is fetched. Costs
    nothing -- it makes no model call and fetches no feeds, only reads the
    active brief and catalog size.

    Unlike `fit_prepare`/`triage_prepare`, there is no `plan_search_record`.
    ASSUMPTION (documented per the plan's rule 6, since the tool table lists
    `plan_search` alone with no paired record call): a plan has nothing to
    persist. Its only two destinations are the conversation itself (you
    present it, the user corrects it) and a subsequent `discover_search`
    call once approved -- so recording it back to this server would be
    pointless ceremony. If the connected client supports interactive
    elicitation (`ctx.elicit`, form mode), this tool also asks for approval
    directly and returns that answer; if not, it says so plainly and asks
    you to get approval in the chat turn instead. Either way, this call
    never blocks waiting on a human who is not there -- an unsupported or
    failing elicitation degrades to text within this same call.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    plan_text = _build_plan_text(user_id, intent)

    supports_elicitation = False
    try:
        supports_elicitation = ctx.session.check_client_capability(
            types.ClientCapabilities(elicitation=types.ElicitationCapability())
        )
    except Exception:
        supports_elicitation = False

    if not supports_elicitation:
        return (
            plan_text
            + "\n\n(this client does not support interactive approval -- present the plan above to "
            "the user yourself and wait for a yes or a correction before calling search(...).)"
        )

    try:
        result = await ctx.elicit(f"{plan_text}\n\nRun this search?", _PlanApproval)
    except Exception as exc:
        return plan_text + f"\n\n(elicitation failed ({exc}) -- present the plan above yourself instead.)"

    if result.action == "accept" and result.data is not None:
        if result.data.approve:
            note = "approved via elicitation"
            if result.data.adjustment:
                note += f"; adjustment requested: {result.data.adjustment}"
            note += " -- call search(...) now with these filters, adjusted as noted."
        else:
            note = "declined via elicitation"
            if result.data.adjustment:
                note += f"; note: {result.data.adjustment}"
            note += " -- do not call search(...) yet."
    elif result.action == "decline":
        note = "declined via elicitation -- do not call search(...) yet."
    else:
        note = "cancelled -- do not call search(...) yet."

    return f"{plan_text}\n\n{note}"


# ---------------------------------------------------------------------------
# Session-first triage and fit (WP1a + WP6)
# ---------------------------------------------------------------------------


@mcp.tool()
def triage_prepare(role_ids: list[int], core_domain: str = "", centrality_test: str = "") -> str:
    """Render a batch triage question for YOU to answer: is each role's core work central, or a footnote?

    Prefer this over reading each role with `discover_role` one at a time --
    that costs a full job description per role; this costs one compact
    question per posting, batched. Call `triage_record` with your own answer
    afterwards to persist it (visible on the role from then on, e.g. in
    `discover_list` and `compare_roles`).

    `core_domain`/`centrality_test` default to the active brief's compiled
    values (`brief_get`) when not given -- pass them explicitly only when
    testing a hypothesis that differs from the accepted brief. Refuses (with
    no partial answer) rather than truncating when a batch would render over
    the token cap -- read the message for a batch size that will actually
    fit and split role_ids yourself.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    if len(role_ids) > _MAX_ROLE_IDS_PER_CALL:
        return f"Too many role_ids ({len(role_ids)}); split into batches of at most {_MAX_ROLE_IDS_PER_CALL}."

    if not core_domain or not centrality_test:
        brief = _brief_service().get_active_brief(user_id)
        derived = (brief or {}).get("derived_criteria") or {}
        core_domain = core_domain or derived.get("core_domain") or ""
        centrality_test = centrality_test or derived.get("centrality_test") or ""
    if not core_domain or not centrality_test:
        return (
            "triage_prepare needs core_domain and centrality_test. Neither was given, and the active "
            "brief (brief_get()) has none compiled yet. Pass them explicitly, or compile the brief first."
        )

    try:
        prepared = _service().prepare_triage(user_id, role_ids, core_domain, centrality_test)
    except ValueError as exc:
        return f"Cannot prepare: {exc}"

    rendered = _capped_prepared_response(prepared, len(role_ids), "Retry with")
    if rendered.startswith("Refusing to return this:"):
        return rendered
    return rendered + (
        f"\n\nAnswer the JSON shape above yourself, then call triage_record(role_ids={role_ids!r}, "
        f"token=<prepare_token above>, completion=<your JSON answer>) to persist it."
    )


@mcp.tool()
def triage_record(role_ids: list[int], token: str, completion: str) -> str:
    """Persist your own answer to a `triage_prepare` batch. Rejects a mismatched or unquoted verdict.

    `role_ids` must be the exact same list `triage_prepare` was called with
    (no fewer, no more, no substitutions) -- this is what stops a completion
    meant for one batch being recorded against a different one. Every
    verdict other than "unclear" must carry the supporting quote
    `discover.triage.md` requires; a verdict with no quote is refused
    outright rather than stored as an assertion with nothing behind it.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    brief = _brief_service().get_active_brief(user_id)
    brief_version = brief.get("version") if brief else None

    try:
        result = _service().record_triage(user_id, role_ids, token, completion, brief_version=brief_version)
    except CompletionInvalid as exc:
        return f"Not recorded: {exc}"

    roles = result.get("roles") or []
    lines = [f"triage recorded for {len(roles)} role(s):"]
    for role in roles:
        if not role:
            continue
        lines.append(f"  [{role.get('id')}] {role.get('triage_verdict')}: {role.get('triage_reason')}")
    return "\n".join(lines)


def _render_fit_suspended(role_id: int, suspended: resumable.Suspended) -> str:
    """A `resumable.Suspended` fit run, rendered like any other `*_prepare` response.

    Shared by `fit_prepare` and `fit_record` -- both can hand back a further
    question, and both must say the same thing when they do: which task_id
    this is (the "task:" line `_render_prepared` renders is NOT always
    `fit.evaluate` -- see `fit_prepare`'s own docstring), and the `run_id`
    every subsequent `fit_record` call for this exchange must repeat back
    unchanged.
    """
    rendered = _capped_prepared_response(
        suspended.prepared_task, 1, "This should not happen for one role; report it. Retry with"
    )
    if rendered.startswith("Refusing to return this:"):
        return rendered
    return rendered + (
        f"\n\nrun_id: {suspended.run_id}\n"
        f"Answer the JSON shape above yourself, then call fit_record(role_id={role_id}, "
        f"run_id={suspended.run_id!r}, token=<prepare_token above>, completion=<your JSON answer>) to "
        "continue -- this may hand back ANOTHER question (a different task_id) before a verdict is "
        "persisted; keep answering and calling fit_record with the same run_id until it reports a score."
    )


def _render_fit_recorded(role_id: int, result: dict) -> str:
    evaluation = result["evaluation"]
    return (
        f"fit recorded for [{role_id}]: {evaluation.get('score')}/10, should_apply={evaluation.get('should_apply')}\n"
        f"matching: {', '.join(evaluation.get('matching_areas') or []) or 'none'}\n"
        f"missing: {', '.join(evaluation.get('missing_areas') or []) or 'none'}"
    )


@mcp.tool()
def fit_prepare(role_id: int) -> str:
    """Render the FIRST fit-evaluation question for YOU to answer -- part of a MULTI-TURN exchange.

    Prefer this over any server-side "evaluate fit" call -- there isn't one
    exposed here on purpose: fit judgement is meant to run under the user's
    own subscription and model choice, not spend an API key on this
    backend's behalf (docs/northstar_agentic_discovery.md section 6.1).

    UNLIKE `triage_prepare`/`triage_record` (one prompt, one answer), this is
    NOT guaranteed to complete in a single `fit_prepare` + one `fit_record`
    round trip. Reaching `fit.evaluate` first requires parsing the resume
    and analysing the job description (`resume.parse`, `jd.analyze`), and
    with no API key configured on this backend those need answering by you
    too -- routed through the resumable pipeline spine
    (`resume_agent.pipelines.resumable.start_fit`) rather than run headless.
    So this call may hand back ANY of those three questions first, not
    always `fit.evaluate` -- read the "task:" line in the response to see
    which one. A `run_id` in the response ties the whole exchange together:
    pass it, unchanged, to every `fit_record` call for this role, and expect
    to be asked more than once before a verdict lands.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    try:
        result = _service().start_role_fit(user_id, role_id)
    except KeyError:
        return f"No role {role_id}."
    except ResumeUnavailable as exc:
        return f"Cannot prepare: {exc}"

    if isinstance(result, resumable.Suspended):
        return _render_fit_suspended(role_id, result)
    # The rare short-circuit path (see start_role_fit's docstring): every
    # answer this run needed was already cached, so it finished -- and was
    # already persisted -- without ever asking you anything.
    return _render_fit_recorded(role_id, result)


@mcp.tool()
def fit_record(role_id: int, run_id: str, token: str, completion: str) -> str:
    """Persist your answer to ONE question of a multi-turn `fit_prepare`/`fit_record` exchange.

    `run_id` must be the one `fit_prepare` (or the previous `fit_record` call
    in this same exchange) returned for this role -- it is rejected if it
    belongs to a different role or a different user. `token` must match the
    specific question you are answering right now (whatever task_id the last
    response's "task:" line named -- `resume.parse`, `jd.analyze`, or
    `fit.evaluate`), not necessarily `fit.evaluate` itself.

    If the run is not finished yet, this returns ANOTHER question in the
    exact same shape `fit_prepare` uses (same `run_id`) -- keep answering and
    calling this again until the response instead reports a persisted score.
    Once finished, writes fit_score/should_apply through the identical path
    `evaluate_role_fit` uses, so the web UI shows the same result.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    try:
        result = _service().continue_role_fit(user_id, role_id, run_id, token, completion)
    except KeyError:
        return f"No role {role_id}."
    except (resumable.RunNotFound, resumable.WrongRun, ValueError, PermissionError) as exc:
        return f"Not recorded: {exc}"
    except CompletionInvalid as exc:
        return f"Not recorded: {exc}"
    except ResumeUnavailable as exc:
        return f"Not recorded: {exc}"

    if isinstance(result, resumable.Suspended):
        return _render_fit_suspended(role_id, result)
    return _render_fit_recorded(role_id, result)


# ---------------------------------------------------------------------------
# compare_roles -- pure formatting, no model call, ever
# ---------------------------------------------------------------------------


@mcp.tool()
def compare_roles(role_ids: list[int], offset: int = 0) -> str:
    """One table of already-recorded fit/triage/freshness for several roles. Never calls a model.

    Prefer this over reading each role individually with `discover_role`
    once you have already run `fit_prepare`/`fit_record` and/or
    `triage_prepare`/`triage_record` on the set -- this is pure formatting
    over what those already wrote, at zero additional cost. A role with no
    fit or triage recorded yet says exactly that ("not evaluated" / "not
    triaged") rather than inventing a verdict -- if you see either of those,
    the answer is to go run the corresponding `*_prepare` tool, not to guess.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    if not role_ids:
        return "compare_roles: no role_ids given."
    if len(role_ids) > _MAX_ROLE_IDS_PER_CALL:
        return f"Too many role_ids ({len(role_ids)}); split into batches of at most {_MAX_ROLE_IDS_PER_CALL}."

    service = _service()
    blocks: list[str] = []
    for role_id in role_ids:
        role = service.get_role_detail(user_id, role_id)
        if not role:
            blocks.append(f"[{role_id}] (not found)")
            continue

        fit = None
        if role.get("fit_score") is not None:
            fit = {"score": role.get("fit_score"), "should_apply": role.get("fit_should_apply")}

        triage = None
        if role.get("triage_verdict"):
            triage = {"verdict": role.get("triage_verdict"), "reason": role.get("triage_reason")}

        freshness_summary = None
        freshness_raw = role.get("freshness_json")
        if freshness_raw:
            try:
                freshness_summary = json.loads(freshness_raw).get("summary")
            except (TypeError, ValueError, AttributeError):
                freshness_summary = None

        blocks.append(
            compare_row_block(
                {
                    "role_id": role_id,
                    "company": role.get("company"),
                    "job_title": role.get("job_title"),
                    "fit": fit,
                    "triage": triage,
                    "freshness_summary": freshness_summary,
                }
            )
        )

    body, next_offset, has_more = paginate_text_blocks(
        blocks, offset=max(0, int(offset)), max_tokens=max(1, TOKEN_CAP - 300)
    )
    rendered = f"{COMPARE_TABLE_HEADER}\n\n{body}"
    if has_more:
        rendered += (
            f"\n\n... {len(blocks) - next_offset} more not shown (would exceed the ~{TOKEN_CAP}-token cap) "
            f"-- call compare_roles again with offset={next_offset}."
        )
    return rendered


# ---------------------------------------------------------------------------
# Universe growth: company_add, ingest_posting, web_research
# ---------------------------------------------------------------------------


@mcp.tool()
def company_add(name_or_url: str) -> str:
    """Resolve a company to a public ATS board and add it to the tracked catalog, permanently.

    This is how the closed 304-company universe grows: once resolved, the
    company is polled by every future `discover_search` like any other
    tracked company -- growing the catalog is a one-time cost that pays off
    on every sweep after. Prefer passing a URL (a careers page, or a direct
    ATS board link) over a bare name when you have one: a URL is checked
    deterministically against known ATS patterns, while a bare name requires
    guessing board tokens and can miss. On failure this returns every
    provider and URL it tried -- use that to supply a better URL rather than
    calling this again with the same bare name.
    """
    try:
        resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    result = resolve_company(name_or_url, added_by="session")
    attempts = [asdict(attempt) for attempt in result.attempts]
    return render_resolution(result.name, result.resolved, attempts, result.company)


def _catalog_guardrails():
    try:
        return load_source_catalog()
    except SourceCatalogError:
        return None


@mcp.tool()
def ingest_posting(url: str) -> str:
    """Fetch one job posting URL you already found (your own search, not this server's) and save it.

    This server has no web search -- see `web_research`'s docstring for the
    full division of labour. Use this once you already have a specific
    posting URL: it fetches the page (public GET only, respecting
    robots.txt -- refuses login-gated hosts outright), parses it, runs the
    same hard body guardrails (clearance/citizenship exclusions) the ATS
    sweep runs, and saves it to the inbox alongside catalog results. Refuses
    to save -- clearly saying why -- rather than silently skipping a
    guardrail a catalog posting would have been held to.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    try:
        stub = fetch_and_normalize_posting(url, user_id=user_id)
    except PostingFetchBlocked as exc:
        return f"Refused: {exc}"
    except requests.RequestException as exc:
        return f"Fetch failed: {exc}"
    except Exception as exc:  # an unexpected page shape shouldn't crash the tool call
        return f"Could not parse {url} as a job posting: {exc}"

    if not stub.get("title") or not stub.get("company"):
        return (
            f"Fetched {url} but could not find both a job title and a company on the page -- not saved. "
            "This usually means the URL is a listing/search page rather than one specific posting."
        )

    catalog = _catalog_guardrails()
    if catalog is not None:
        blockers = blocking_body_matches(stub, catalog.body_guardrails)
        if blockers:
            return (
                f"Refused to save '{stub.get('title')}' at {stub.get('company')}: matches a hard "
                f"exclusion this catalog always enforces ({', '.join(blockers)}) -- the same rule the "
                "ATS sweep runs. Not saved."
            )

    description_text = stub.get("description_text") or ""
    canonical_url = normalize_url(stub.get("url") or url)
    raw_text_hash = hashlib.sha256(description_text.encode("utf-8")).hexdigest() if description_text else None

    payload = {
        "canonical_url": canonical_url,
        "source_urls": [canonical_url],
        "source_domain": stub.get("source_domain") or urlparse(canonical_url).netloc.lower(),
        "company": stub.get("company") or "",
        "job_title": stub.get("title") or "",
        "matched_title_variant": None,
        "location": stub.get("location") or "",
        "remote_mode": stub.get("declared_remote_mode") or "unknown",
        "employment_type": stub.get("employment_type") or "unknown",
        "apply_url": stub.get("apply_url") or canonical_url,
        "posted_at": stub.get("posted_at"),
        "posted_label": relative_posted_label(stub.get("posted_at")) or "Date unavailable",
        "date_confidence": "provider" if stub.get("posted_at") else "unknown",
        "archetype": classify_archetype(stub.get("title") or "", description_text),
        "extraction_confidence": 0.5 if description_text else 0.3,
        "raw_text": description_text,
        "raw_text_hash": raw_text_hash,
        "source_quality": stub.get("source_quality") or "session_ingest",
        "compensation": stub.get("compensation"),
        "req_id": None,
    }
    saved = save_or_merge_discovered_role_for_user(user_id, payload)
    try:
        record_role_sighting(saved["id"], "session_ingest", body_hash=raw_text_hash, req_id=None)
    except Exception:
        pass  # a role the store just accepted is the product working; a sighting failure must not undo that

    return f"ingested [{saved['id']}]\n{role_line(saved)}"


_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")


def _html_to_text(html: str, max_chars: int = 4000) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", html)
    text = _TAG_RE.sub(" ", text)
    text = unescape(text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_chars]


@mcp.tool()
def web_research(question: str, budget: int = 5, urls: Optional[list[str]] = None) -> str:
    """Answer a company question with citations -- but YOU find the pages, this server only fetches them.

    THE DIVISION OF LABOUR (read this before calling): this server has no
    web search of its own and never will (Claude Code does not expose one to
    an MCP server it hosts). Call this WITHOUT `urls` first, on a genuine
    research question ("do they let you use Claude Code in interviews",
    "do they port I-140 priority dates") that the posting itself cannot
    answer -- it will tell you to go search with your own tools. Once you
    have found up to `budget` candidate pages, call this AGAIN with the same
    `question` and those `urls`: this fetches each one (public GET only,
    respecting robots.txt) and renders the `company.evidence` question for
    YOU to answer, with a source URL and quote per claim -- never invent a
    fact about a company that is not attributable to a fetched page.
    """
    try:
        resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    budget = max(1, min(int(budget or 5), 10))
    if not urls:
        return (
            "This server has no web search of its own -- Tier C research is session-driven by design "
            "(docs/northstar_agentic_discovery.md section 4): the server fetches and reads pages, it "
            f"does not find them. Search the web yourself for up to {budget} pages that plausibly answer: "
            f"{question!r}. Then call web_research again with the same question, budget, and "
            "urls=[the pages you found]."
        )

    company_guess = ""
    try:
        host = urlparse(urls[0]).netloc.lower()
        parts = [part for part in host.split(".") if part not in ("www",)]
        if len(parts) >= 2:
            company_guess = parts[-2]
    except Exception:
        company_guess = ""

    pages_blocks: list[str] = []
    for url in urls[:budget]:
        try:
            html = fetch_posting_html(url)
        except PostingFetchBlocked as exc:
            pages_blocks.append(f"URL: {url}\n(fetch refused: {exc})")
            continue
        except requests.RequestException as exc:
            pages_blocks.append(f"URL: {url}\n(fetch failed: {exc})")
            continue
        pages_blocks.append(f"URL: {url}\n{_html_to_text(html)}")

    pages_text, _, has_more = paginate_text_blocks(pages_blocks, max_tokens=TOKEN_CAP - 3000)
    prepared = get_llm_service().prepare_task(
        "company.evidence",
        company=company_guess or "(unspecified -- infer from the pages)",
        questions=question,
        pages=pages_text,
    )
    rendered = _capped_prepared_response(prepared, len(urls[:budget]), "Fetch fewer pages at once, or retry with")
    if rendered.startswith("Refusing to return this:"):
        return rendered
    note = "\n\n(some fetched pages were dropped to stay under the token cap)" if has_more else ""
    return rendered + note


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
