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
docstring for why it has no `_record` counterpart. `tailor_start`/
`tailor_record` are the identical shape, just started two different ways:
`tailor_start` begins a real, persisted tailoring run and `tailor_dry_run`
begins a write-free preview run (`resumable.start_tailor` vs
`resumable.start_tailor_preview`) -- both then answer through the SAME
`tailor_record`, since a completion is a completion regardless of which
pipeline is waiting on it. `tailor_status` is a separate, pure read-only poll
(never advances a run, never costs a completion) -- kept apart from
`tailor_record` rather than folded in behind an optional argument, so the
tool surface reads the same shape everywhere: a "read this" tool, a
"prepare/start" tool, and a "record" tool, never one tool secretly doing two
jobs.

Register it with:

    claude mcp add northstar-jobs -- /path/to/.venv/bin/python -m resume_agent.agent.mcp_discovery

The user is resolved from RESUME_AGENT_USER_EMAIL, or automatically when the
local database holds exactly one user (a fresh install gets a local one). No
Google project, login or OAuth is involved: the resume is saved locally with
`resume_save` (see `resume_agent/storage/resume_store.py`).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from mcp.server.fastmcp import FastMCP

from ..config import PROJECT_ROOT, settings
from ..llm.session_executor import CompletionInvalid, PreparedTask, accept_completion, prepare_task
from ..pipelines import resumable
from ..pipelines.context import PipelineServices, TailorRequest
from ..pipelines.context_serialization import tailor_context_from_dict, tailor_context_to_dict
from ..pipelines.definitions import build_fit_pipeline, build_publish_pipeline
from ..validation import requirements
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
from ..services.discovery.job_api_provider import (
    hydrate_stub_body,
    is_out_of_scope_url,
    normalize_dice_job,
    normalize_indeed_job,
    parse_indeed_markdown,
)
from ..services.discovery.posting_extractor import normalize_url, relative_posted_label
from ..services.discovery.role_families import classify_archetype
from ..services.discovery.source_catalog import SourceCatalogError, load_source_catalog
from ..services.llm_service import extract_json_response
from ..services.resume_source import ResumeUnavailable
from ..storage import resume_store, user_store
from ..storage.user_store import (
    get_company,
    get_db_connection,
    list_company_evidence,
    list_discovered_role_feedback_for_user,
    list_discovered_roles_for_user,
    mark_discovered_role_opened_in_tailor_for_user,
    record_company_evidence,
    record_role_sighting,
    save_or_merge_discovered_role_for_user,
    upsert_company,
)
from .tool_rendering import (
    COMPARE_TABLE_HEADER,
    TOKEN_CAP,
    compare_row_block,
    estimate_tokens,
    paginate_text_blocks,
    render_resolution,
    render_role_detail,
    sponsorship_summary,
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
    no access to, so it is resolved from the database instead: the user named by
    RESUME_AGENT_USER_EMAIL; else the single user with a Google identity (so an
    install that signed in to the web app resolves as before); else, with none
    of those, the only user row; else -- a fresh install -- a new local user
    with no Google identity.
    """
    email = os.environ.get("RESUME_AGENT_USER_EMAIL", "").strip()
    conn = get_db_connection()
    try:
        if email:
            row = conn.execute("SELECT id FROM users WHERE lower(email) = ?", (email.lower(),)).fetchone()
            if not row:
                raise UserResolutionError(f"No local user with email {email!r}.")
            return int(row["id"])

        rows = conn.execute("SELECT id, email FROM users WHERE google_sub IS NOT NULL").fetchall()
        if len(rows) == 1:
            return int(rows[0]["id"])
        if not rows:
            rows = conn.execute("SELECT id, email FROM users").fetchall()
            if len(rows) == 1:
                return int(rows[0]["id"])
            if not rows:
                return int(user_store.create_local_user()["id"])
        addresses = ", ".join(str(row["email"] or f"#{row['id']}") for row in rows)
        raise UserResolutionError(f"Several local users ({addresses}). Set RESUME_AGENT_USER_EMAIL.")
    finally:
        conn.close()


_NO_RESUME = (
    "No resume saved yet. Call resume_save with one of: file_path=<a .pdf/.docx/.txt/.md file>, "
    "text=<the pasted resume>, or, for a Google Doc, read it with your Google Drive connector and pass its "
    "text with source=<the doc link>."
)


def _run_lacks_resume(row: Optional[dict]) -> bool:
    """True for a run started before resumes were saved locally: no resume text on it, and the load step never ran."""
    if not row:
        return False
    context = row.get("context") or {}
    request = context.get("request") or {}
    if not request:  # not a stored pipeline request at all: leave it to the pipeline to complain
        return False
    has_text = request.get("resume_text") or (context.get("fields") or {}).get("resume_text")
    return not has_text and "load_resume" not in (row.get("completed_steps") or [])


def _restart_message(start_tool: str) -> str:
    return (
        f"Not recorded: this run was started before resumes were saved locally and cannot continue; "
        f"start again with {start_tool} (after resume_save)."
    )


def _saved_resume_text() -> Optional[str]:
    """The saved resume's text, or None when there is none (or it cannot be read)."""
    try:
        saved = resume_store.load_resume()
    except OSError:
        return None
    return saved.text if saved else None


class BackendModelCallRefused(RuntimeError):
    """A tool tried to make a completion call on this backend's own key.

    Never caught and turned into a tool response: reaching this is a bug in
    this module, not a condition a session can do anything about.
    """


class PrepareOnlyLLMService:
    """The prompt-rendering half of an `LLMService`, with no provider behind it.

    This server's first design rule is that the backend calls no hosted model
    -- judgement happens in the session, through the
    `*_prepare`/`*_record` protocol (see this module's docstring and
    `llm/session_executor.py`). But the services this module constructs
    (`DiscoverRolesService`, `BriefService`) each hold ONE `llm_service` that
    both the session paths (`prepare_task`, network-free by construction) and
    the headless paths (`run_task`, a real billed completion) read off. Handing
    them a live service to satisfy the first silently enabled the second:
    `DiscoverRolesService._enrich_roles` would call `run_task("discover.enrich")`
    up to `discover_enrichment_batch_size * discover_max_enrichment_calls`
    times per uncached sweep, against whatever `LLM_PROVIDER` is configured.

    So this exposes `prepare_task` and refuses the three completion entry
    points. Two mechanisms, deliberately both:

    1. `run_task` / `invoke_structured` / `invoke_with_retry` raise
       `BackendModelCallRefused`, naming the task, so a new code path that
       reaches for one fails loudly instead of quietly billing.
    2. `__bool__` is False, because `_enrich_roles` decides between the model
       and its free deterministic fallback with `if not self.llm_service`.
       Raising alone would NOT be enough there: that guard would pass for any
       truthy object, enrichment would call `run_task`, and its own
       `except Exception` would catch the refusal and fall back -- but only
       after writing the fallback payload into the `discover_llm_enrichment`
       cache under the model-prompt cache key, where a later headless run
       would read it back as a model answer. Being falsy takes the fallback
       branch before any of that happens, which is the real requirement:
       zero `run_task` calls and zero cache writes.

    It wraps no `LLMService`: building one builds the configured provider, so
    a missing provider package or API key used to break tools that only ever
    render a prompt. Readers of the other `LLMService` attributes
    (`_enrichment_cache_key`, the pipeline engine's `usage_snapshot`) already
    default when they are absent.
    """

    def __bool__(self) -> bool:
        return False

    def prepare_task(self, task_id: str, **variables: Any):
        return prepare_task(task_id, **variables)

    def _refuse(self, call: str):
        raise BackendModelCallRefused(
            f"{call} was called on the northstar-jobs backend, which never calls a hosted model. "
            "Use the matching *_prepare / *_record tool pair so the session answers it instead."
        )

    def run_task(self, task_id: str, **variables: Any):
        self._refuse(f"run_task({task_id!r})")

    def invoke_structured(self, *args: Any, **kwargs: Any):
        self._refuse("invoke_structured")

    def invoke_with_retry(self, *args: Any, **kwargs: Any):
        self._refuse("invoke_with_retry")


def _prepare_only_llm() -> PrepareOnlyLLMService:
    """The only llm_service any tool in this module is allowed to hold."""
    return PrepareOnlyLLMService()


def _service() -> DiscoverRolesService:
    # Prepare-only, not the live service: start_role_fit/continue_role_fit and
    # prepare_triage need something to call .prepare_task on, and nothing here may call a model.
    # See PrepareOnlyLLMService for why it is also falsy.
    return DiscoverRolesService(llm_service=_prepare_only_llm())


def _brief_service() -> BriefService:
    # Prepare-only for the same reason: the tools here use the session pairs
    # -- `prepare_compile_brief` / `prepare_propose_brief_edit` and their
    # `record_*` halves -- and BriefService has no headless (`run_task`)
    # variant of either to reach for.
    return BriefService(_prepare_only_llm())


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
        # `provider.catalog` is already the merged catalog (curated YAML plus
        # the companies table's resolved boards), so this count is what a
        # search actually polls.
        added = len(companies) - len(load_source_catalog().supported_companies())
        lines.append(
            f"catalog: {len(companies)} companies ({max(added, 0)} added via company_add), "
            f"{sponsors} confirmed sponsors"
        )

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
    # The accepted brief's hard filters are enforced on the sweep, so a clause
    # the user wrote ("no hybrid", "staff or above") actually removes roles
    # instead of only shaping the query. None when no brief is accepted yet, or
    # when one was accepted before the compile step ran.
    compiled = _brief_service().get_active_compiled(user_id)
    try:
        result = _service().search_roles(user_id, criteria, compiled_brief=compiled)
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

    return render_role_detail(
        role,
        freshness_summary=freshness_summary,
        sponsorship_line=_sponsorship_line(role.get("company")),
        text_offset=max(0, int(text_offset)),
    )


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
    format) over a generic one; the reasons recorded here are the ONLY
    evidence `brief_propose_edit` can draw on, and it refuses to propose
    anything until three or more of them cite the same reason -- a vague
    reason is a dismissal that can never become a brief change.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    role = _service().dismiss_role(user_id, role_id, reasons=reasons or [], comment=comment or None)
    return f"dismissed [{role_id}] {role.get('company')} — {role.get('job_title')}" if role else f"No role {role_id}."


@mcp.tool()
def discover_open_in_tailor(role_id: int) -> str:
    """Hand a role to the LEGACY tailoring flow, returning its seed payload.

    Prefer `tailor_start` (WP7) instead: it drives the actual tailor pipeline
    through the resumable spine and hands back a reviewable draft, whereas
    this tool only marks the role opened and returns raw fields (company,
    title, JD text, ...) for a caller building its own request by hand. Kept
    for callers that still want that seed payload directly rather than a
    pipeline run.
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
            f"read it, confirm with the user, then call brief_compile_prepare(version={latest['version']}) "
            f"(skip if it was already compiled) and finally brief_accept(version={latest['version']}):\n\n"
            f"{latest['body_yaml']}"
        )
    return (
        "No North Star Brief yet. Write one in prose/YAML covering level, domain, product context, "
        "location, immigration and interview preferences -- see docs/northstar_agentic_discovery.md "
        "section 5 for the shape (level.floor, domain.core, location.remote_first, immigration.h1b_transfer, "
        "interview.want/avoid, and a `rationale` for each). Then call "
        "brief_author(body_yaml=<the full YAML>, note='initial brief') to save it as a draft, "
        "then brief_compile_prepare(version=1) to turn it into enforceable rules, and brief_accept(version=1) "
        "once the user has read it and the compiled rules back and approved."
    )


@mcp.tool()
def brief_author(body_yaml: str, note: str = "") -> str:
    """Save a COMPLETE, user-authored brief as a new draft version. Never activates it.

    Use this for the very first brief (there is nothing yet to propose an
    edit against -- `brief_propose_edit` refuses without one) and for any
    wholesale rewrite the user dictated or fully approved themselves. It is
    also the ONLY way to record a change the user asked for directly:
    `brief_propose_edit` takes no diff from you and will not propose one
    without three dismissals citing the same reason, so a user's explicit
    "drop X" belongs here, as the whole YAML, not there.

    Never makes the version active by itself, and a draft is not yet usable:
    its clauses are prose until `brief_compile_prepare` /
    `brief_compile_record` turn them into the hard filters a search enforces.
    Read the saved YAML back to the user, call
    `brief_compile_prepare(version=<the version this returns>)`, then
    `brief_accept` once they explicitly approve it.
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
        f"brief_compile_prepare(version={saved['version']}) to compile it into the rules a search enforces "
        f"-- brief_accept(version={saved['version']}) refuses an uncompiled draft."
    )


# How far back a brief-edit proposal may draw its evidence from. The same
# window `DiscoverRolesService.learning_signals` reports as
# `repeated_reasons_last_90_days`, and the one `brief.propose_diff`'s human
# template heading names ("DISMISSALS IN THE LAST 90 DAYS") -- so that heading
# is true of what the prompt is actually given.
_DISMISSAL_LOOKBACK_DAYS = 90

# Ceiling on how many dismissed roles are read to build that evidence. The
# threshold needs three citations of one reason, so this is only about not
# walking an unbounded inbox for a single tool call.
_DISMISSAL_ROLE_SCAN_LIMIT = 200


def _recent_dismissals(user_id: int) -> list[dict[str, Any]]:
    """The user's recent dismissals, one entry per (role, stated reason).

    Composed from the two accessors that already exist -- the dismissed inbox
    (`list_discovered_roles_for_user`) and each role's recorded decisions
    (`list_discovered_role_feedback_for_user`) -- rather than a new query, so
    the inbox state and the feedback rows this reads are the exact ones
    `discover_dismiss` wrote.

    Shaped for `BriefService`: `_qualifying_reason` groups on `reason` to
    apply `PROPOSAL_DISMISSAL_THRESHOLD`, and `_format_dismissals` quotes
    `company`/`title`/`reason`/`dismissed_at` into the prompt, which is what
    makes the proposal checkable against what the user actually said. One
    entry per reason, not per role: a dismissal citing two reasons is a
    citation of each.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=_DISMISSAL_LOOKBACK_DAYS)
    dismissals: list[dict[str, Any]] = []
    roles = list_discovered_roles_for_user(
        user_id, inbox_state="dismissed", limit=_DISMISSAL_ROLE_SCAN_LIMIT
    )
    for role in roles:
        events = list_discovered_role_feedback_for_user(user_id, int(role["id"]), limit=20)
        for event in events:
            if event.get("decision") != "not_relevant":
                continue
            created_at = str(event.get("created_at") or "")
            try:
                when = datetime.fromisoformat(created_at)
            except ValueError:
                # Cannot be asserted to fall inside the window the prompt's
                # heading claims, so it is left out rather than quoted under it.
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when < cutoff:
                continue
            for reason in event.get("reasons") or []:
                text = str(reason).strip()
                if not text:
                    continue
                dismissals.append(
                    {
                        "company": role.get("company"),
                        "title": role.get("job_title"),
                        "reason": text,
                        "dismissed_at": created_at,
                        "comment": event.get("comment"),
                    }
                )
    return dismissals


@mcp.tool()
def brief_propose_edit() -> str:
    """Render the brief-edit question for YOU to answer -- phase 1 of a TWO-CALL exchange.

    This is `fit_prepare`/`fit_record`'s shape, not a one-shot write: this
    call renders the `brief.propose_diff` prompt from the active brief and the
    user's own recent dismissals and stops; you answer it; then
    `brief_propose_edit_record(token=..., completion=...)` stores the result.
    Nothing is written by this call, ever.

    THE GATE, CHECKED HERE AND BEFORE ANY PROMPT IS RENDERED: a brief edit may
    only be proposed off three or more dismissals in the last 90 days citing
    the SAME reason (`BriefService.PROPOSAL_DISMISSAL_THRESHOLD`), and it must
    quote them -- the "no hidden personalization" rule in
    docs/discovery_feature.md means the user has to be able to check the
    reasoning against what they actually said. Below the threshold this
    returns, plainly, that there is not enough evidence yet and creates
    nothing. There is no way to pass a diff in by hand: for a wholesale
    rewrite the user dictated, use `brief_author`.

    Requires an active (accepted) brief to propose against -- if there is none
    yet, this refuses and points you at `brief_author` instead; there is
    nothing yet to diff. The dismissals come from the store, not from you:
    they are what `discover_dismiss` recorded, so give real reasons there.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    service = _brief_service()
    active = service.get_active_brief(user_id)
    if active is None:
        return (
            "No active brief to propose a change against -- there is nothing yet to diff. Use "
            "brief_author(body_yaml=<the full YAML>) to write the first draft, then "
            "brief_accept(version=...) once the user approves it."
        )

    dismissals = _recent_dismissals(user_id)
    prepared = service.prepare_propose_brief_edit(active["body_yaml"], dismissals)
    if prepared is None:
        counts: dict[str, int] = {}
        for item in dismissals:
            counts[item["reason"]] = counts.get(item["reason"], 0) + 1
        top = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:5]
        observed = ", ".join(f"{reason!r} x{count}" for reason, count in top) or "none recorded"
        return (
            f"No proposal prepared, and nothing was created: no dismissal reason in the last "
            f"{_DISMISSAL_LOOKBACK_DAYS} days has the three citations a brief edit needs "
            f"(docs/discovery_feature.md: a change must be checkable against what the user said). "
            f"Reasons seen: {observed}. Dismiss more roles with real, repeatable reasons via "
            "discover_dismiss, or -- if the user has dictated a change themselves -- use "
            "brief_author with the full YAML."
        )

    rendered = _render_prepared(prepared)
    if estimate_tokens(rendered) > TOKEN_CAP:
        # `prepare_propose_brief_edit` only ever formats the ONE qualifying
        # dismissal group, bounded by `_DISMISSAL_ROLE_SCAN_LIMIT`, so this is
        # not reachable with today's limits -- but the cap is a law of this
        # server, not a best effort, so it is checked rather than assumed.
        return (
            f"Refusing to return this: the prompt rendered to ~{estimate_tokens(rendered)} tokens, over "
            f"the ~{TOKEN_CAP}-token cap, and truncating the prompt you are meant to answer would drop "
            "dismissals off the end of the evidence. Nothing was created."
        )
    return rendered + (
        "\n\nAnswer the JSON shape above yourself -- `evidence` must quote the dismissals it rests "
        "on, or the proposal is refused -- then call brief_propose_edit_record(token=<prepare_token "
        "above>, completion=<your JSON answer>) to record it."
    )


@mcp.tool()
def brief_propose_edit_record(token: str, completion: str) -> str:
    """Store YOUR answer to `brief_propose_edit` as a reviewable proposal. Never writes a version.

    Phase 2 of the pair. Writes at most one `brief_edit_proposal` row against
    the active brief (`BriefService.record_brief_edit_proposal`); the active
    brief itself is completely untouched, and no brief version is created --
    that is `brief_adopt_proposal` + `brief_accept`, below.

    Refuses an uncited proposal: `has_proposal: true` with an empty `evidence`
    array is rejected and nothing is stored, the same all-or-nothing
    discipline `company_research_record` applies to an answer with no quote.
    `brief.propose_diff` rule 3 is "quote the dismissals", and a proposal the
    user cannot check against what they said is the hidden personalization
    this whole path exists to prevent.

    A completion that declines (`has_proposal: false`, which that prompt's
    rule 2 explicitly allows) is accepted and stores nothing -- that is a
    valid outcome, not an error.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    service = _brief_service()
    active = service.get_active_brief(user_id)
    if active is None:
        return "No active brief to record a proposal against -- it was accepted or replaced since you asked."

    # Checked before `record_brief_edit_proposal`, which writes as soon as it
    # has validated the token: refusing afterwards would leave the uncited row
    # behind. `accept_completion` (inside that call) remains the authoritative
    # validator -- this only reads the payload it is about to be handed.
    try:
        preview = extract_json_response(completion)
    except Exception:
        preview = None
    if isinstance(preview, dict) and preview.get("has_proposal") and not (preview.get("evidence") or []):
        return (
            "Not recorded: this proposal has has_proposal=true but an empty `evidence` array -- "
            "a brief edit the user cannot check against their own dismissals is exactly what the "
            "no-hidden-personalization rule forbids (brief.propose_diff rule 3: quote the "
            "dismissals). Nothing was stored; re-answer with the dismissals it rests on."
        )

    try:
        proposal = service.record_brief_edit_proposal(
            token, completion, user_id=user_id, brief_id=active["id"]
        )
    except CompletionInvalid as exc:
        return f"Not recorded: {exc}"
    except BriefError as exc:
        return f"Not recorded: {exc}"

    if proposal is None:
        return (
            "No proposal recorded: your answer declined to propose a change (has_proposal=false), "
            "which brief.propose_diff rule 2 allows. Nothing was written."
        )

    evidence = proposal.get("evidence") or []
    lines = [
        f"proposal [{proposal['id']}] against active brief v{active['version']}: "
        f"{proposal.get('rationale') or '(no rationale given)'}",
        "",
        f"diff:\n{proposal.get('diff_yaml')}",
        "",
        f"evidence ({len(evidence)} dismissal(s) quoted):",
    ]
    for item in evidence:
        if not isinstance(item, dict):
            lines.append(f"  - {item}")
            continue
        when = str(item.get("dismissed_at") or "").strip()
        suffix = f" ({when})" if when else ""
        lines.append(f"  - {item.get('role') or '(role not named)'}: {item.get('reason')}{suffix}")
    lines.append("")
    lines.append(
        "This does not change the active brief by itself. To adopt it: merge this diff into the "
        f"current YAML yourself, then call brief_adopt_proposal(proposal_id={proposal['id']}, "
        "merged_yaml=<the FULL merged YAML>), then brief_compile_prepare(version=<the new draft's version>), "
        "then brief_accept(version=<the new draft's version>)."
    )
    return "\n".join(lines)


@mcp.tool()
def brief_list_proposals(status: str = "") -> str:
    """List recorded brief-edit proposals -- how you find a `proposal_id` for `brief_adopt_proposal`.

    `status`: "proposed" (the default review queue -- nothing decided yet),
    "accepted", "rejected", or "" for every status. Needed whenever the
    proposal you want to adopt did not come from a
    `brief_propose_edit`/`brief_propose_edit_record` exchange earlier in THIS
    conversation -- e.g. one the automatic dismissal-pattern path recorded, or
    one from an earlier session.

    Prints each proposal's quoted `evidence` alongside its diff, not just the
    rationale: the dismissals a proposal rests on are the only way the user
    can check it, so a review queue that hides them is a review of nothing.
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
        evidence = proposal.get("evidence") or []
        if evidence:
            lines.append(f"      evidence ({len(evidence)} dismissal(s) quoted):")
            for item in evidence:
                if isinstance(item, dict):
                    lines.append(f"        - {item.get('role') or '(role not named)'}: {item.get('reason')}")
                else:
                    lines.append(f"        - {item}")
        else:
            lines.append("      evidence: none recorded (nothing to check this against)")
    return "\n".join(lines)


@mcp.tool()
def brief_adopt_proposal(proposal_id: int, merged_yaml: str) -> str:
    """Turn a recorded proposal into a new draft brief version. The ONLY tool that does this.

    This is the step `brief_propose_edit_record` describes but cannot itself
    perform: `merged_yaml` must be the FULL brief YAML with the proposal's
    diff already merged in and reviewed. Marks the proposal `accepted` and
    creates a new, unaccepted draft version from `merged_yaml` in one atomic
    step (`BriefService.accept_proposal`) -- the prior version is never
    touched. Still does NOT make the new version active by itself: call
    `brief_compile_prepare(version=<the version this returns>)` (the new
    draft has no compiled rules yet), then `brief_accept` once the user has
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
        f"(not active yet). Read it back to the user, then call "
        f"brief_compile_prepare(version={brief['version']}) -- the new draft has no compiled rules yet, so "
        f"brief_accept(version={brief['version']}) would refuse it."
    )


@mcp.tool()
def brief_compile_prepare(version: int) -> str:
    """Render the brief-compile question for YOU to answer -- phase 1 of a TWO-CALL exchange.

    A saved draft is only prose until it is compiled: this is the step that
    turns the brief's clauses into the hard filters, locations, keywords and
    research questions `discover_search` actually enforces. Without it a brief
    can be accepted and then filter nothing, which is why `brief_accept`
    refuses an uncompiled version. Call this after `brief_author` (or
    `brief_adopt_proposal`) and before `brief_accept`.

    `version` names a DRAFT: an accepted version is immutable and cannot be
    compiled after the fact -- author a new version instead. This call renders
    the `brief.compile` prompt from that draft's YAML and stops; you answer it;
    then `brief_compile_record(token=..., completion=..., version=...)` stores
    the result on the draft. Nothing is written by this call.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    service = _brief_service()
    row = service.get_brief_version(user_id, version)
    if row is None:
        return f"Not compiled: there is no brief v{version}. Use brief_author to save a draft first."
    if row.get("accepted_at"):
        return (
            f"Not compiled: brief v{version} is already accepted, and an accepted version is "
            "immutable -- its compiled rules cannot be changed. Author a new version with "
            "brief_author(body_yaml=<the full YAML>) and compile that one."
        )

    try:
        prepared = service.prepare_compile_brief(row["body_yaml"])
    except BriefError as exc:
        return f"Not compiled: {exc}"

    rendered = _render_prepared(prepared)
    if estimate_tokens(rendered) > TOKEN_CAP:
        return (
            f"Refusing to return this: the compile prompt rendered to ~{estimate_tokens(rendered)} tokens, "
            f"over the ~{TOKEN_CAP}-token cap, and truncating a prompt you are meant to answer would "
            "drop clauses of the brief off the end. Nothing was written; shorten the brief and "
            "save it again with brief_author."
        )
    return rendered + (
        "\n\nAnswer the JSON shape above yourself, then call brief_compile_record(token=<prepare_token "
        f"above>, completion=<your JSON answer>, version={version}) to record it."
    )


@mcp.tool()
def brief_compile_record(token: str, completion: str, version: int) -> str:
    """Store YOUR answer to `brief_compile_prepare` on the draft. Never activates it.

    Phase 2 of the pair. Validates the completion against the `brief.compile`
    schema (a missing key is refused, not defaulted -- an empty criteria set
    would match everything) and persists the compiled rules onto brief
    `version`, which must still be an unaccepted draft. The reply reads the
    compiled hard filters back so the user can check them against what they
    meant before approving; `brief_accept(version=...)` is the next step.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    try:
        result = _brief_service().record_compiled_brief(token, completion, user_id=user_id, version=version)
    except CompletionInvalid as exc:
        return f"Not compiled: {exc}"
    except BriefError as exc:
        return f"Not compiled: {exc}"
    except ValueError as exc:
        # `set_brief_criteria` refusing an unknown or already-accepted version.
        return f"Not compiled: {exc}"

    compiled = result["compiled"]
    hard_filters = [
        str(entry.get("clause") or "").strip() for entry in compiled.hard_filters if isinstance(entry, dict)
    ]
    lines = [
        f"compiled brief v{version} (still a draft, not active): {len(hard_filters)} hard filter(s), "
        f"{len(compiled.research_questions)} research question(s).",
        "",
        "hard filters -- a role breaking any of these is dropped from discover_search, citing the clause:",
    ]
    lines.extend(f"  - {clause}" for clause in hard_filters)
    if not hard_filters:
        lines.append("  (none -- this brief will filter nothing; check that is what the user meant)")
    lines.extend(
        [
            "",
            "derived search criteria:",
            f"  seniority: {compiled.seniority or 'any'}",
            f"  role_families: {', '.join(compiled.role_families) or '(none)'}",
            f"  remote_modes: {', '.join(compiled.remote_modes) or '(any)'}",
            f"  include_locations: {', '.join(compiled.include_locations) or '(none)'}",
            f"  exclude_locations: {', '.join(compiled.exclude_locations) or '(none)'}",
            f"  must_have_keywords: {', '.join(compiled.must_have_keywords) or '(none)'}",
            f"  avoid_keywords: {', '.join(compiled.avoid_keywords) or '(none)'}",
            f"  title_negative: {', '.join(compiled.title_negative) or '(none)'}",
            "",
            "Read these rules back to the user. Once they approve, call "
            f"brief_accept(version={version}); if they are wrong, fix the YAML with brief_author and "
            "compile the new version instead.",
        ]
    )
    return "\n".join(lines)


@mcp.tool()
def brief_accept(version: int) -> str:
    """Make a COMPILED draft brief version the active one. A brief is immutable once accepted -- this cannot undo.

    Refuses a version that was never compiled: an uncompiled brief has no
    rules for `discover_search` to enforce, so activating it would look like
    it worked and filter nothing. Call `brief_compile_prepare(version=...)`
    and `brief_compile_record` first.

    Call this only after the user has read the draft (from `brief_get`,
    `brief_author`, or `brief_adopt_proposal`'s response) and the compiled
    rules `brief_compile_record` printed, and explicitly approved them in the
    conversation -- never on the strength of your own judgement alone. Once
    accepted, a version never changes again; a further edit creates a new,
    higher version instead.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    service = _brief_service()
    # Checked on the version row BEFORE `accept_version` stamps it: once
    # accepted a version is immutable, so an uncompiled one could never be
    # fixed afterwards. This is the single gate every path to an active brief
    # passes through.
    row = service.get_brief_version(user_id, version)
    if row is None:
        return f"Not accepted: there is no brief v{version}."
    if not row.get("derived_criteria"):
        return (
            f"Not accepted: brief v{version} has not been compiled, so it has no rules for a search to "
            f"enforce and accepting it would filter nothing -- and an accepted version can never be "
            f"compiled afterwards. Call brief_compile_prepare(version={version}) first, answer it, "
            f"record it with brief_compile_record, then call brief_accept(version={version}) again."
        )
    try:
        accepted = service.accept_version(user_id, version)
    except ValueError as exc:
        return f"Not accepted: {exc}"
    return f"brief v{accepted['version']} is now active (accepted {accepted.get('accepted_at')})."


# ---------------------------------------------------------------------------
# plan_search
# ---------------------------------------------------------------------------


def _plan_search_mechanical_facts(user_id: int) -> dict[str, Any]:
    """The zero-token facts `plan_search` can compute for free -- catalog size, brief filters,
    caps, and what is NOT polled. Fed into `search.plan`'s human template as-is; the RULES that
    turn these facts into an actual plan (which companies to skip and why, whether to ask a
    clarifying question, never exceeding 40 roles) live in the task's system prompt, not here --
    see `plan_search`'s own docstring for why this split moved from Python into the prompt.

    `enabled=False` short-circuits `plan_search` before it ever renders the task -- there is no
    plan worth reasoning about when discovery itself is not configured on this instance.
    """
    service = _service()
    status = service.get_status()
    if not status.get("enabled"):
        return {
            "enabled": False,
            "reason": f"discovery is not available on this instance: {status.get('reason')}",
        }

    provider = service.provider
    if provider is not None and getattr(provider, "catalog", None) is not None:
        companies = provider.catalog.supported_companies()
        catalog_summary = (
            f"Tier A: {len(companies)} tracked companies (public ATS feeds, polled directly). "
            "Tier B (Indeed, Dice) and Tier C (open web) are NOT searched by this server -- search "
            "those yourself with your own tools, then hand results to ingest_jobs(source, jobs) / "
            "ingest_posting(url) / company_add(name_or_url)."
        )
    else:
        catalog_summary = "Tier A catalog unavailable."

    brief = _brief_service().get_active_brief(user_id)
    if brief:
        derived = brief.get("derived_criteria") or {}
        catalog_summary += (
            f" Active brief v{brief['version']}: role_families={derived.get('role_families') or 'any'}, "
            f"seniority={derived.get('seniority') or 'any'}, "
            f"{len(derived.get('hard_filters') or [])} hard filter(s), "
            f"{len(derived.get('research_questions') or [])} research question(s) "
            "(these need web_research on shortlisted roles, not a search filter)."
        )
    else:
        catalog_summary += " No accepted brief yet -- call brief_get() first if that matters to the plan."

    catalog_summary += f" Review set is capped at {settings.discover_max_display_results} roles."
    return {
        "enabled": True,
        "catalog_summary": catalog_summary,
        "brief_body": brief.get("body_yaml") if brief else "",
    }


@mcp.tool()
def plan_search(intent: str) -> str:
    """Render a REAL search plan for YOU to reason out and answer -- call this before discover_search, every time.

    This is the workflow's central beat (docs/northstar_agentic_discovery.md
    section 0): the user gets a chance to correct scope in one sentence
    ("drop anything not remote-first") before anything is fetched.

    This used to compute a plan mechanically in Python and then tell you, in
    a comment, to separately go read `resume_agent/prompts/library/
    search.plan.md`'s RULES yourself and improve on the mechanical result --
    a registered task nothing ever rendered. That split let the RULES
    (estimate cost honestly, make skips as visible as includes, never
    propose more than 40 roles, ask at most one clarifying question) go
    unapplied in practice: a mechanical plan cannot itself decide which
    companies to skip and why, or whether the brief is ambiguous enough to
    ask about. So this now renders the `search.plan` task directly, the same
    two-phase way `fit_prepare`/`triage_prepare` do -- its SYSTEM prompt IS
    those RULES, and its human template is filled with exactly the facts
    this server can compute for free (catalog size, active brief filters,
    caps) rather than anything invented. Answer the JSON shape it demands
    yourself, present the plan it asks you to produce (sources, skips,
    estimate, `expected_roles_for_review`, its one optional `question`) to
    the user, and wait for their approval or a one-sentence correction.

    Like `fit_prepare`/`triage_prepare`, this makes no model call and fetches
    no feeds itself -- the cost is only in the answer YOU then reason out.
    Still no `plan_search_record`: nothing here is persisted (the plan's own
    rule 6 assumption from before still holds), so once approved, call
    `discover_search(...)` yourself with the criteria you settled on.

    NOTE on a prior version of this tool: it also called `ctx.elicit` to ask
    the connected client for approval directly, when supported. That only
    worked because the old plan was fully computed synchronously inside this
    one call -- there was a finished plan to elicit approval on. Now the
    actual plan only exists after YOU answer this prompt, which happens
    between MCP calls, so there is nothing yet to elicit approval on at the
    point this tool returns; ask for approval in the ordinary conversation
    turn instead, exactly like every other `*_prepare` tool in this file
    (none of which use `ctx.elicit` either).
    """
    if not (intent or "").strip():
        return "plan_search needs an intent: say in a sentence what to search for, e.g. 'staff backend roles at fintech companies'."
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    facts = _plan_search_mechanical_facts(user_id)
    if not facts.get("enabled"):
        return facts.get("reason", "discovery is not available on this instance.")

    last_sweep = _last_sweep_at(user_id)
    prepared = _prepare_only_llm().prepare_task(
        "search.plan",
        brief_yaml=facts.get("brief_body") or "(no accepted brief yet -- reason from stated intent alone)",
        catalog_summary=facts["catalog_summary"],
        last_sweep_summary=f"last inbox change: {last_sweep}" if last_sweep else "no sighting history recorded yet",
        intent=intent.strip(),
    )
    rendered = _capped_prepared_response(prepared, 1, "This should not happen for one plan; report it. Retry with")
    if rendered.startswith("Refusing to return this:"):
        return rendered
    return rendered + (
        "\n\nAnswer the JSON shape above yourself, following its RULES exactly (never propose a plan "
        "expecting more than 40 roles; ask at most one clarifying question, and only if the brief is "
        "genuinely ambiguous). Present the resulting plan to the user and wait for approval or a "
        "correction -- there is no plan_search_record, nothing here is persisted -- then call "
        "discover_search(...) yourself with the criteria you settled on."
    )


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


# ---------------------------------------------------------------------------
# resume_save / resume_show -- the one resume fit and tailor runs use
# ---------------------------------------------------------------------------


@mcp.tool()
def resume_save(file_path: str = "", text: str = "", source: str = "") -> str:
    """Save the user's resume locally (replacing any earlier one); fit and tailor runs use it. Pass EXACTLY ONE of file_path / text.

    A user can give you their resume in three ways:
    (a) a file they upload or point to (.pdf, .docx, .txt, .md) -> pass its
        path as `file_path`;
    (b) pasted text -> pass it as `text`;
    (c) a Google Doc -> read it yourself with the user's Google Drive
        connector, pass the document text as `text`, and the doc's link as
        `source`. This server never talks to Google.
    `source` is an optional label shown by `resume_show` (a file name is used
    when you pass `file_path`).

    The saved copy does not follow the original: if the user edits their
    resume, call this again. Reply shows the character count and the first
    lines -- check them with the user (a scanned PDF or odd layout can read
    badly). Runs already started keep the text they started with.
    """
    has_file, has_text = bool((file_path or "").strip()), bool((text or "").strip())
    if has_file == has_text:
        return "Pass exactly one of file_path or text."
    try:
        if has_file:
            saved = resume_store.save_resume_from_file(file_path, source)
        else:
            saved = resume_store.save_resume(text, source)
    except resume_store.ResumeStoreError as exc:
        return f"Not saved: {exc}"
    except OSError as exc:
        return f"Not saved: could not write the resume ({type(exc).__name__})."
    lines = saved.text.split("\n")
    preview = "\n".join(line[:160] for line in lines[:15])
    more = f"\n... ({len(lines) - 15} more lines)" if len(lines) > 15 else ""
    return (
        f"Saved resume from {saved.source}: {len(saved.text)} characters, {len(lines)} lines. "
        "Fit and tailor runs started from now on use it; re-save after editing the original.\n"
        f"--- first lines ---\n{preview}{more}"
    )


@mcp.tool()
def resume_show(offset: int = 0) -> str:
    """Show the saved resume: where it came from, when, and its text (paginated by lines).

    Use it to check what fit and tailor runs will read. If nothing is saved it
    says so; see `resume_save` for the three ways a user can provide one. If
    a "more" note appears, call again with the offset it names.
    """
    try:
        saved = resume_store.load_resume()
    except OSError as exc:
        return f"Could not read the saved resume ({type(exc).__name__})."
    if saved is None:
        return _NO_RESUME
    lines = saved.text.split("\n")
    start = max(0, int(offset))
    if start >= len(lines):
        return f"offset {start} is past the end of the resume ({len(lines)} lines)."
    head = f"Saved resume: source {saved.source}; saved {saved.saved_at}; {len(saved.text)} characters, {len(lines)} lines."
    body, next_offset, has_more = paginate_text_blocks(
        lines, offset=start, max_tokens=max(1, TOKEN_CAP - 200 - estimate_tokens(head)), sep="\n"
    )
    out = f"{head}\n\n--- lines {start + 1}-{next_offset} of {len(lines)} ---\n{body}"
    if has_more:
        out += f"\n\n{len(lines) - next_offset} more line(s). Call resume_show(offset={next_offset}) to continue."
    return out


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


def _sponsorship_line(company_name: object) -> str:
    """The Labor Dept sponsorship line for `company_name`, "" when unknown. Never raises:
    a missing catalog must not fail a fit that is already recorded."""
    try:
        name = str(company_name or "").strip().casefold()
        catalog = getattr(_service().provider, "catalog", None)
        if not name or catalog is None:
            return ""
        company = next((c for c in catalog.tracked_companies if c.name.casefold() == name), None)
        return sponsorship_summary(company, catalog.sponsorship_period)
    except Exception:
        return ""


def _render_fit_recorded(role_id: int, result: dict) -> str:
    evaluation = result["evaluation"]
    text = (
        f"fit recorded for [{role_id}]: {evaluation.get('score')}/10, should_apply={evaluation.get('should_apply')}\n"
        f"matching: {', '.join(evaluation.get('matching_areas') or []) or 'none'}\n"
        f"missing: {', '.join(evaluation.get('missing_areas') or []) or 'none'}"
    )
    line = _sponsorship_line((result.get("role") or {}).get("company"))
    text = f"{text}\n{line}" if line else text
    return f"{text}\n\n{requirements.render_block(evaluation.get('requirement_report'))}"


@mcp.tool()
def fit_prepare(role_id: int) -> str:
    """Render the FIRST fit-evaluation question for YOU to answer -- part of a MULTI-TURN exchange.

    Needs a saved resume (`resume_save`); the run keeps the exact text it started
    with, so re-saving the resume mid-exchange does not change it.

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
    resume_text = _saved_resume_text()
    if not resume_text:
        return f"Cannot prepare: {_NO_RESUME}"
    try:
        result = _service().start_role_fit(user_id, role_id, resume_text=resume_text)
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
    row = resumable.get_run(run_id)
    if row and _owns_run(row, user_id) and _run_lacks_resume(row):
        return _restart_message("fit_prepare")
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
    found = {role_id: service.get_role_detail(user_id, role_id) for role_id in dict.fromkeys(role_ids)}
    try:
        evidence_by_role = compute_freshness_for_roles([role for role in found.values() if role])
    except Exception:
        evidence_by_role = {}
    blocks: list[str] = []
    for role_id in role_ids:
        role = found[role_id]
        if not role:
            blocks.append(f"[{role_id}] (not found)")
            continue

        fit = None
        if role.get("fit_score") is not None:
            fit = {"score": role.get("fit_score"), "should_apply": role.get("fit_should_apply")}

        triage = None
        if role.get("triage_verdict"):
            triage = {"verdict": role.get("triage_verdict"), "reason": role.get("triage_reason")}

        freshness_summary = (evidence_by_role.get(int(role_id)) or {}).get("summary")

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

    This is how the tracked-company universe grows: once resolved, the
    company is polled by every later `discover_search` like any other
    tracked company -- growing the catalog is a one-time cost that pays off
    on every sweep after. (A name that matches a curated entry, or a board
    already tracked, adds nothing new to a search.) Prefer passing a URL (a careers page, or a direct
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


def _no_body_refusal(
    stub: dict[str, Any],
    body_chars: int,
    *,
    body_was_fetched: bool,
    fetch_note: Optional[str] = None,
) -> str:
    """The message for a stub whose body the guardrails cannot read.

    A posting whose body is missing or near-empty has not passed the
    clearance/citizenship exclusions -- `blocking_body_matches` returned no
    blockers because there was no text to match, which is indistinguishable
    from a clean posting. Saving it would put an unfiltered row in the inbox,
    so it is refused and the session is told how to get a real body instead.

    The route out depends on what was already tried, because advice that
    cannot work is worse than none: a page this server already fetched will
    not fetch better the second time.
    """
    title = stub.get("title") or "this job"
    company = stub.get("company") or "an unknown company"
    url = str(stub.get("url") or "")
    threshold = settings.discover_min_extracted_text_chars
    careers_route = (
        f"Find the posting on the employer's own careers page and call ingest_posting on that URL, or "
        f"call company_add('{company}') and let the ATS sweep pick it up."
    )
    if body_was_fetched:
        route = (
            "The page was fetched and parsed to this little text, so fetching it again will not help -- "
            "it may render its description with JavaScript, or be a listing page rather than one posting. "
            f"{careers_route}"
        )
    elif fetch_note:
        route = f"Hydrating the body was attempted and did not help: {fetch_note}. {careers_route}"
    elif url and not is_out_of_scope_url(url):
        route = f"Call ingest_posting({url}) instead -- that fetches the page so the guardrails actually run."
    elif url:
        route = (
            f"ingest_posting cannot fetch {urlparse(url).netloc.lower()} either (it is out of scope), so use this "
            f"only as a lead: call company_add('{company}') and let the ATS sweep pick the posting up, or find the "
            "posting on the employer's own careers page and ingest_posting that URL."
        )
    else:
        route = (
            "This payload carries no posting URL at all, so there is nothing to fetch -- treat it as a lead: "
            f"call company_add('{company}')."
        )
    return (
        f"Refused to save '{title}' at {company}: no posting body to filter "
        f"({body_chars} chars, need {threshold}) -- the clearance and citizenship exclusions cannot run on it, "
        f"so it has not passed them. Not saved. {route}"
    )


def _finalize_ingested_stub(
    user_id: int,
    stub: dict,
    *,
    sighting_source: str,
    url_fallback: str = "",
    body_was_fetched: bool = False,
    fetch_note: Optional[str] = None,
) -> str:
    """Shared guardrail + persistence path for every posting-shaped stub this server ingests.

    `ingest_posting` (Tier C, one URL the session found) and `ingest_jobs`
    (Tier B, a job dict the session already pulled from the Indeed/Dice MCP)
    both normalize into the identical `ats_provider.normalize_stub` field set
    -- this is the ONE place that then runs the minimum-body floor and the
    hard body guardrails (clearance/citizenship exclusions) and writes the
    result, so a Tier B or Tier C posting can never quietly skip a check a
    Tier A (ATS sweep) posting would have been held to. Neither caller should
    reimplement any of this; if a guardrail needs to change, it changes once,
    here.

    THE ORDER MATTERS: the body floor runs BEFORE the guardrails, because the
    guardrails on near-empty text report no blockers -- which is
    indistinguishable from a clean posting, and would save the row as though
    it had been filtered. `settings.discover_min_extracted_text_chars` is the
    same threshold on every ingest path; `body_was_fetched` and `fetch_note`
    only change what the refusal advises the session to do next (see
    `_no_body_refusal`), never whether it refuses.

    `req_id` -- when the caller's stub carries one (schema.org JSON-LD for
    Tier C, a payload field for Tier B) -- is threaded into the `role_sightings`
    row (`record_role_sighting` below), the same way an ATS-swept posting's
    `req_id` is. It does NOT go on the saved role itself: `discovered_roles`
    has no `req_id` column, because a req_id varies per sighting, not per
    role -- `role_sightings` is its correct and only home.
    """
    if not stub.get("title") or not stub.get("company"):
        return (
            "Could not save: missing a job title or a company -- not saved. This usually means the "
            "payload is incomplete, or is a listing/search result rather than one specific posting."
        )

    body_chars = len((stub.get("description_text") or "").strip())
    if body_chars < settings.discover_min_extracted_text_chars:
        return _no_body_refusal(stub, body_chars, body_was_fetched=body_was_fetched, fetch_note=fetch_note)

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
    canonical_url = normalize_url(stub.get("url") or url_fallback)
    raw_text_hash = hashlib.sha256(description_text.encode("utf-8")).hexdigest() if description_text else None
    req_id = stub.get("req_id")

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
        # req_id belongs to the sighting (role_sightings.req_id below), not the
        # role: it varies per sighting, and discovered_roles has no req_id column
        # to receive it -- a key here would be silently discarded.
    }
    saved = save_or_merge_discovered_role_for_user(user_id, payload)
    try:
        record_role_sighting(saved["id"], sighting_source, body_hash=raw_text_hash, req_id=req_id)
    except Exception:
        pass  # a role the store just accepted is the product working; a sighting failure must not undo that

    return f"ingested [{saved['id']}]\n{role_line(saved)}"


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

    A page that parses to under `settings.discover_min_extracted_text_chars`
    is refused too, the same floor `ingest_jobs` applies: guardrails that had
    nothing to read have not passed anything, whichever tier the stub came
    from. That usually means the page renders its description with JavaScript,
    or is a listing page rather than one posting.

    For payloads you already have in hand from the Indeed or Dice MCP (rather
    than a URL you still need to fetch), use `ingest_jobs` instead -- same
    guardrails, same persistence path, different entry point. Note that an
    Indeed result gives you only a `to.indeed.com` redirect and no body, and
    `indeed.com` is out of scope for fetching, so this tool cannot hydrate
    one: turn an Indeed lead into a posting via the employer's own careers
    page (`company_add`, or an `ingest_posting` on that page's posting URL).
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

    return _finalize_ingested_stub(
        user_id,
        stub,
        sighting_source="session_ingest",
        url_fallback=url,
        # This stub's body IS the fetched page, so a refusal below the floor
        # must not advise fetching it again.
        body_was_fetched=True,
    )


_TIER_B_NORMALIZERS = {
    "indeed": normalize_indeed_job,
    "dice": normalize_dice_job,
}


def _tier_b_payloads(source: str, jobs: Any) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Whatever the session pasted from an Indeed/Dice MCP call, as a list of job dicts.

    The two MCPs return genuinely different things (both verified live on
    2026-09-08), so this accepts both rather than pretending one shape:

    * Dice returns JSON -- either the whole `{"data": [...], "metadata": {...}}`
      envelope or the `data` list, both accepted here.
    * Indeed returns ONE markdown string covering every result, which
      `parse_indeed_markdown` splits into per-job dicts. A list of such
      strings (one search per element) is accepted too.

    Returns `(payloads, error)`; `error` is a message for the session when the
    argument is not something either MCP produces.
    """
    if isinstance(jobs, str):
        if source == "indeed":
            return parse_indeed_markdown(jobs), None
        return [], (
            "The Dice MCP returns JSON, not text -- pass its job objects (the `data` list, or the "
            "whole response) rather than a string."
        )
    if isinstance(jobs, dict):
        # The Dice envelope, handed over whole.
        data = jobs.get("data")
        if isinstance(data, list):
            return [job for job in data if isinstance(job, dict)], None
        return [jobs], None
    if isinstance(jobs, list):
        payloads: list[dict[str, Any]] = []
        for entry in jobs:
            if isinstance(entry, dict):
                payloads.append(entry)
            elif isinstance(entry, str) and source == "indeed":
                payloads.extend(parse_indeed_markdown(entry))
        return payloads, None
    return [], f"Could not read `jobs` of type {type(jobs).__name__} -- pass the MCP result as-is."


@mcp.tool()
def ingest_jobs(source: str, jobs: Any) -> str:
    """Hand this server one or more Tier B job payloads YOU already got from the Indeed or Dice MCP.

    This server has no Indeed/Dice access of its own: Tier B is session-driven
    exactly like Tier C ingest (see `web_research`'s docstring for the same
    division of labour applied to research) -- call `search_jobs` on the
    Indeed or Dice MCP yourself, under your own subscription, then hand the
    result here as-is, plus which MCP it came from (`source`).

    WHAT TO PASS (both shapes verified against live MCP calls, 2026-09-08 --
    the two are not alike, and this tool accepts each in its own form):

    * `source="dice"`: Dice returns JSON. Pass its job objects -- the `data`
      list, or the whole `{"data": [...], "metadata": {...}}` response.
    * `source="indeed"`: Indeed returns ONE markdown string for the whole
      result set. Pass that string exactly as it came back; it is parsed here
      (`job_api_provider.parse_indeed_markdown`).

    Each payload is reshaped by `normalize_indeed_job` / `normalize_dice_job`
    into the same stub shape `ats_provider.normalize_stub` produces, then run
    through the IDENTICAL guardrail and persistence path `ingest_posting`
    uses (`_finalize_ingested_stub`): same title/company presence check, same
    minimum-body floor, same hard body guardrails (clearance/citizenship
    exclusions) the ATS sweep and `ingest_posting` enforce.

    A DICE JOB IS HYDRATED FIRST. Dice's `summary` is a ~500-character preview
    cut mid-word, not the posting body, so a clearance requirement stated
    below that truncation is invisible to the guardrails and the job would
    save looking filtered. `dice.com` is fetchable (unlike `indeed.com`), so
    this fetches `detailsPageUrl` through the same path `ingest_posting` uses
    and filters the real body. If that fetch fails, the preview is used --
    and the response SAYS so on that job's line, because a posting filtered
    on a preview has only been filtered that far.

    WHAT THIS REFUSES, AND WHY IT MATTERS FOR INDEED: a stub with no usable
    body is refused, not saved. Indeed's response has no description field of
    any kind, so an Indeed job's body is always empty -- and the body
    guardrails on empty text return no blockers, which looks exactly like
    passing. Treating that as clean would let this source bypass the
    exclusions entirely, so anything under
    `settings.discover_min_extracted_text_chars` is refused with the reason
    stated. In practice that means **every Indeed result is refused**: use
    Indeed for what it is good for -- finding out which companies are hiring
    and for what -- then `company_add(company)` so the ATS sweep covers them,
    or `ingest_posting(url)` on the employer's own posting URL.

    `source`: "indeed" or "dice". Returns one line per job (ingested, refused,
    or skipped), in the order given.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    normalized_source = (source or "").strip().lower()
    normalizer = _TIER_B_NORMALIZERS.get(normalized_source)
    if normalizer is None:
        return f"Unknown source {source!r} -- use 'indeed' or 'dice'."

    payloads, error = _tier_b_payloads(normalized_source, jobs)
    if error:
        return error
    if not payloads:
        return "No jobs given."

    sighting_source = f"session_ingest_{normalized_source}"
    lines = []
    for index, job in enumerate(payloads):
        if not isinstance(job, dict):
            lines.append(f"[{index}] skipped: not a job object")
            continue
        stub = normalizer(job)
        fetch_note: Optional[str] = None
        if normalized_source == "dice" and stub.get("title") and stub.get("company"):
            # Dice's `summary` is a truncated preview: filtering it would be
            # filtering the first paragraph. Hydrate the real body before any
            # guardrail reads it, and keep whatever reason it could not be
            # hydrated so the line below can say so. Skipped for a payload
            # with no title or company, which is refused below either way --
            # no point spending a fetch on it.
            stub, fetch_note = hydrate_stub_body(stub)
        line = _finalize_ingested_stub(
            user_id,
            stub,
            sighting_source=sighting_source,
            body_was_fetched=(normalized_source == "dice" and fetch_note is None),
            fetch_note=fetch_note,
        )
        # Only on a job that actually saved. A refusal already says what
        # stopped it (the no-body refusal carries `fetch_note` itself), and a
        # guardrail refusal needs no footnote about text it never reached.
        if fetch_note and line.startswith("ingested ["):
            line += (
                "\n    NOTE: filtered on Dice's truncated preview only, not the posting body -- "
                f"{fetch_note}. An exclusion stated further down the real posting was not checked."
            )
        lines.append(line)
    return "\n".join(lines)


_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")


def _html_to_text(html: str, max_chars: int = 4000) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", html)
    text = _TAG_RE.sub(" ", text)
    text = unescape(text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text[:max_chars]


# How close a stored evidence question has to be to the one being asked to
# count as an answer to it. Questions are matched on normalized text first
# (case, whitespace and trailing punctuation are not the question); this ratio
# catches the rephrasings of one question a session actually produces across
# sessions, and every hit prints the STORED question verbatim, so a loose
# match is visible rather than passed off as the question that was asked.
_EVIDENCE_QUESTION_MATCH_RATIO = 0.8


def _normalize_question(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower()).strip(" ?.!")


def _stored_evidence_for_question(company_name: str, question: str) -> list[dict[str, Any]]:
    """Already-recorded `company_evidence` rows that answer `question` for this company.

    `list_company_evidence` keeps rows forever and marks anything past 180 days
    `stale` rather than hiding it -- that flag is the whole point of reading
    this back: the session decides whether a two-year-old answer still counts,
    which is not a decision this server can make for it.
    """
    name = (company_name or "").strip()
    asked = _normalize_question(question)
    if not name or not asked:
        return []
    company_row = get_company(name)
    if not company_row:
        return []
    hits: list[dict[str, Any]] = []
    for row in list_company_evidence(company_row["id"]):
        stored = _normalize_question(row.get("question"))
        if not stored:
            continue
        if stored == asked or difflib.SequenceMatcher(None, stored, asked).ratio() >= _EVIDENCE_QUESTION_MATCH_RATIO:
            hits.append(row)
    return hits


def _render_stored_evidence(company_name: str, rows: list[dict[str, Any]]) -> str:
    lines = [
        f"ALREADY RECORDED for {company_name} ({len(rows)} row(s)) -- read this before researching again. "
        "A [STALE] row is older than 180 days: it is not hidden and it is not retracted, you decide "
        "whether it still answers the question."
    ]
    for row in rows:
        stale_note = " [STALE]" if row.get("stale") else ""
        lines.append(
            f"  [{row.get('kind') or 'unknown'}]{stale_note} {row.get('question')}: {row.get('answer')}\n"
            f"      source: {row.get('source_url')} | quote: {row.get('quote') or '(none)'} | "
            f"confidence: {row.get('confidence')} | captured: {row.get('captured_at')}"
        )
    return "\n".join(lines)


@mcp.tool()
def web_research(question: str, budget: int = 5, urls: Optional[list[str]] = None, company: str = "") -> str:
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

    This IS `company_research_prepare` from the plan's WP2 tool table -- there
    is no separate tool by that name; this call already does everything
    "prepare" would (renders `company.evidence` from fetched pages). Once you
    answer the JSON shape this returns, call `company_research_record(
    company=<the COMPANY: name in the prompt below, or your own name for it>,
    token=<prepare_token above>, completion=<your JSON answer>)` to persist
    the answers as `company_evidence` -- read that tool's docstring before
    answering, since it refuses any answer with no `source_url` or no
    `quote` rather than storing an uncited claim.

    WHAT YOU ALREADY KNOW COMES FIRST. Any `company_evidence`
    `company_research_record` has already stored for this company and question
    is printed at the top of EVERY response here, each row carrying its
    `[STALE]` marker (`list_company_evidence` flags anything past 180 days).
    Nothing is suppressed and nothing is decided for you: a recorded answer
    does not stop this preparing a fresh prompt from pages you supply, and a
    stale one is shown rather than ignored -- whether it still holds is your
    call, and re-asking is cheap if it does not.

    `company` names which company to look that up under (the same name you
    would pass to `company_research_record`). Without it, the name is guessed
    from the first URL's host, which only works once you are already passing
    `urls` -- so pass `company` on the first call if you want the lookup to
    happen before you go searching.
    """
    try:
        resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    budget = max(1, min(int(budget or 5), 10))

    company_guess = (company or "").strip()
    if not company_guess and urls:
        try:
            host = urlparse(urls[0]).netloc.lower()
            parts = [part for part in host.split(".") if part not in ("www",)]
            if len(parts) >= 2:
                company_guess = parts[-2]
        except Exception:
            company_guess = ""

    stored = _stored_evidence_for_question(company_guess, question)
    stored_block = f"{_render_stored_evidence(company_guess, stored)}\n\n" if stored else ""

    if not urls:
        return stored_block + (
            "This server has no web search of its own -- Tier C research is session-driven by design "
            "(docs/northstar_agentic_discovery.md section 4): the server fetches and reads pages, it "
            f"does not find them. Search the web yourself for up to {budget} pages that plausibly answer: "
            f"{question!r}. Then call web_research again with the same question, budget, and "
            "urls=[the pages you found]."
            + (
                " (If the rows above already answer it, you can stop here instead -- that is your call, "
                "not this server's.)"
                if stored
                else ""
            )
        )

    pages_blocks: list[str] = []
    failures: list[str] = []
    for url in urls[:budget]:
        try:
            html = fetch_posting_html(url)
        except PostingFetchBlocked as exc:
            failures.append(f"URL: {url}\n(fetch refused: {exc})")
            continue
        except requests.RequestException as exc:
            failures.append(f"URL: {url}\n(fetch failed: {exc})")
            continue
        pages_blocks.append(f"URL: {url}\n{_html_to_text(html)}")
    if not pages_blocks:
        return stored_block + "No page could be fetched, so there is nothing to research:\n\n" + "\n\n".join(failures)
    pages_blocks += failures

    pages_text, _, has_more = paginate_text_blocks(pages_blocks, max_tokens=TOKEN_CAP - 3000)
    prepared = _prepare_only_llm().prepare_task(
        "company.evidence",
        company=company_guess or "(unspecified -- infer from the pages)",
        questions=question,
        pages=pages_text,
    )
    rendered = _capped_prepared_response(prepared, len(urls[:budget]), "Fetch fewer pages at once, or retry with")
    if rendered.startswith("Refusing to return this:"):
        return rendered
    note = "\n\n(some fetched pages were dropped to stay under the token cap)" if has_more else ""
    # The stored rows go in front of the prompt, not instead of it: a fresh
    # prompt is still prepared, because deciding that a recorded answer
    # settles the question is the session's job.
    return stored_block + rendered + note


# ---------------------------------------------------------------------------
# company_research_record -- the missing write half of WP2's company_research
# tool pair. `web_research` above already IS company_research_prepare (see its
# own docstring): it renders `company.evidence` from fetched pages and hands
# back a `prepare_token`. Nothing previously closed the loop -- `record_company_
# evidence` (resume_agent/storage/user_store.py) existed, tested, and had
# exactly zero callers. This is the caller.
#
# What it writes is now also READ: `web_research` surfaces the stored rows for
# the company and question, staleness marker included, before preparing a
# fresh prompt -- so asking the same question twice is not a second round of
# fetching and answering from scratch.
# ---------------------------------------------------------------------------

_EVIDENCE_KINDS = ("stated", "inferred", "not_found")
# Validation source for the `kind` a company.evidence completion reports per
# rule 3 ("distinguish what the company states from what you infer").
# `company_evidence.kind` is its own column (see the CREATE TABLE in
# user_store.py) -- `record_company_evidence` takes and validates it directly,
# so no folding/unfolding happens here.


@mcp.tool()
def company_research_record(company: str, token: str, completion: str) -> str:
    """Persist YOUR answer to a `web_research` (company.evidence) prompt as citeable company_evidence.

    The write half of the tool pair the plan calls `company_research_prepare`/
    `company_research_record` -- `web_research` (above) is the prepare half;
    there is no separate `company_research_prepare` tool because `web_research`
    already does exactly that. `company` names which tracked company this
    evidence is filed under -- read it off the `COMPANY:` line in the prompt
    `web_research` handed you (or supply your own best name for it); a
    company not seen before is added the same way `company_add` does.

    Honours `company.evidence.md` rule 2 exactly: an answer without a quote
    is not an answer. Every answer in the completion must carry a non-empty
    `source_url` AND a non-empty `quote` -- an answer missing either is
    refused, and REFUSING REJECTS THE WHOLE COMPLETION (nothing from it is
    saved), the same all-or-nothing discipline `triage_record` uses for a
    verdict with no supporting quote. This is deliberately strict even for a
    `"not_found"` finding: rule 4 allows reports of absence, but rule 5 --
    never invent a fact about a company -- means even "the pages don't
    mention it" must be pinned to the specific page that was checked, not
    asserted free-floating.
    """
    try:
        resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    company_name = (company or "").strip()
    if not company_name:
        return "company_research_record needs a company name (see the COMPANY: line web_research rendered)."

    try:
        payload = accept_completion(token, completion)
    except CompletionInvalid as exc:
        return f"Not recorded: {exc}"

    answers = payload.get("answers") if isinstance(payload, dict) else None
    if not isinstance(answers, list) or not answers:
        return "Not recorded: company.evidence completion has no answers."

    parsed: list[dict[str, Any]] = []
    for entry in answers:
        if not isinstance(entry, dict):
            return "Not recorded: a company.evidence answer is not an object."
        question = str(entry.get("question") or "").strip()
        answer_text = str(entry.get("answer") or "").strip()
        kind = str(entry.get("kind") or "").strip().lower()
        source_url = str(entry.get("source_url") or "").strip()
        quote = str(entry.get("quote") or "").strip()
        if kind not in _EVIDENCE_KINDS:
            return (
                f"Not recorded: answer for {question!r} has kind {entry.get('kind')!r}, expected one of "
                f"{_EVIDENCE_KINDS}."
            )
        if not source_url or not quote:
            return (
                f"Not recorded: answer for {question!r} has no {'source_url' if not source_url else 'quote'} -- "
                "an answer without a quote is not an answer (company.evidence rule 2). Nothing from this "
                "completion was saved; re-answer with a citation or drop the question."
            )
        try:
            confidence = max(0.0, min(1.0, float(entry.get("confidence", 0.0) or 0.0)))
        except (TypeError, ValueError):
            confidence = 0.0
        parsed.append(
            {
                "question": question,
                "answer": answer_text,
                "kind": kind,
                "source_url": source_url,
                "quote": quote,
                "confidence": confidence,
            }
        )

    company_row = upsert_company(company_name, added_by="session")
    company_id = company_row["id"]

    lines = [f"{len(parsed)} answer(s) recorded as company_evidence for {company_row.get('name')}:"]
    for item in parsed:
        record_company_evidence(
            company_id,
            item["question"],
            item["answer"],
            item["source_url"],
            kind=item["kind"],
            quote=item["quote"],
            confidence=item["confidence"],
        )
        lines.append(f"  [{item['kind']}] {item['question']}: {item['answer']} (source: {item['source_url']})")
    return "\n".join(lines)


@mcp.tool()
def company_evidence_get(company: str) -> str:
    """Read back recorded `company_evidence` for one company, staleness marker included.

    `list_company_evidence` (user_store.py) already flags any row older than
    180 days as `stale` rather than dropping it -- this surfaces that flag
    explicitly on every line instead of hiding it, so a stale answer is read
    as "discount this, it may be out of date" rather than presented with the
    same confidence as a fresh one. See `company.evidence.md` rule 5 (note
    when a source is old).
    """
    try:
        resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    company_row = get_company((company or "").strip())
    if not company_row:
        return f"No tracked company named {company!r} -- call company_add or company_research_record first."

    rows = list_company_evidence(company_row["id"])
    if not rows:
        return f"No company_evidence recorded yet for {company_row.get('name')}."

    lines = [f"{len(rows)} evidence row(s) for {company_row.get('name')}:"]
    for row in rows:
        kind = row.get("kind") or "unknown"
        answer_text = row.get("answer") or ""
        stale_note = " [STALE]" if row.get("stale") else ""
        lines.append(
            f"  [{kind}]{stale_note} {row.get('question')}: {answer_text}\n"
            f"      source: {row.get('source_url')} | quote: {row.get('quote') or '(none)'} | "
            f"confidence: {row.get('confidence')} | captured: {row.get('captured_at')}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Handoff: open_in_app, tailor_start, tailor_record, tailor_status, tailor_dry_run (WP7)
# ---------------------------------------------------------------------------
#
# The whole tailoring workflow finishes in chat: `tailor_start`/`tailor_record`
# produce a draft and `tailor_draft` shows it; once the user approves it,
# `tailor_export` hands it over as a file. Nothing here touches Google. The web
# page `/tailor/run/{run_id}` shows nothing but the run's status, so it is not
# a review surface and nothing here points at it as one. `open_in_app` and
# `tailor_status`'s fields mirror `GET /api/discover/tailor-runs/{run_id}` in
# api/routers/discover.py -- same ownership convention (`_owns_pipeline_run`
# there, `_owns_run` here: an unowned or unknown run both look like "not
# found", never a permission error). `tailor_start`/`tailor_record` are
# `fit_prepare`/`fit_record`'s shape exactly, driving
# `resume_agent.pipelines.resumable.start_tailor`/`resume` directly, over the
# saved resume text (`resume_save`) carried on the run's own request.
# `tailor_dry_run` drives the SAME machinery over a smaller step list
# (`resumable.TAILOR_PREVIEW_STEPS`) -- see its docstring.


_PIPELINE_STEP_BUILDERS = {
    "evaluate_fit": build_fit_pipeline,
    "tailor_resume": resumable.build_session_tailor_pipeline,
}


def _pipeline_step_names(pipeline_name: str) -> list[str]:
    """All step names for a resumable pipeline, in order -- for computing "current step".

    `"tailor_preview"` (`tailor_dry_run`'s pipeline) is not a real pipeline
    builder -- it is `resumable.TAILOR_PREVIEW_STEPS`, the fixed subset
    `resumable._build_tailor_preview_pipeline` runs -- so it is handled
    directly rather than through `_PIPELINE_STEP_BUILDERS`, which otherwise
    mirrors `api/routers/discover.py`'s identically-named helper (same
    builder map for the two real pipelines, same fallback to an empty list
    for an unrecognised name) so the MCP and HTTP views of a `pipeline_runs`
    row agree on what "current step" means.
    """
    if pipeline_name == "tailor_preview":
        return list(resumable.TAILOR_PREVIEW_STEPS)
    builder = _PIPELINE_STEP_BUILDERS.get(pipeline_name)
    if builder is None:
        return []
    return [step.name for step in builder().steps]


def _owns_run(row: dict, user_id: int) -> bool:
    """Whether `user_id` owns this `pipeline_runs` row -- the MCP-side `_owns_pipeline_run`.

    Identical rule to `api/routers/discover.py::_owns_pipeline_run`: a run
    with no `user_id` on it belongs to nobody and is therefore never
    resolvable here, exactly like a run owned by someone else -- both read as
    "not found", never as a permission error, so this can't be used to
    distinguish "not yours" from "does not exist" any more than the HTTP
    endpoint can.
    """
    owner = row.get("user_id")
    if owner is None:
        return False
    try:
        return int(owner) == int(user_id)
    except (TypeError, ValueError):
        return False


def _deep_link(path: str) -> str:
    """A URL into the web app, built from the configured frontend base URL.

    `settings.frontend_url` (`FRONTEND_URL` env var, `resume_agent/config.py`)
    is the same setting the rest of the backend already treats as the app's
    origin -- WP7 introduces no new config for this. Pasting the result opens
    `path` signed in, exactly as any other link into the already-authenticated
    web app does; this function's only job is not hand-rolling string
    concatenation at several call sites with several different chances of a
    double slash.
    """
    return f"{str(settings.frontend_url or '').rstrip('/')}{path}"


def _render_tailor_suspended(pipeline_name: str, suspended: resumable.Suspended) -> str:
    """A `resumable.Suspended` tailor(-preview) run, rendered like `_render_fit_suspended` but for `tailor_record`.

    Shared by `tailor_start`, `tailor_dry_run` and `tailor_record` -- all
    three can hand back a further question, and all three must say the same
    thing when they do: which task_id it is, the `run_id` every subsequent
    call must repeat back unchanged, and how to continue. `pipeline_name`
    (`"tailor_resume"` or `"tailor_preview"`) decides the wording of what
    happens once the run finishes: a preview renders its diff, a real run is
    read with `tailor_draft`.
    """
    rendered = _capped_prepared_response(
        suspended.prepared_task, 1, "This should not happen for one role; report it. Retry with"
    )
    if rendered.startswith("Refusing to return this:"):
        return rendered

    is_preview = pipeline_name == "tailor_preview"
    tail = [f"\n\nrun_id: {suspended.run_id}"]
    tail.append(
        f"Answer the JSON shape above yourself, then call tailor_record(run_id={suspended.run_id!r}, "
        f"token=<prepare_token above>, completion=<your JSON answer>) to continue -- this may hand back "
        "ANOTHER question (a different task_id) before the run is done; keep answering and calling "
        "tailor_record with the same run_id until it reports finished."
    )
    if is_preview:
        tail.append(
            "This is a dry-run preview: it writes nothing, and once finished tailor_record renders the "
            "proposed diff as text directly."
        )
    else:
        tail.append(
            "Once it reports finished, call tailor_draft(run_id) to show the draft to the user; "
            "once approved, export it with tailor_export."
        )
    return rendered + "\n".join(tail)


def _render_tailor_preview_diff(role_id: Optional[int], context: Any) -> str:
    """The Finished result of a `tailor_dry_run` run: a unified diff of the proposed rewrite, capped and paginated.

    Built with `difflib.unified_diff` -- the exact mechanism
    `resume_agent/utils/diff.py::generate_diff_markdown` uses for the real,
    approved-draft diff -- but that function also writes the result to
    `change_logs/` on disk, which a dry run that "writes nothing" cannot do.
    So this reimplements only the diff-computation call, not the file write,
    rather than reusing that function directly.

    ASSUMPTION, per the plan's rule 6: `tailor_record`/`tailor_status` take no
    `offset` parameter (mirroring `fit_record`'s own signature exactly was
    the point of splitting them out), so an oversized diff has no pagination
    continuation to offer here the way `compare_roles`/`discover_list` do.
    Rather than silently truncate, this caps the diff at the token budget and
    says so plainly, pointing at `tailor_start` for the full draft -- honest
    about the limit even without a retry knob, which is strictly better than
    truncating without saying so.
    """
    original = context.original_resume_text or context.resume_text or ""
    tailored = context.tailored_resume or ""
    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            tailored.splitlines(),
            fromfile="original resume",
            tofile="proposed tailored resume",
            lineterm="",
        )
    )

    label = f"role {role_id}" if role_id is not None else "this run"
    header = (
        f"Proposed changes for {label} -- a real tailoring pass, but nothing was written or published. "
        "Call tailor_start for a reviewable, persisted draft if this looks worth pursuing."
    )
    if not diff_lines:
        return header + "\n\nNo differences -- tailoring produced a draft identical to the original resume."

    body, next_offset, has_more = paginate_text_blocks(
        diff_lines, max_tokens=max(1, TOKEN_CAP - 300), sep="\n"
    )
    rendered = f"{header}\n\n{body}"
    if has_more:
        rendered += (
            f"\n\n... diff truncated at the ~{TOKEN_CAP}-token cap ({len(diff_lines) - next_offset} more diff "
            "lines not shown) -- this preview has no further pages; call tailor_start for the full draft."
        )
    return rendered


def _role_id_from_run_row(row: dict) -> Optional[int]:
    """Best-effort `discovered_role_id` out of a stored run's request, for display only.

    `context.request.discovered_role_id` round-trips through
    `context_serialization.request_to_dict` (`dataclasses.asdict`) like any
    other plain field, so it is sitting right there in the stored row -- this
    just reaches for it defensively (a malformed or pre-WP7 row should never
    crash a status/record call over a label).
    """
    try:
        return ((row.get("context") or {}).get("request") or {}).get("discovered_role_id")
    except AttributeError:
        return None


@mcp.tool()
def open_in_app(role_id: Optional[int] = None, run_id: Optional[str] = None, view: str = "role") -> str:
    """Build a deep link into the web app. Not where a tailor draft is reviewed -- use tailor_draft.

    Two views, chosen by `view`: "role" (the default) needs `role_id` and
    returns `/discover/role/{id}` -- the same posting `discover_role` renders
    as text, but as the page the browser already knows how to open, signed
    in. "tailor" needs `run_id` (from `tailor_start`/`tailor_record`) and
    returns `/tailor/run/{run_id}`, a page that shows only the run's status
    ("completed" and nothing else) -- it cannot show or publish the draft.
    Read the draft with `tailor_draft(run_id)`. There is no link for a `tailor_dry_run` preview run.

    Both are checked against the CURRENT user before a link is handed back --
    a `role_id` that does not exist, or belongs to someone else, refuses
    rather than returning a link that would either 404 or leak another
    account's data; a link to a role or a run genuinely is worse than an
    error when it points at the wrong thing. `run_id` is checked the exact
    way `GET /api/discover/tailor-runs/{run_id}` checks it: unowned or
    unknown both come back as "no such run", never a permission error, so
    this cannot be used to tell the two apart.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    normalized_view = (view or "role").strip().lower()

    if normalized_view == "role":
        if role_id is None:
            return "open_in_app(view='role') needs role_id."
        role = _service().get_role_detail(user_id, role_id)
        if not role:
            return f"No role {role_id} -- refusing to build a link to a role that does not exist or is not yours."
        return _deep_link(f"/discover/role/{role_id}")

    if normalized_view == "tailor":
        if not run_id:
            return "open_in_app(view='tailor') needs run_id."
        row = resumable.get_run(run_id)
        if not row or not _owns_run(row, user_id):
            return f"No tailor run {run_id!r} -- refusing to build a link to a run that does not exist or is not yours."
        return _deep_link(f"/tailor/run/{run_id}")

    return f"Unknown view {view!r} -- use 'role' or 'tailor'."


@mcp.tool()
def tailor_start(role_id: int) -> str:
    """Begin tailoring a discovered role -- a MULTI-TURN exchange, same shape as fit_prepare/fit_record.

    Prefer `tailor_dry_run` first when you only want to know whether tailoring
    is worth it: that one also runs a real tailoring pass and is also
    multi-turn, but writes nothing (no strategy brief, no persisted draft) and
    shows the change as a diff instead of a draft you can export. Call THIS once
    you want an actual reviewable, persisted draft.

    Drives the tailor pipeline (`resume_agent.pipelines.resumable.start_tailor`)
    through the identical resumable spine `fit_prepare`/`fit_record` use, so
    with no API key configured on this backend, EVERY model call in that
    pipeline -- resume.parse, jd.analyze, fit.evaluate, the strategy brief,
    and the tailoring rewrite itself -- gets answered by you, not a provider.
    This first call returns the `run_id` and the FIRST question, rendered
    exactly like `fit_prepare` renders one.
    Read the "task:" line to see which task_id it actually is (usually
    `resume.parse` or `jd.analyze` first, not the tailoring task itself),
    answer it yourself, then call `tailor_record(run_id=<above>,
    token=<prepare_token above>, completion=<your JSON answer>)` to continue.
    Expect to be asked more than once before the run reports finished; use
    `tailor_status(run_id)` any time in between for a read-only progress
    check that does not consume a completion.

    When the run finishes, call `tailor_draft(run_id)`, show the draft to the
    user, and once approved, export it with `tailor_export`.

    Needs a saved resume (`resume_save`). The text is copied into the run when
    it starts, so re-saving mid-run does not change this run.

    This writes a run row (and, if enabled, a strategy brief), unlike
    `tailor_dry_run`. It never writes to Google or anywhere else outside the
    local database.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    role = _service().get_role_detail(user_id, role_id)
    if not role:
        return f"No role {role_id}."
    if role.get("inbox_state") == "dismissed":
        return "Restore this role before tailoring for it."

    jd_text = (role.get("raw_text") or "").strip()
    if not jd_text:
        return "This role has no stored job description text to tailor against. Open the posting instead."

    resume_text = _saved_resume_text()
    if not resume_text:
        return f"Cannot start: {_NO_RESUME}"
    request = TailorRequest(
        jd_text=jd_text,
        company=role.get("company") or "",
        job_title=role.get("job_title") or "",
        job_url=role.get("apply_url") or role.get("canonical_url"),
        resume_text=resume_text,
        local_user_id=user_id,
        discovered_role_id=role_id,
    )
    try:
        services = PipelineServices(llm_service=_prepare_only_llm())
        result = resumable.start_tailor(request, services, user_id=user_id)
    except ResumeUnavailable as exc:
        return f"Cannot start: {exc}"

    try:
        mark_discovered_role_opened_in_tailor_for_user(user_id, role_id)
    except Exception:
        pass  # a run that already started is the product working; a bookkeeping miss must not undo that

    if isinstance(result, resumable.Suspended):
        return _render_tailor_suspended("tailor_resume", result)
    # The rare short-circuit (see fit_prepare's identical case): every model
    # call this run needed was already answered on an empty tape's own cache,
    # so it finished without ever asking a question. Nothing further to
    # persist here -- build_tailor_pipeline's only write (build_strategy) has
    # already happened inside resumable.start_tailor by the time we get here.
    return (
        f"tailor run {result.run_id} finished immediately (cached agent output) -- call "
        f"tailor_draft(run_id={result.run_id!r}) to read the draft."
    )


@mcp.tool()
def tailor_record(run_id: str, token: str, completion: str) -> str:
    """Persist your answer to ONE question of a `tailor_start`/`tailor_dry_run` multi-turn exchange.

    The `tailor_start`/`tailor_dry_run` equivalent of `fit_record` -- same
    shape, same contract: `run_id` must be the one the last response for this
    run returned, `token` must match the specific question you are answering
    right now (whatever task_id that response's "task:" line named), and a
    mismatch of either is rejected rather than guessed at. If the run is not
    finished yet, this returns ANOTHER question in the exact same shape
    `tailor_start`/`tailor_dry_run` use (same `run_id`) -- keep answering and
    calling this again until the response instead reports the run finished.

    What "finished" means depends on which tool started the run: a
    `tailor_start` run points you at `tailor_draft(run_id)` to read the draft
    (then `tailor_export` once the user approves); a `tailor_dry_run` run
    instead renders the proposed diff as text right here, since a preview
    has nothing to publish.

    A run belonging to another user is treated exactly like an unknown
    run_id (not found, never a permission error) -- the same convention
    `_owns_pipeline_run` establishes for `GET /api/discover/tailor-runs/
    {run_id}` in api/routers/discover.py; this is checked BEFORE the
    completion is ever applied, so a mismatched user can never advance
    someone else's run even with a stolen token.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    row = resumable.get_run(run_id)
    if not row or not _owns_run(row, user_id):
        return f"No tailor run {run_id!r}."

    pipeline_name = row.get("pipeline") or ""
    if _run_lacks_resume(row):
        return _restart_message("tailor_dry_run" if pipeline_name == "tailor_preview" else "tailor_start")
    try:
        services = PipelineServices(llm_service=_prepare_only_llm())
        result = resumable.resume(run_id, token, completion, services)
    except (resumable.RunNotFound, resumable.WrongRun, ValueError) as exc:
        return f"Not recorded: {exc}"
    except CompletionInvalid as exc:
        return f"Not recorded: {exc}"
    except ResumeUnavailable as exc:
        return f"Not recorded: {exc}"

    if isinstance(result, resumable.Suspended):
        return _render_tailor_suspended(pipeline_name, result)

    if pipeline_name == "tailor_preview":
        return _render_tailor_preview_diff(_role_id_from_run_row(row), result.context)

    return (
        f"tailor run {run_id} finished -- call tailor_draft(run_id={run_id!r}) to read the draft, show it to "
        "the user, and once approved, export it with tailor_export."
    )


@mcp.tool()
def tailor_status(run_id: str) -> str:
    """Read-only progress check on a `tailor_start`/`tailor_dry_run` run. Never advances it and never costs a completion.

    Reports the pipeline (`tailor_resume` for a real draft, `tailor_preview`
    for a `tailor_dry_run` preview), status, which step is currently in
    flight (the first one not yet completed -- the same computation
    `GET /api/discover/tailor-runs/{run_id}` uses for the web app's view of
    this row), and whether a completion is awaited. It never returns the
    stored resume/JD text or a prompt, and it never calls `resumable.resume`
    -- to actually answer a pending question, use `tailor_record` instead.

    A run belonging to another user is treated exactly like an unknown
    run_id (not found, never a permission error) -- the same convention
    `_owns_pipeline_run` establishes for `GET /api/discover/tailor-runs/
    {run_id}` in api/routers/discover.py.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    row = resumable.get_run(run_id)
    if not row or not _owns_run(row, user_id):
        return f"No tailor run {run_id!r}."

    completed_steps = list(row.get("completed_steps") or [])
    pipeline_name = row.get("pipeline") or ""
    step_names = _pipeline_step_names(pipeline_name)
    current_step = next((name for name in step_names if name not in completed_steps), None)
    pending_task = row.get("pending_task") or {}
    lines = [
        f"run_id: {run_id}",
        f"pipeline: {pipeline_name}",
        f"status: {row.get('status')}",
        f"awaiting_completion: {row.get('status') == 'awaiting_completion'}",
        f"current_step: {current_step or '(none -- finished or failed)'}",
    ]
    if pending_task.get("task_id"):
        lines.append(f"pending_task_id: {pending_task.get('task_id')}")
    if row.get("error"):
        lines.append(f"error: {row.get('error')}")
    if pipeline_name != "tailor_preview" and row.get("status") == "completed":
        lines.append(f"next: tailor_draft(run_id={run_id!r})")
    return "\n".join(lines)


@mcp.tool()
def tailor_dry_run(role_id: int) -> str:
    """Preview what tailoring would change, as a diff -- a real rewrite, but writes nothing. Check before tailor_start.

    MULTI-TURN, same shape as `tailor_start`/`fit_prepare`/`fit_record` -- NOT
    free. Drives the same resumable spine, restricted to
    `resumable.TAILOR_PREVIEW_STEPS` (load the resume, parse it, analyze the
    JD, judge fit, then actually rewrite the resume) -- so with no API key
    configured on this backend, you will be asked for `resume.parse`,
    `jd.analyze`, `fit.evaluate`, and the tailoring rewrite itself, same as
    `tailor_start`. Answer each with `tailor_record(run_id=<above>,
    token=<prepare_token above>, completion=<your JSON answer>)`; once
    finished, `tailor_record` renders the proposed change as a unified diff
    against the original resume, capped and paginated, right there in its
    response -- a preview run has nothing to export.

    ASSUMPTION, written down per the plan's rule 6
    (docs/northstar_implementation_plan.md, "Rules of engagement" #6):
    `resumable.TAILOR_PREVIEW_STEPS` deliberately excludes `build_strategy`
    -- a REQUIRED, non-optional step of the full tailor pipeline that
    unconditionally persists a strategy brief the moment a run reaches it,
    and not one of `tailor_resume`'s own declared dependencies -- and also
    excludes `humanize`/`score_ats`/`validate`/`enforce_grounding`/
    `build_review`, since nothing about "is this worth tailoring" needs a
    scored, humanized, re-validated draft. See `resumable.py`'s comment on
    `TAILOR_PREVIEW_STEPS` for the full reasoning. What is left still makes a
    real `ResumeTailorAgent.tailor()` call -- this is not free, and it is not
    a summary of a previously recorded verdict; it is a genuine tailoring
    pass whose result is shown and then discarded.

    Call `tailor_start` for an actual persisted draft once this preview says
    it's worth it; that one is read with `tailor_draft` and, once the user
    approves, exported with `tailor_export`.

    Needs a saved resume (`resume_save`).
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"

    role = _service().get_role_detail(user_id, role_id)
    if not role:
        return f"No role {role_id}."
    if role.get("inbox_state") == "dismissed":
        return "Restore this role before previewing a tailor for it."

    jd_text = (role.get("raw_text") or "").strip()
    if not jd_text:
        return "This role has no stored job description text to tailor against. Open the posting instead."

    resume_text = _saved_resume_text()
    if not resume_text:
        return f"Cannot start: {_NO_RESUME}"
    request = TailorRequest(
        jd_text=jd_text,
        company=role.get("company") or "",
        job_title=role.get("job_title") or "",
        job_url=role.get("apply_url") or role.get("canonical_url"),
        resume_text=resume_text,
        local_user_id=user_id,
        discovered_role_id=role_id,
    )
    try:
        services = PipelineServices(llm_service=_prepare_only_llm())
        result = resumable.start_tailor_preview(request, services, user_id=user_id)
    except ResumeUnavailable as exc:
        return f"Cannot start: {exc}"

    if isinstance(result, resumable.Suspended):
        return _render_tailor_suspended("tailor_preview", result)
    # Rare short-circuit, as with fit_prepare/tailor_start: every call this
    # run needed was already on an empty tape's own cache. Nothing was
    # written along the way -- TAILOR_PREVIEW_STEPS has no persisting step --
    # so rendering the diff directly here is exactly as safe as doing it from
    # tailor_record.
    return _render_tailor_preview_diff(role_id, result.context)


def _draft_id(tailored_text: str) -> str:
    """Short fingerprint of the exact draft text. `tailor_export` demands it back, which proves the caller read THIS draft."""
    return hashlib.sha256((tailored_text or "").encode("utf-8")).hexdigest()[:12]


def _completed_tailor_run(run_id: str, user_id: int, tool: str):
    """`(refusal, row, context)` for a finished, owned `tailor_start` run; the context is rehydrated through `tailor_context_from_dict`.

    Unknown and unowned runs give the same "No tailor run" reply as the other
    tailor tools. The services are prepare-only: nothing here
    can call a model.
    """
    row = resumable.get_run(run_id)
    if not row or not _owns_run(row, user_id):
        return f"No tailor run {run_id!r}.", None, None
    pipeline_name = row.get("pipeline") or ""
    if pipeline_name == "tailor_preview":
        return (
            f"Run {run_id} is a tailor_dry_run preview: it produced a diff, not a draft, and there is "
            f"nothing to {tool}. Call tailor_start for a real draft."
        ), None, None
    if pipeline_name != "tailor_resume":
        return f"Run {run_id} is a {pipeline_name or 'unknown'} run, not a tailor run.", None, None
    if row.get("status") != "completed":
        return (
            f"Run {run_id} is not finished (status: {row.get('status')}). Finish it with tailor_record "
            f"first; check tailor_status({run_id!r})."
        ), None, None
    services = PipelineServices(llm_service=_prepare_only_llm())
    context = tailor_context_from_dict(row.get("context") or {}, services=services)
    if not (context.tailored_resume or "").strip():
        return f"Run {run_id} finished but holds no tailored resume text.", None, None
    return None, row, context


def _render_validation(context: Any) -> list[str]:
    validation = context.validation
    if validation is None:
        return ["validation: none recorded"]
    issues = list(validation.issues or [])
    lines = [f"validation: quality {validation.quality_score}/100, {'valid' if validation.is_valid else 'NOT valid (has errors)'}"]
    for severity, label in (("error", "ERROR"), ("warning", "warning")):
        for issue in [i for i in issues if i.severity == severity][:20]:
            hint = f" -- suggestion: {issue.suggestion}" if issue.suggestion else ""
            lines.append(f"  {label} [{issue.category}] {issue.message}{hint}")
    infos = [i for i in issues if i.severity == "info"]
    if infos:
        lines.append(f"  ({len(infos)} info note(s) not listed)")
    flagged = list((validation.metric_provenance or {}).get("flagged") or [])
    if flagged:
        lines.append(
            "  UNVERIFIED NUMBERS still in the draft after the grounding pass (not traceable to the source "
            f"resume): {', '.join(str(f) for f in flagged)}. Tell the user."
        )
    else:
        lines.append("  grounding: no unverified numbers remain. (What the grounding pass removed is not recorded.)")
    return lines


def _requirement_block(context: Any) -> str:
    """Requirement check, recruiter search and the draft's additions, all computed by code from the stored run.

    The must-have verdicts stay based on the ORIGINAL resume (they were recorded
    at fit time); only the search and the additions are recomputed on the draft.
    """
    report = getattr(context.evaluation, "requirement_report", None)
    if not report:
        return requirements.render_block(None)
    jd = context.analyzed_jd
    draft = context.tailored_resume or ""
    title = (context.request.job_title or getattr(jd, "job_title", "") or "").strip()
    search = requirements.recruiter_search(draft, getattr(jd, "must_haves", None) or [], title)
    flagged = list((getattr(context.validation, "metric_provenance", None) or {}).get("flagged") or [])
    new = requirements.new_in_draft(
        context.original_resume_text or context.resume_text or "",
        draft,
        list(getattr(context.profile_context, "confirmed_skills", None) or []),
        flagged,
    )
    return requirements.render_block(report, search, new)


@mcp.tool()
def tailor_draft(run_id: str, offset: int = 0) -> str:
    """Read the finished tailored resume of a `tailor_start` run, in chat. Read-only: writes nothing, calls no model.

    Shows role/company, a code-written requirement check (must-haves, recruiter
    search, what the draft adds that is not in the resume; show it unchanged),
    the validation issues and warnings (plus any unverified numbers the
    grounding pass left in), then the FULL tailored resume text, paginated under the response cap by lines.
    If a "more" note appears, call again with the offset it names until you
    have shown the whole draft -- every page is reachable. Also returns the
    `draft_id` that `tailor_export` requires.

    SHOW THE DRAFT (and any issues) TO THE USER. Once they approve this draft,
    export it with `tailor_export`.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    refusal, row, context = _completed_tailor_run(run_id, user_id, "read")
    if refusal:
        return refusal

    text = context.tailored_resume
    lines = text.split("\n")
    start = max(0, int(offset))
    if start >= len(lines):
        return f"offset {start} is past the end of the draft ({len(lines)} lines)."
    draft_id = _draft_id(text)
    request = context.request
    head = [
        f"Tailored draft for {request.job_title or 'the role'} at {request.company or 'the company'} "
        f"(run_id: {run_id}, draft_id: {draft_id})"
    ]
    if start == 0:
        head.append(_requirement_block(context))
        head.extend(_render_validation(context))
    head_text = "\n".join(head)

    body, next_offset, has_more = paginate_text_blocks(
        lines, offset=start, max_tokens=max(1, TOKEN_CAP - _DRAFT_OVERHEAD_TOKENS - estimate_tokens(head_text)), sep="\n"
    )
    out = f"{head_text}\n\n--- draft (lines {start + 1}-{next_offset} of {len(lines)}) ---\n{body}\n--- end of page ---"
    if has_more:
        out += (
            f"\n\n{len(lines) - next_offset} more line(s). Call tailor_draft({run_id!r}, offset={next_offset}) "
            "to continue, and show the user the whole draft."
        )
    else:
        out += (
            "\n\nShow this draft to the user. Once they approve it, ask whether they want docx, pdf or both, "
            f"then export it with tailor_export(run_id={run_id!r}, draft_id={draft_id!r}, formats='docx,pdf')."
        )
    return out


_DRAFT_OVERHEAD_TOKENS = 600  # the paging note and instructions appended after the page


_EXPORT_FORMATS = ("docx", "pdf")


def _export_dir():
    from pathlib import Path

    override = os.environ.get("NORTHSTAR_EXPORT_DIR", "").strip()
    return Path(override).expanduser() if override else PROJECT_ROOT / "exports"


@mcp.tool()
def tailor_export(run_id: str, draft_id: str, formats: str = "docx,pdf", mark_applied: bool = False) -> str:
    """Write an approved tailored draft to local .docx and/or .pdf files. Only after the user explicitly approved THIS draft in chat.

    Call only after `tailor_draft(run_id)` was shown to the user and they
    approved it. ASK which format(s) they want -- docx, pdf or both -- and pass
    them comma-separated in `formats`. `draft_id` is the fingerprint
    `tailor_draft` printed; a mismatch is refused, which is how this proves the
    draft was read. No model is called and nothing is sent anywhere: files go
    to the `exports/` folder of this project (or `NORTHSTAR_EXPORT_DIR`),
    never overwriting an earlier export.

    `mark_applied` (default False) additionally records the role as "applied"
    in the application tracker -- exporting is NOT applying, so pass True only
    if the user says they applied. A role already recorded is just reported.

    The reply lists the absolute file paths. Give them to the user. Then OFFER,
    do not do: saving them to Google Drive. Only if the user says yes, upload
    with the user's own Google Drive connector if one is connected (the DOCX can
    become an editable Google Doc; the PDF stays a PDF); if there is none, say
    they can connect one in Claude. This server never talks to Google. Never
    upload unasked.
    """
    try:
        user_id = resolve_user_id()
    except UserResolutionError as exc:
        return f"User not resolved: {exc}"
    refusal, row, context = _completed_tailor_run(run_id, user_id, "export")
    if refusal:
        return refusal

    if (draft_id or "").strip().lower() != _draft_id(context.tailored_resume):
        return (
            f"Refusing to export: draft_id {draft_id!r} does not match this run's draft. Call "
            f"tailor_draft({run_id!r}), show the user the draft, and use the draft_id it prints."
        )
    wanted = [f.strip().lower() for f in str(formats or "").split(",") if f.strip()]
    if not wanted or any(f not in _EXPORT_FORMATS for f in wanted) or len(set(wanted)) != len(wanted):
        return f"formats must be docx, pdf or docx,pdf (got {formats!r}). Ask the user which they want."

    request = context.request
    base_name = " - ".join(p for p in ((request.company or "").strip(), (request.job_title or "").strip()) if p) or "Tailored resume"
    try:
        from ..storage.resume_export import ResumeExportError, export_resume

        paths = export_resume(context.tailored_resume, _export_dir(), base_name, formats=tuple(wanted))
    except ResumeExportError as exc:
        return f"Not exported: {exc}"
    except OSError as exc:
        return f"Not exported: could not write the files ({type(exc).__name__})."

    lines = ["Exported:"] + [f"  {p.resolve()}" for p in paths]
    if mark_applied:
        lines.append(_record_applied(run_id, context))
    else:
        lines.append("Not marked as applied (exporting is not applying).")
    lines.append(
        "Give these files to the user. Then OFFER (do not do) saving them to Google Drive: only if they say yes, "
        "upload with their own Google Drive connector if connected (DOCX can become an editable Google Doc, PDF "
        "stays PDF); if none is connected, tell them they can connect one in Claude. Never upload unasked."
    )
    return "\n".join(lines)


def _record_applied(run_id: str, context: Any) -> str:
    """Record the run's role as applied in the application tracker; one line saying what happened. Never raises.

    The `track_application` step of the publish pipeline, run alone: no
    Google, no model. Idempotent -- a run that already has an application
    reports it instead of recording another. For `tailor_export(mark_applied=True)`.
    """
    if context.application_id:
        return f"Application #{context.application_id} is already recorded."
    context.request.track_application = True
    try:
        records = {r.name: r for r in build_publish_pipeline().run(context, only=["track_application"]).steps}
    except Exception as exc:  # bookkeeping: the caller's own work is already done
        return f"NOT recorded as applied: {exc}"
    if not context.application_id:
        track = records.get("track_application")
        return f"NOT recorded as applied: {(track.error if track else None) or 'the tracker step did not run'}."
    try:
        user_store.update_pipeline_run(run_id, context=tailor_context_to_dict(context))
    except Exception as exc:
        return f"Recorded as applied (application #{context.application_id}), but could not be saved to the run ({exc})."
    return f"Recorded as applied (application #{context.application_id})."


def _move_console_logging_to_stderr() -> None:
    """stdout is the MCP stdio transport: a log line printed there corrupts the stream.

    `utils/logger.py` logs to stdout (right for the CLI and web app), so when
    running as an MCP server, point every stdout handler at stderr instead --
    Claude Code keeps stderr as the server's log.
    """
    import logging
    import sys

    loggers = [logging.getLogger()] + [
        lg for lg in logging.Logger.manager.loggerDict.values() if isinstance(lg, logging.Logger)
    ]
    for lg in loggers:
        for handler in lg.handlers:
            if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is sys.stdout:
                handler.setStream(sys.stderr)


def main() -> None:
    _move_console_logging_to_stderr()
    mcp.run()


if __name__ == "__main__":
    main()
