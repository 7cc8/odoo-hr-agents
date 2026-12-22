"""Versioned C05/C06 boundary for bounded collaboration."""
from dataclasses import dataclass, field
from hashlib import sha256
import json
from time import monotonic
from uuid import uuid4

from agent_runtime import run_with_tool_budget
from agents.llm_provider import LLMProvider, LOCAL_COLLABORATION_MODEL, LOCAL_COLLABORATION_URL
from execution_control import ExecutionStopped
from llm_config_manager import _provider_origin


@dataclass(frozen=True)
class ModelProfile:
    provider_id: str
    model_id: str
    base_url: str
    revision: str
    support_by_feature: tuple
    api_key: str | None = field(default=None, repr=False)
    provenance_class: str = "offline_transport_fixture"
    reasoning_effort: str | None = None

    @property
    def origin(self):
        return _provider_origin(self.base_url)

    @property
    def reference(self):
        material = (self.provider_id, self.model_id, self.origin, self.base_url, self.revision,
                    self.support_by_feature, 0, 128, self.provenance_class)
        if self.reasoning_effort is not None:
            material += (self.reasoning_effort,)
        return sha256(json.dumps(material).encode()).hexdigest()


_LOCAL_PROFILE = ModelProfile(
    "ollama", LOCAL_COLLABORATION_MODEL, LOCAL_COLLABORATION_URL,
    "fe351e8e3187598eb71efa84aa0ca589bfcd8cf0dc4f4d3536a4517cbd9b333f:A",
    (("text", "under_evaluation"), ("structured", "under_evaluation")),
    provenance_class="local_scoped_collaboration", reasoning_effort="none",
)


@dataclass(frozen=True)
class ModelTurn:
    run_id: str
    task_id: str
    attempt_id: str
    capability_profile_ref: str
    prompt_ref: str
    admitted_context: str = field(repr=False)
    authorized_tool_schemas: tuple
    budget_ref: str
    deadline: float


@dataclass(frozen=True)
class ModelReply:
    attempt_id: str
    classification: str
    content: str = field(default="", repr=False)
    usage_status: str = "unavailable"
    usage: tuple | None = None


def normalize_reply(attempt_id, payload):
    try:
        message = payload["choices"][0]["message"]
        usage = payload.get("usage")
        values = tuple(usage.get(k) for k in ("prompt_tokens", "completion_tokens")) if isinstance(usage, dict) else ()
        valid_usage = len(values) == 2 and all(type(v) is int and v >= 0 for v in values)
        reported = "reported" if valid_usage else "unavailable"
        measured = values if valid_usage else None
        calls = message.get("tool_calls")
        if calls:
            call_ids = [c.get("id") for c in calls]
            if not all(isinstance(i, str) and i for i in call_ids):
                raise ValueError
            classification = "duplicate_tool_call" if len(set(call_ids)) != len(call_ids) else "unauthorized_tool"
            return ModelReply(attempt_id, classification, usage_status=reported, usage=measured)
        content = message.get("content")
        if not isinstance(content, str) or not 0 < len(content.encode()) <= 512:
            raise ValueError
        return ModelReply(attempt_id, "content", content, reported, measured)
    except (AttributeError, KeyError, TypeError, IndexError, ValueError):
        return ModelReply(attempt_id, "malformed_response")


class DecisionModel:
    """No ambient settings, cross-provider continuations or tool authority."""
    def __init__(self, profiles, allowed_origins, *, allow_fallback, disclosure_by_origin=None):
        self.profiles = tuple(profiles)
        self.allowed_origins = frozenset(allowed_origins)
        self.allow_fallback = allow_fallback
        self.disclosure_by_origin = {origin: frozenset(classes)
                                     for origin, classes in (disclosure_by_origin or {}).items()}
        if len(self.profiles) > 2:
            raise ValueError("At most one provider fallback is permitted")

    @classmethod
    def _for_owned_local_run(cls):
        origin = _LOCAL_PROFILE.origin
        return cls((_LOCAL_PROFILE,), (origin,), allow_fallback=False,
                   disclosure_by_origin={origin: ("projected",)})

    def choose(self, root, task_id, messages):
        encoded = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) > root.limits.context_bytes:
            root.event("model_unavailable", task_id=task_id, reason="context_budget")
            return None
        disclosure = root.model_disclosure(task_id)
        for profile in self.profiles[:2 if self.allow_fallback else 1]:
            status = dict(profile.support_by_feature)
            try:
                origin = profile.origin
            except ValueError:
                origin = None
            fixture = (profile.provider_id in ("ollama", "gemini", "apinex")
                       and profile.provenance_class == "offline_transport_fixture"
                       and profile.reasoning_effort is None
                       and all(status.get(k) == "qualified" for k in ("text", "structured")))
            local_live = (profile is _LOCAL_PROFILE and not self.allow_fallback
                          and len(self.profiles) == 1 and self.allowed_origins == {origin}
                          and self.disclosure_by_origin == {origin: frozenset({"projected"})})
            if not (fixture or local_live) or origin not in self.allowed_origins:
                root.event("model_unavailable", task_id=task_id, reason="profile_or_destination")
                continue
            if disclosure not in self.disclosure_by_origin.get(origin, ()):
                root.event("model_unavailable", task_id=task_id, reason="context_disclosure")
                continue
            attempt = uuid4().hex
            if not root.reserve_model(task_id, len(encoded.encode())):
                root.event("model_unavailable", task_id=task_id, reason="root_model_budget")
                return None
            turn = ModelTurn(root.run_id, task_id, attempt, profile.reference,
                             sha256(messages[0]["content"].encode()).hexdigest(),
                             encoded, (), root.run_id, root.deadline)
            root.event("model_attempt", task_id=task_id, attempt_id=attempt, profile=profile.reference)
            try:
                payload = run_with_tool_budget(lambda: LLMProvider.scoped_chat(
                    profile.base_url, profile.model_id, profile.api_key, json.loads(turn.admitted_context),
                    local=profile.provider_id == "ollama", timeout=min(30, turn.deadline-monotonic()),
                    reasoning_effort=profile.reasoning_effort,
                ))
                reply = normalize_reply(attempt, payload)
            except ExecutionStopped:
                raise
            except (OSError, ValueError):
                reply = ModelReply(attempt, "transport_unavailable")
            root.check()
            root.event("model_response", task_id=task_id, attempt_id=reply.attempt_id,
                       classification=reply.classification, usage_status=reply.usage_status,
                       usage=list(reply.usage) if reply.usage else None,
                       response_bytes=len(reply.content.encode()))
            if reply.classification == "content":
                return {"content": reply.content}
            if reply.classification != "transport_unavailable":
                return None
        return None
