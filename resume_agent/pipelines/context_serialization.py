"""Turning a `FitContext` / `TailorContext` into plain JSON and back.

`pipeline_runs` (resume_agent/storage/user_store.py) parks a suspended run's
context between the prepared prompt going out and the completion coming back
-- possibly across a process restart, since WP1b's whole point is that killing
the process between suspend and resume loses nothing. That means the context
has to survive a JSON round-trip, and `services` cannot: it holds live
provider/Drive clients, so it is a declared pipeline seed (see
`resume_agent/pipelines/context.py`) that the caller re-supplies on resume
rather than something this module ever touches.

Everything else on the two contexts is either already JSON-safe (str, int,
bool, list-of-str, None) or a pydantic model (`ParsedResume`, `AnalyzedJD`,
`FitEvaluation`, `UserProfileContext`, `JobStrategyBrief`, `ATSScore`,
`ResumeValidation`, `ReviewBundle`). For the pydantic fields this module does
not reach for a generic pickler -- an opaque blob that cannot be inspected or
migrated is exactly what a resumable pipeline should not depend on. Instead
each field is round-tripped through the model's own `model_dump(mode="json")`
/ `model_validate`, which is already the explicit, versioned, inspectable
representation the model class defines -- and which field name maps to which
model class is a closed table (`_MODEL_FIELDS`) below, not something guessed
from the runtime type. `parsed_resume`, `analyzed_jd` and `evaluation` get
their own named functions because those three are what a caller outside this
module (a test, a future MCP tool) has reason to serialize on their own;
everything else only ever travels as part of a whole context.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Dict, Optional, Tuple, Type

from pydantic import BaseModel

from ..models.agent_models import (
    ATSScore,
    AnalyzedJD,
    JobStrategyBrief,
    ParsedResume,
    ResumeValidation,
    ReviewBundle,
    UserProfileContext,
)
from ..models.resume import FitEvaluation
from .context import FitContext, FitRequest, PipelineServices, TailorContext, TailorRequest

# Which context field holds which pydantic model. Closed and explicit: a new
# pydantic-valued field added to FitContext/TailorContext without an entry
# here is a bug this module should surface (KeyError-free but silently wrong)
# rather than paper over by introspecting the runtime type.
_MODEL_FIELDS: Dict[str, Type[BaseModel]] = {
    "profile_context": UserProfileContext,
    "parsed_resume": ParsedResume,
    "analyzed_jd": AnalyzedJD,
    "evaluation": FitEvaluation,
    "strategy_brief": JobStrategyBrief,
    "ats_score_object": ATSScore,
    "validation": ResumeValidation,
    "review_bundle": ReviewBundle,
}

# Every other field on either context is a plain JSON-safe value already and
# needs no conversion at all.
_FIT_CONTEXT_FIELDS: Tuple[str, ...] = (
    "resume_text",
    "resume_source_cache_key",
    "profile_context",
    "parsed_resume",
    "analyzed_jd",
    "evaluation",
)
_TAILOR_EXTRA_FIELDS: Tuple[str, ...] = (
    "original_resume_text",
    "strategy_brief",
    "strategy_brief_id",
    "tailored_resume",
    "current_draft_text",
    "ats_score",
    "ats_score_object",
    "validation",
    "review_bundle",
    "tailored_doc_id",
    "doc_url",
    "diff_path",
    "application_id",
    "approval_required",
    "approval_status",
    "approval_stage",
)
_TAILOR_CONTEXT_FIELDS: Tuple[str, ...] = _FIT_CONTEXT_FIELDS + _TAILOR_EXTRA_FIELDS


def _model_to_dict(value: Optional[BaseModel]) -> Optional[Dict[str, Any]]:
    return value.model_dump(mode="json") if value is not None else None


def _model_from_dict(model_cls: Type[BaseModel], data: Optional[Dict[str, Any]]) -> Optional[BaseModel]:
    return model_cls.model_validate(data) if data is not None else None


def parsed_resume_to_dict(parsed_resume: Optional[ParsedResume]) -> Optional[Dict[str, Any]]:
    return _model_to_dict(parsed_resume)


def parsed_resume_from_dict(data: Optional[Dict[str, Any]]) -> Optional[ParsedResume]:
    return _model_from_dict(ParsedResume, data)  # type: ignore[return-value]


def analyzed_jd_to_dict(analyzed_jd: Optional[AnalyzedJD]) -> Optional[Dict[str, Any]]:
    return _model_to_dict(analyzed_jd)


def analyzed_jd_from_dict(data: Optional[Dict[str, Any]]) -> Optional[AnalyzedJD]:
    return _model_from_dict(AnalyzedJD, data)  # type: ignore[return-value]


def evaluation_to_dict(evaluation: Optional[FitEvaluation]) -> Optional[Dict[str, Any]]:
    return _model_to_dict(evaluation)


def evaluation_from_dict(data: Optional[Dict[str, Any]]) -> Optional[FitEvaluation]:
    return _model_from_dict(FitEvaluation, data)  # type: ignore[return-value]


def _field_to_dict(name: str, value: Any) -> Any:
    model_cls = _MODEL_FIELDS.get(name)
    return _model_to_dict(value) if model_cls is not None else value


def _field_from_dict(name: str, value: Any) -> Any:
    model_cls = _MODEL_FIELDS.get(name)
    return _model_from_dict(model_cls, value) if model_cls is not None else value


def request_to_dict(request: Any) -> Dict[str, Any]:
    """A `FitRequest`/`TailorRequest` as a plain dict.

    Both are plain dataclasses of JSON-safe fields (str, bool, int, Optional,
    list-of-str) -- `dataclasses.asdict` is the exact, inspectable transform
    the dataclass already defines, not a generic serializer.
    """
    return dataclasses.asdict(request)


def fit_request_from_dict(data: Dict[str, Any]) -> FitRequest:
    return FitRequest(**data)


def tailor_request_from_dict(data: Dict[str, Any]) -> TailorRequest:
    return TailorRequest(**data)


def fit_context_to_dict(context: FitContext) -> Dict[str, Any]:
    """Everything `FitContext` holds except `services`."""
    return {
        "kind": "fit",
        "request": request_to_dict(context.request),
        "fields": {name: _field_to_dict(name, getattr(context, name)) for name in _FIT_CONTEXT_FIELDS},
    }


def fit_context_from_dict(data: Dict[str, Any], *, services: PipelineServices) -> FitContext:
    """Rebuild a `FitContext` from `fit_context_to_dict`'s output plus a fresh `services`."""
    context = FitContext(request=fit_request_from_dict(data["request"]), services=services)
    for name, value in (data.get("fields") or {}).items():
        setattr(context, name, _field_from_dict(name, value))
    return context


def tailor_context_to_dict(context: TailorContext) -> Dict[str, Any]:
    """Everything `TailorContext` holds except `services`."""
    return {
        "kind": "tailor",
        "request": request_to_dict(context.request),
        "fields": {name: _field_to_dict(name, getattr(context, name)) for name in _TAILOR_CONTEXT_FIELDS},
    }


def tailor_context_from_dict(data: Dict[str, Any], *, services: PipelineServices) -> TailorContext:
    """Rebuild a `TailorContext` from `tailor_context_to_dict`'s output plus a fresh `services`."""
    context = TailorContext(request=tailor_request_from_dict(data["request"]), services=services)
    for name, value in (data.get("fields") or {}).items():
        setattr(context, name, _field_from_dict(name, value))
    return context


__all__ = [
    "parsed_resume_to_dict",
    "parsed_resume_from_dict",
    "analyzed_jd_to_dict",
    "analyzed_jd_from_dict",
    "evaluation_to_dict",
    "evaluation_from_dict",
    "request_to_dict",
    "fit_request_from_dict",
    "tailor_request_from_dict",
    "fit_context_to_dict",
    "fit_context_from_dict",
    "tailor_context_to_dict",
    "tailor_context_from_dict",
]
