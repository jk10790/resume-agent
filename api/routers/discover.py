from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from .auth import get_local_user
from .google_drive import get_google_services_from_request
from resume_agent.config import settings
from resume_agent.services.discover_roles_service import (
    DiscoverConfigError,
    DiscoverRolesService,
    DiscoverSearchCriteria,
)
from resume_agent.llm.pipeline import PipelineError
from resume_agent.pipelines.definitions import build_fit_pipeline, build_tailor_pipeline
from resume_agent.pipelines.resumable import get_run as get_pipeline_run_status
from resume_agent.services.resume_source import ResumeUnavailable
from resume_agent.services.llm_service import LLMService
from resume_agent.storage.user_store import get_user_by_id
from resume_agent.utils.google_ids import extract_google_doc_id


router = APIRouter(prefix="/api/discover", tags=["discover"])

# Same mapping the /api/evaluate-fit endpoint uses, so both fit surfaces answer
# an unreadable resume or a signed-out session identically.
FIT_ERROR_STATUS = {
    "no_google_session": 401,
    "no_resume_configured": 400,
    "resume_forbidden": 403,
    "no_jd_text": 400,
    "resume_unreadable": 500,
    "failed": 500,
}


class DiscoverSearchRequest(BaseModel):
    search_intent: str = ""
    role_families: list[str] = Field(default_factory=list)
    seniority: str = "any"
    remote_modes: list[str] = Field(default_factory=list)
    include_locations: list[str] = Field(default_factory=list)
    exclude_locations: list[str] = Field(default_factory=list)
    must_have_keywords: list[str] = Field(default_factory=list)
    avoid_keywords: list[str] = Field(default_factory=list)
    company_tags: list[str] = Field(default_factory=list)
    prefer_visa_sponsorship: bool = False
    page_size: int = 20
    refresh: bool = False


class DiscoverShortlistRequest(BaseModel):
    comment: Optional[str] = None


class DiscoverEvaluateFitRequest(BaseModel):
    resume_doc_id: Optional[str] = None


class DiscoverDismissRequest(BaseModel):
    reasons: list[str] = Field(default_factory=list)
    comment: Optional[str] = None


class DiscoverySavedSearchRequest(BaseModel):
    name: str
    criteria: dict = Field(default_factory=dict)
    is_default: bool = False


class DiscoveryPreferencesRequest(BaseModel):
    defaults: dict = Field(default_factory=dict)


class DiscoverySuggestionActionRequest(BaseModel):
    action: str
    payload: dict = Field(default_factory=dict)


def _service() -> DiscoverRolesService:
    llm_service = None
    if settings.discover_llm_enrichment_provider != "none":
        llm_service = LLMService(
            provider_type=settings.discover_llm_enrichment_provider,
            model_name=settings.discover_llm_enrichment_model,
        )
    return DiscoverRolesService(llm_service=llm_service)


@router.get("/status")
async def discover_status():
    return _service().get_status()


@router.get("/preferences")
async def discover_preferences(request: Request):
    local_user = get_local_user(request)
    return _service().get_preferences(local_user["id"])


@router.post("/preferences")
async def save_discover_preferences(payload: DiscoveryPreferencesRequest, request: Request):
    local_user = get_local_user(request)
    return _service().save_preferences(local_user["id"], payload.defaults)


@router.get("/saved-searches")
async def list_saved_discover_searches(request: Request):
    local_user = get_local_user(request)
    return {"saved_searches": _service().list_saved_searches(local_user["id"])}


@router.post("/saved-searches")
async def create_saved_discover_search(payload: DiscoverySavedSearchRequest, request: Request):
    local_user = get_local_user(request)
    return _service().save_search(
        local_user["id"],
        name=payload.name,
        criteria=payload.criteria,
        is_default=payload.is_default,
    )


@router.get("/saved-searches/{search_id}")
async def get_saved_discover_search(search_id: int, request: Request):
    local_user = get_local_user(request)
    saved = _service().apply_saved_search(local_user["id"], search_id)
    if not saved:
        raise HTTPException(status_code=404, detail="Saved search not found")
    return saved


@router.delete("/saved-searches/{search_id}")
async def delete_saved_discover_search(search_id: int, request: Request):
    local_user = get_local_user(request)
    deleted = _service().delete_saved_search(local_user["id"], search_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Saved search not found")
    return {"success": True}


@router.get("/analytics")
async def discover_analytics(request: Request):
    local_user = get_local_user(request)
    return _service().get_analytics(local_user["id"])


@router.get("/suggestions")
async def discover_suggestions(request: Request):
    local_user = get_local_user(request)
    return {"suggestions": _service().get_suggestions(local_user["id"])}


@router.post("/suggestions/{suggestion_key}")
async def act_on_discover_suggestion(suggestion_key: str, payload: DiscoverySuggestionActionRequest, request: Request):
    local_user = get_local_user(request)
    try:
        return _service().act_on_suggestion(local_user["id"], suggestion_key, payload.action, payload.payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/search")
async def discover_search(payload: DiscoverSearchRequest, request: Request):
    """Run a discovery search off the event loop.

    A search is entirely synchronous work -- hundreds of ATS feed fetches, then
    parsing and ranking -- so awaiting it inline stalled every other request on
    the server for its full duration.
    """
    local_user = get_local_user(request)
    try:
        return await run_in_threadpool(
            _service().search_roles,
            local_user["id"],
            DiscoverSearchCriteria(**payload.model_dump()),
        )
    except DiscoverConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/roles")
async def list_discovered_roles(
    request: Request,
    inbox_state: str = Query("active"),
    search: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=100),
    sort: str = Query("default"),
    evaluated_only: bool = Query(False),
):
    local_user = get_local_user(request)
    try:
        return {
            "roles": _service().list_roles(
                local_user["id"],
                inbox_state=inbox_state,
                search=search,
                limit=limit,
                sort=sort,
                evaluated_only=evaluated_only,
            )
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/roles/{role_id}")
async def get_discovered_role(role_id: int, request: Request):
    local_user = get_local_user(request)
    role = _service().get_role_detail(local_user["id"], role_id)
    if not role:
        raise HTTPException(status_code=404, detail="Discovered role not found")
    return role


@router.post("/roles/{role_id}/shortlist")
async def shortlist_discovered_role(role_id: int, payload: DiscoverShortlistRequest, request: Request):
    local_user = get_local_user(request)
    role = _service().shortlist_role(local_user["id"], role_id, comment=payload.comment)
    if not role:
        raise HTTPException(status_code=404, detail="Discovered role not found")
    return role


@router.post("/roles/{role_id}/dismiss")
async def dismiss_discovered_role(role_id: int, payload: DiscoverDismissRequest, request: Request):
    local_user = get_local_user(request)
    role = _service().dismiss_role(local_user["id"], role_id, reasons=payload.reasons, comment=payload.comment)
    if not role:
        raise HTTPException(status_code=404, detail="Discovered role not found")
    return role


@router.post("/roles/{role_id}/restore")
async def restore_discovered_role(role_id: int, request: Request):
    local_user = get_local_user(request)
    role = _service().restore_role(local_user["id"], role_id)
    if not role:
        raise HTTPException(status_code=404, detail="Discovered role not found")
    return role


def _preferred_resume_doc_id(local_user: dict) -> Optional[str]:
    try:
        fresh_user = get_user_by_id(int(local_user["id"])) or local_user
    except (TypeError, ValueError):
        fresh_user = local_user
    return extract_google_doc_id(fresh_user.get("preferred_resume_doc_id"))


@router.post("/roles/{role_id}/evaluate-fit")
async def evaluate_discovered_role_fit(role_id: int, payload: DiscoverEvaluateFitRequest, request: Request):
    """Score a discovered role against the user's resume without leaving the inbox."""
    local_user = get_local_user(request)
    google_services = get_google_services_from_request(request)
    preferred_resume_doc_id = _preferred_resume_doc_id(local_user)
    try:
        # Blocking too: a resume read plus an LLM evaluation.
        return await run_in_threadpool(
            lambda: _service().evaluate_role_fit(
                local_user["id"],
                role_id,
                google_services=google_services,
                resume_doc_id=payload.resume_doc_id,
                preferred_resume_doc_id=preferred_resume_doc_id,
            )
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Discovered role not found")
    except ResumeUnavailable as exc:
        raise HTTPException(status_code=FIT_ERROR_STATUS.get(exc.code, 500), detail=str(exc))
    except PipelineError as exc:
        raise HTTPException(status_code=FIT_ERROR_STATUS.get(exc.code, 500), detail=str(exc))


@router.post("/roles/{role_id}/open-in-tailor")
async def open_discovered_role_in_tailor(role_id: int, request: Request):
    local_user = get_local_user(request)
    try:
        return _service().open_in_tailor(local_user["id"], role_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Discovered role not found")
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


# WP7: the app as review surface -- resolving `/tailor/run/{run_id}` deep links.
#
# `GET /roles/{role_id}` above already resolves `/discover/role/{id}` (it is
# user-scoped via `get_role_detail` -> `get_discovered_role_for_user`, which
# returns None for both an unknown id and one owned by someone else, so it
# already 404s exactly the way this module's other lookups do). Nothing new
# was needed for that route; only the tailor-run route below is new.

_PIPELINE_STEP_BUILDERS = {
    "evaluate_fit": build_fit_pipeline,
    "tailor_resume": build_tailor_pipeline,
}


def _pipeline_step_names(pipeline_name: str) -> list[str]:
    builder = _PIPELINE_STEP_BUILDERS.get(pipeline_name)
    if builder is None:
        return []
    return [step.name for step in builder().steps]


def _owns_pipeline_run(row: dict, local_user: dict) -> bool:
    """Whether `local_user` is the run's owner.

    A run with no `user_id` on it (should not happen for anything started
    through the app, but the column is nullable) belongs to nobody and is
    therefore never resolvable via this endpoint -- treated as not found,
    the same as a run owned by a different user, rather than as public.
    """
    owner = row.get("user_id")
    if owner is None:
        return False
    try:
        return int(owner) == int(local_user["id"])
    except (TypeError, ValueError):
        return False


@router.get("/tailor-runs/{run_id}")
async def get_discover_tailor_run(run_id: str, request: Request):
    """Resolve a `/tailor/run/{run_id}` deep link for the review surface.

    Exposes only what the app needs to show progress: status, the step
    currently in flight (the first one not yet in `completed_steps` --
    whichever step raised `NeedsCompletion` last, or failed), and whether the
    session still owes a completion. Never the stored context, prompts or
    tape (`pipeline_runs.context_json` / `tape_json`) -- those carry resume
    and job-description text and are for the session/executor side only, not
    the browser.

    A run belonging to another user is treated exactly like an unknown run
    (404), not 403 -- same convention `get_discovered_role` above follows,
    so this endpoint can't be used to distinguish "not yours" from
    "does not exist".
    """
    local_user = get_local_user(request)
    row = get_pipeline_run_status(run_id)
    if not row or not _owns_pipeline_run(row, local_user):
        raise HTTPException(status_code=404, detail="Tailor run not found")

    completed_steps = list(row.get("completed_steps") or [])
    step_names = _pipeline_step_names(row.get("pipeline") or "")
    current_step = next((name for name in step_names if name not in completed_steps), None)
    pending_task = row.get("pending_task") or {}

    return {
        "run_id": row["run_id"],
        "pipeline": row["pipeline"],
        "status": row["status"],
        "awaiting_completion": row["status"] == "awaiting_completion",
        "current_step": current_step,
        "completed_steps": completed_steps,
        "pending_task_id": pending_task.get("task_id"),
        "error": row.get("error"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
