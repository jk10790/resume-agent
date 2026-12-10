# user_memory.py
"""
User and resume-related persistence. Uses storage.memory for raw file I/O.
Single backing file; default structure includes user_skills and project_mentions.
"""

from .memory import load_memory as _raw_load_memory, save_memory as _raw_save_memory
from .user_context import get_current_user_id
from .user_store import (
    get_user_metric_records,
    get_improved_resume_for_user,
    replace_user_metric_records,
    save_improved_resume_for_user,
)
from ..utils.metrics import extract_metrics_from_memory, extract_metrics_from_user_answers


def _ensure_structure(memory: dict) -> dict:
    """Ensure default keys exist for user memory."""
    memory.setdefault("user_skills", [])
    memory.setdefault("project_mentions", {})
    return memory


def load_memory():
    """Load memory with default structure (user_skills, project_mentions)."""
    data = _raw_load_memory()
    return _ensure_structure(data)


def save_memory(memory: dict):
    """Save memory; ensures default structure before writing."""
    _ensure_structure(memory)
    _raw_save_memory(memory)


def get_verified_metrics():
    user_id = get_current_user_id()
    if user_id:
        return get_user_metric_records(user_id, state="confirmed")
    memory = load_memory()
    return [
        {
            "raw": metric.raw,
            "normalized": metric.normalized,
            "line": metric.line,
            "category": metric.category,
            "source": "legacy_memory",
            "state": "confirmed",
        }
        for metric in extract_metrics_from_memory(memory)
    ]


def save_user_metric_answers(user_answers: dict):
    user_id = get_current_user_id()
    if user_id:
        existing_metrics = get_user_metric_records(user_id, state="confirmed")
        metric_records = [
            {
                "raw": metric.raw,
                "normalized": metric.normalized,
                "line": metric.line,
                "category": metric.category,
                "source": "user_answers",
            }
            for metric in extract_metrics_from_user_answers(user_answers)
        ]
        merged_records = []
        seen = set()
        for record in [*existing_metrics, *metric_records]:
            normalized = str(record.get("normalized") or "").strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            merged_records.append(record)
        replace_user_metric_records(user_id, merged_records, state="confirmed", source="user_answers")

    memory = load_memory()
    memory["user_answers"] = user_answers
    for key in ("metrics_by_role", "metrics_details", "team_size", "project_scale", "notable_achievements"):
        value = user_answers.get(key)
        if isinstance(value, str) and value.strip():
            memory[key] = value.strip()
    save_memory(memory)
    return get_verified_metrics()


# ============================================
# Improved Resume Cache
# ============================================

def save_improved_resume(resume_text: str, original_doc_id: str = None, score: int = 0, metadata: dict = None):
    """
    Cache an improved resume for later retrieval.
    
    Args:
        resume_text: The improved resume text
        original_doc_id: The Google Doc ID of the original resume
        score: Quality score after improvement
        metadata: Additional metadata (changes made, etc.)
    """
    user_id = get_current_user_id()
    if user_id:
        return save_improved_resume_for_user(
            user_id,
            resume_text,
            original_doc_id=original_doc_id,
            score=score,
            metadata=metadata,
        )

    from datetime import datetime

    memory = load_memory()
    
    if "improved_resumes" not in memory:
        memory["improved_resumes"] = {}
    
    # Use original_doc_id as key, or 'latest' if none
    key = original_doc_id or "latest"
    
    memory["improved_resumes"][key] = {
        "text": resume_text,
        "score": score,
        "original_doc_id": original_doc_id,
        "metadata": metadata or {},
        "updated_at": datetime.now().isoformat(),
        "version": memory["improved_resumes"].get(key, {}).get("version", 0) + 1
    }
    
    # Also store as 'latest' for quick access
    memory["improved_resumes"]["latest"] = memory["improved_resumes"][key]
    
    save_memory(memory)
    return memory["improved_resumes"][key]


def get_improved_resume(doc_id: str = None) -> dict:
    """
    Get cached improved resume.
    
    Args:
        doc_id: Original doc ID, or None for latest
        
    Returns:
        Dict with text, score, metadata, etc. or None if not found
    """
    user_id = get_current_user_id()
    if user_id:
        return get_improved_resume_for_user(user_id, doc_id)
    memory = load_memory()
    improved_resumes = memory.get("improved_resumes", {})
    
    if doc_id:
        return improved_resumes.get(doc_id)
    return improved_resumes.get("latest")
