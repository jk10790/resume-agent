"""Two-phase execution of a registered task in the caller's own model session.

Judgment in this system is meant to happen in the user's Claude session, under
their own subscription and chosen model -- not against a hosted API key. But
MCP sampling (the protocol feature that would let a server ask the client's
model a question mid-tool-call) is not implemented by Claude Code, and the
2026-07-28 MCP spec deprecated it outright. So there is no server-initiated
completion here. Instead the protocol is two calls with the model's own answer
carried between them by hand:

1. `prepare_task` renders a registered task's prompt (reusing the exact
   rendering `run_task` uses) and returns it as a `PreparedTask`, unsent.
   Nothing here calls a provider, builds one, or touches the network.
2. The caller's own model reads `system`/`human` and produces an answer.
3. `accept_completion` validates that answer against the specific preparation
   it claims to complete -- via `prepare_token`, not by trusting the caller's
   say-so -- and returns the same shape `run_task` would have: a parsed dict
   for `output: json` tasks, stripped text otherwise.

`run_task` and `invoke_structured` are untouched by this module; they remain
the headless path (Ollama, or an opt-in API-key provider).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..storage.cache_store import get_cache_store
from .tasks import LLMTask, get_task

# Namespace inside the shared cache store (resume_agent/storage/cache_store.py)
# that holds prepare-token records. Reusing that store -- rather than a new
# table -- gets expiry and cleanup for free: `SQLiteCacheStore.peek` already
# deletes a row past its `expires_at` the moment it's looked up.
_CACHE_NAMESPACE = "session_prepare_token"

# How long a prepared prompt waits for its completion. Long enough for a human
# to read a job posting and answer once; short enough that a stale token
# cannot be replayed days later.
_TOKEN_TTL_SECONDS = 60 * 60

# Where the generated-once, per-installation fallback HMAC secret lives when
# settings.session_secret_key hasn't genuinely been configured. One row,
# never expires -- see `_secret()`.
_SECRET_NAMESPACE = "session_executor_secret"
_SECRET_KEY = "installation_secret"

# Every json task's system prompt ends with this literal phrase followed by
# the JSON shape it demands (rule 4, docs/northstar_implementation_plan.md;
# see resume_agent/prompts/library/fit.evaluate.md). Extract that trailing
# shape rather than inventing a schema.
_SCHEMA_HINT_RE = re.compile(
    r"respond with valid json only[^:]*:\s*(.+)\Z",
    re.IGNORECASE | re.DOTALL,
)


class CompletionInvalid(Exception):
    """A session's answer could not be accepted for the preparation it names.

    The message always names the specific problem -- an unrecognised or
    expired token, a tampered token, no JSON object found, malformed JSON (with
    the parser's own line/column), or a missing required key -- because the
    agent on the other end reads this message to retry usefully. A bare
    "invalid JSON" is a failure of this module.
    """


@dataclass(frozen=True)
class PreparedTask:
    """A rendered task, not yet answered.

    `system` and `human` are exactly what `run_task` would have sent to a
    provider -- `prepare_task` builds them by calling the same
    `task.render(**variables)` `run_task` calls, then stops.
    """

    task_id: str
    tier: str  # simple | standard | complex
    expects_json: bool
    system: str
    human: str
    schema_hint: str
    prepare_token: str

    def to_dict(self) -> Dict[str, Any]:
        """Plain-dict form, for an MCP tool to hand back to the client."""
        return asdict(self)


def _extract_schema_hint(system_text: str) -> str:
    """Pull the trailing JSON shape a task's rendered system prompt demands.

    Returns "" when the marker phrase isn't present -- e.g. text tasks, or a
    json task that doesn't yet follow the convention -- rather than fabricate
    a shape the prompt never asked for.
    """
    match = _SCHEMA_HINT_RE.search(system_text)
    if not match:
        return ""
    return match.group(1).strip()


def _top_level_keys(shape_text: str) -> List[str]:
    """Names of the keys at the outermost level of a demanded JSON shape.

    `shape_text` is not parseable JSON -- it holds placeholders like `<1-10>`
    and bare `...` -- so this is a bracket-depth scan for `"key":` pairs at
    depth 1, not a JSON parse. Nested keys (inside a list of objects, say) are
    deliberately not collected: only the top-level shape is treated as
    required.
    """
    keys: List[str] = []
    depth = 0
    i = 0
    n = len(shape_text)
    while i < n:
        ch = shape_text[i]
        if ch in "{[":
            depth += 1
            i += 1
            continue
        if ch in "}]":
            depth -= 1
            i += 1
            continue
        if ch == '"' and depth == 1:
            j = i + 1
            while j < n and shape_text[j] != '"':
                if shape_text[j] == "\\":
                    j += 1
                j += 1
            candidate = shape_text[i + 1 : j]
            k = j + 1
            while k < n and shape_text[k].isspace():
                k += 1
            if k < n and shape_text[k] == ":":
                keys.append(candidate)
            i = j + 1
            continue
        i += 1
    return keys


def _missing_top_level_keys(schema_hint: str, parsed: Dict[str, Any]) -> List[str]:
    if not schema_hint:
        return []
    expected = _top_level_keys(schema_hint)
    if not expected:
        return []
    return [key for key in expected if key not in parsed]


def _messages_hash(system: str, human: str) -> str:
    return hashlib.sha256(f"{system}\x00{human}".encode("utf-8")).hexdigest()


# In-process memo for the persisted fallback secret, so a hot path doesn't
# hit the cache store on every call. Cleared by nothing in production; tests
# that simulate a process restart clear it explicitly before re-reading.
_secret_cache: Optional[str] = None


def _secret() -> str:
    """The HMAC secret prepare tokens are signed with.

    What this secret is *for*: a prepare token is an integrity check, not an
    authentication boundary. Its only job is to stop a completion from being
    recorded against a prompt other than the one it was actually prepared
    for, on this local machine. It is not a defense against a remote
    attacker, and nothing here claims otherwise.

    Precedence:
    1. `settings.session_secret_key`, when it has genuinely been configured
       -- i.e. it is not still at the shared placeholder default
       ("change-me-in-production-use-random-key") baked into every checkout.
       Nothing is persisted in this case; the configured value always wins.
    2. Otherwise, a random secret is generated once with
       `secrets.token_urlsafe(32)` and persisted in the cache store
       (namespace `_SECRET_NAMESPACE`, key `_SECRET_KEY`, no expiry), then
       reused for the life of that installation's database -- across calls,
       processes, and restarts. Stability matters more than freshness here:
       the same installation must keep deriving the same secret, or a token
       would fail the very check that minted it.

    Two processes can race to mint this on a brand-new installation. Both
    write, but only one write survives in the store; both then read back
    whatever actually landed, so both converge on the same secret rather
    than each trusting the value it happened to generate.
    """
    global _secret_cache
    from ..config import settings

    configured = getattr(settings, "session_secret_key", None)
    if configured and configured != "change-me-in-production-use-random-key":
        return configured

    if _secret_cache is not None:
        return _secret_cache

    store = get_cache_store()
    record = store.get(_SECRET_NAMESPACE, _SECRET_KEY)
    if record and record.get("secret"):
        _secret_cache = record["secret"]
        return _secret_cache

    candidate = secrets.token_urlsafe(32)
    store.put(_SECRET_NAMESPACE, _SECRET_KEY, {"secret": candidate})
    # Read back rather than trusting `candidate`: if another process minted
    # and wrote its own secret in between, this is how both processes end up
    # agreeing on one value instead of each using the one it generated.
    record = store.get(_SECRET_NAMESPACE, _SECRET_KEY)
    _secret_cache = record["secret"] if record and record.get("secret") else candidate
    return _secret_cache


def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _encode_token(envelope: Dict[str, Any]) -> str:
    raw = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_token(token: str) -> Dict[str, Any]:
    padded = token + "=" * (-len(token) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("token envelope is not an object")
    return decoded


def build_prepared_task(task: LLMTask, messages: List[Any]) -> PreparedTask:
    """Turn an already-rendered task into a `PreparedTask`, minting its token.

    Called by `prepare_task` right after `task.render(**variables)`
    -- the only place a prepare token is minted. `messages` is exactly what
    `LLMTask.render` returned: a `SystemMessage`, optionally followed by a
    `HumanMessage`.
    """
    system = str(messages[0].content) if messages else ""
    human = str(messages[1].content) if len(messages) > 1 else ""

    schema_hint = _extract_schema_hint(system) if task.expects_json else ""
    messages_hash = _messages_hash(system, human)

    token_id = secrets.token_urlsafe(16)
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=_TOKEN_TTL_SECONDS)).isoformat()
    secret = _secret()
    payload = f"{token_id}:{task.id}:{messages_hash}:{expires_at}"
    signature = _sign(payload, secret)
    token = _encode_token(
        {
            "tid": token_id,
            "task": task.id,
            "h": messages_hash,
            "exp": expires_at,
            "sig": signature,
        }
    )

    # Held server-side too (not just signed into the token) so an unknown or
    # expired token can be rejected by lookup alone, and so accept_completion
    # doesn't need to re-derive expects_json/schema_hint from scratch.
    get_cache_store().put(
        _CACHE_NAMESPACE,
        token_id,
        {
            "task_id": task.id,
            "messages_hash": messages_hash,
            "expects_json": task.expects_json,
            "schema_hint": schema_hint,
        },
        expires_at=expires_at,
    )

    return PreparedTask(
        task_id=task.id,
        tier=task.tier,
        expects_json=task.expects_json,
        system=system,
        human=human,
        schema_hint=schema_hint,
        prepare_token=token,
    )


def prepare_task(task_id: str, **variables: Any) -> PreparedTask:
    """Render a registered task and stop -- for the session, not a provider, to answer.

    Does exactly what `LLMService.run_task` does up to `task.render(**variables)`:
    same `get_task`, same `render`, same `TaskError` on a missing variable.

    A module function rather than only an `LLMService` method because building
    an `LLMService` builds its provider, which needs that provider's package
    and API key. Rendering a prompt needs neither.
    """
    task = get_task(task_id)
    return build_prepared_task(task, task.render(**variables))


def accept_completion(prepare_token: str, text: str) -> Any:
    """Validate a session's answer and return the same shape `run_task` would.

    For `output: json` tasks: a parsed dict. For text tasks: the stripped
    string. Raises `CompletionInvalid`, naming the specific problem, when the
    token is unrecognised/expired/tampered, or the completion doesn't satisfy
    the task's declared shape.
    """
    try:
        envelope = _decode_token(prepare_token)
    except Exception as exc:
        raise CompletionInvalid(
            f"prepare_token is not a recognised token ({exc}); call the *_prepare tool again"
        ) from exc

    missing_envelope_keys = [k for k in ("tid", "task", "h", "exp", "sig") if k not in envelope]
    if missing_envelope_keys:
        raise CompletionInvalid(
            "prepare_token is malformed (missing "
            f"{', '.join(missing_envelope_keys)}); it was not issued by prepare_task"
        )

    secret = _secret()
    payload = f"{envelope['tid']}:{envelope['task']}:{envelope['h']}:{envelope['exp']}"
    expected_signature = _sign(payload, secret)
    if not hmac.compare_digest(expected_signature, str(envelope["sig"])):
        raise CompletionInvalid(
            "prepare_token failed its signature check -- it does not match the prompt it was issued for; "
            "it may have been altered, or issued for a different task/prompt. Call the *_prepare tool again."
        )

    record = get_cache_store().get(_CACHE_NAMESPACE, envelope["tid"])
    if record is None:
        raise CompletionInvalid(
            f"prepare_token for task '{envelope['task']}' is unknown or has expired "
            f"(tokens last {_TOKEN_TTL_SECONDS // 60} minutes); call the *_prepare tool again"
        )
    if record.get("task_id") != envelope["task"] or record.get("messages_hash") != envelope["h"]:
        raise CompletionInvalid(
            f"prepare_token does not match the preparation on record for task '{envelope['task']}'; "
            "it may have been issued for a different prompt"
        )

    if not record.get("expects_json"):
        stripped = text.strip()
        if not stripped:
            raise CompletionInvalid(f"completion for task '{envelope['task']}' is empty after stripping")
        return stripped

    # Reuse the exact extraction/repair logic invoke_structured has always
    # used (as-is -> ```json fence -> bare {...}) rather than a second copy.
    from ..services.llm_service import JSONExtractionError, extract_json_response

    try:
        parsed = extract_json_response(text)
    except JSONExtractionError as exc:
        raise CompletionInvalid(
            f"no JSON object found in the completion for task '{envelope['task']}': {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise CompletionInvalid(
            f"completion for task '{envelope['task']}' contains malformed JSON: "
            f"{exc.msg} at line {exc.lineno} column {exc.colno} (char {exc.pos})"
        ) from exc

    if not isinstance(parsed, dict):
        raise CompletionInvalid(
            f"completion for task '{envelope['task']}' must be a JSON object, got {type(parsed).__name__}"
        )

    missing_keys = _missing_top_level_keys(record.get("schema_hint") or "", parsed)
    if missing_keys:
        raise CompletionInvalid(
            f"completion for task '{envelope['task']}' is missing required key(s): {', '.join(missing_keys)}"
        )

    return parsed
