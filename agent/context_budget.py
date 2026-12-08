"""Budget the final Ollama payload and classify incomplete generations."""

from dataclasses import asdict, dataclass
from functools import lru_cache
import logging
import math
import time

import httpx

from agent.model_metadata import (
    _auth_headers,
    _strip_provider_prefix,
    estimate_request_tokens_rough,
    is_local_endpoint,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContextSettings:
    enabled: bool = True
    preferred_output_tokens: int = 8192
    minimum_output_tokens: int = 2048
    safety_margin_tokens: int = 2048
    max_compression_attempts: int = 3
    max_recovery_attempts: int = 5

    @classmethod
    def from_config(cls, config):
        config = config if isinstance(config, dict) else {}
        values = {}
        for name, default in asdict(cls()).items():
            value = config.get(name, default)
            if type(value) is not type(default) or (
                type(value) is int and (value < 1 or (
                    name.startswith("max_") and value > 20
                ))
            ):
                logger.warning("Invalid adaptive_context.%s; using default", name)
                value = default
            values[name] = value
        return cls(**values)


@dataclass(frozen=True)
class OllamaContext:
    runtime: int | None = None
    advertised: int | None = None
    modelfile: int | None = None
    thinking_values: tuple[str | bool, ...] = ()

    @property
    def reduced_reasoning(self):
        if False in self.thinking_values:
            return "none" if any(value is not False for value in self.thinking_values) else None
        for effort in ("minimal", "low", "medium"):
            if effort in self.thinking_values:
                return effort
        return None


@dataclass(frozen=True)
class ContextBudget:
    model: str
    provider: str
    runtime_context_capacity: int | None
    configured_context_capacity: int | None
    advertised_context_capacity: int | None
    effective_context_capacity: int
    estimated_input_tokens: int
    actual_prompt_tokens: int | None
    desired_output_tokens: int
    effective_output_tokens: int
    reasoning_reserve: int
    safety_margin: int
    available_output_tokens: int
    context_utilisation: float
    compression_required: bool
    required_tokens_to_reclaim: int
    token_estimation_method: str
    token_estimation_confidence: str
    budget_decision: str


def positive_int(value):
    return value if type(value) is int and value > 0 else None


def assess_budget(settings, metadata, *, model, provider, estimated_input,
                  configured=None, requested_context=None, output_limit=None,
                  actual_prompt=None, allow_smaller=False, reclaimed_reserve=0,
                  calibrated=False):
    backend = metadata.runtime or metadata.modelfile or 4096
    capacity = min(filter(None, (
        backend, metadata.advertised, positive_int(configured),
        positive_int(requested_context),
    )))
    margin = min(settings.safety_margin_tokens, max(1, capacity // 8))
    desired = min(settings.preferred_output_tokens, positive_int(output_limit)
                  or settings.preferred_output_tokens, max(1, capacity // 2))
    minimum = min(settings.minimum_output_tokens, desired)
    estimated_input = max(0, estimated_input, actual_prompt or 0)
    available = max(0, capacity - estimated_input - margin)
    target = min(capacity - margin, desired + reclaimed_reserve)
    reclaim = max(0, estimated_input + max(1, target) + margin - capacity)
    required = available < minimum or bool(reclaim and not allow_smaller)
    effective = 0 if required else min(desired, available)
    return ContextBudget(
        model, provider, metadata.runtime, configured, metadata.advertised, capacity,
        estimated_input, actual_prompt, desired, effective, 0, margin, available,
        estimated_input / capacity, required, reclaim,
        "provider-calibrated heuristic" if calibrated else "request-size heuristic",
        "low" if metadata.runtime is None else "estimated",
        "COMPRESS_BEFORE_DISPATCH" if required else (
            "ADJUST_OUTPUT" if effective < desired else "DISPATCH"
        ),
    )


@lru_cache(maxsize=32)
def _show(endpoint, model, key, cache_period):
    try:
        response = httpx.post(f"{endpoint}/api/show", json={"model": model},
                              headers=_auth_headers(key), timeout=2,
                              follow_redirects=False, trust_env=False)
        response.raise_for_status()
        data = response.json()
        if (not isinstance(data.get("model_info"), dict)
                or data.get("remote_model") or data.get("remote_host")):
            return None
        capacities = [
            value for name, value in data["model_info"].items()
            if name.endswith(".context_length") and positive_int(value)
        ]
        modelfile = None
        for line in (data.get("parameters") or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "num_ctx" and parts[1].isdigit():
                modelfile = positive_int(int(parts[1]))
        thinking = data.get("thinking") or {}
        values = thinking.get("values", []) if isinstance(thinking, dict) else []
        return OllamaContext(
            advertised=min(capacities, default=None), modelfile=modelfile,
            thinking_values=tuple(value for value in values if type(value) in (str, bool)),
        )
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return None


def discover_ollama(base_url, model, key=""):
    """Refresh allocation on each dispatch; cache only static model metadata."""
    if not is_local_endpoint(base_url) or not model or model.lower().endswith(":cloud"):
        return None
    endpoint = str(base_url).rstrip("/").removesuffix("/v1")
    try:
        response = httpx.get(f"{endpoint}/api/ps", headers=_auth_headers(key),
                             timeout=2, follow_redirects=False, trust_env=False)
        response.raise_for_status()
        models = response.json()["models"]
        if not isinstance(models, list):
            return None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        # A known Ollama endpoint still gets a conservative budget if /ps fails.
        models = []
    bare = _strip_provider_prefix(model)
    static = _show(endpoint, bare, key, int(time.monotonic() // 30))
    def tagged(name):
        return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"

    allocations = [
        row["context_length"] for row in models
        if isinstance(row, dict)
        and tagged(str(row.get("name") or row.get("model") or "")) == tagged(bare)
        and positive_int(row.get("context_length"))
    ]
    if static is None and not allocations:
        return None
    static = static or OllamaContext()
    return OllamaContext(min(allocations, default=None), static.advertised,
                         static.modelfile, static.thinking_values)


def request_tokens(payload):
    messages = payload.get("messages") or []
    rough = estimate_request_tokens_rough(messages, tools=payload.get("tools"))
    spec = structured_format(payload)
    if spec:
        rough += len(str(spec)) // 3
    # Allow for chat templates, tool wrappers and denser-than-English text.
    return math.ceil(rough * 1.2) + 16 + 6 * len(messages)


def prompt_usage(usage):
    """OpenAI-compatible prompt_tokens includes cached tokens."""
    total = positive_int(getattr(usage, "prompt_tokens", None))
    if total is not None:
        return total
    uncached = getattr(usage, "input_tokens", None)
    if type(uncached) is int and uncached >= 0:
        return positive_int(uncached + (positive_int(
            getattr(usage, "cache_read_input_tokens", None)
        ) or 0))
    return None


def classify_truncation(*, budget, prompt=None, completion=None, interrupted=False,
                        tool_calls=False, invalid_tools=False, reasoning_only=False,
                        suspicious=False):
    if interrupted:
        return "TRUNCATED_TOOL_CALL" if tool_calls else "NETWORK_STREAM_INTERRUPTED"
    if invalid_tools:
        return "INVALID_STRUCTURED_OUTPUT"
    if tool_calls:
        return "TRUNCATED_TOOL_CALL"
    if prompt and completion and prompt + completion >= budget.effective_context_capacity - 1:
        return "CONTEXT_SATURATED"
    if reasoning_only:
        return "REASONING_BUDGET_EXHAUSTED"
    if suspicious:
        return "SUSPICIOUS_STOP"
    if completion and completion >= budget.effective_output_tokens:
        return "OUTPUT_LIMIT_REACHED"
    return "UNKNOWN_TRUNCATION"


def continuation_suffix(previous, current):
    """Remove only a substantial repeated prose prefix at a line boundary."""
    if "```" in previous or "```" in current:
        return current
    tail = previous[-4096:]
    for size in range(min(len(tail), len(current)), 95, -1):
        prefix = current[:size]
        if prefix.endswith("\n\n") and tail.endswith(prefix):
            return current[size:]
    return current


def agent_ollama_context(agent, model=None):
    settings = getattr(agent, "_adaptive_context", None)
    if (isinstance(settings, ContextSettings) and settings.enabled
            and agent.api_mode == "chat_completions"
            and isinstance(agent.base_url, str)):
        key = agent.api_key if isinstance(agent.api_key, str) else ""
        return discover_ollama(agent.base_url, model or agent.model, key)
    return None


def requested_context(payload):
    options = (payload.get("extra_body") or {}).get("options")
    return positive_int(options.get("num_ctx")) if isinstance(options, dict) else None


def apply_output_budget(payload, budget):
    key = "max_completion_tokens" if "max_completion_tokens" in payload else "max_tokens"
    payload.pop("max_tokens" if key == "max_completion_tokens" else "max_completion_tokens", None)
    payload[key] = budget.effective_output_tokens


def tool_signature(call):
    import json

    def reject_constant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON argument key")
        return result

    args = json.loads(call.arguments, parse_constant=reject_constant, object_pairs_hook=unique_keys)
    return call.name, json.dumps(args, sort_keys=True, separators=(",", ":"))


def structured_format(payload):
    spec = payload.get("response_format")
    if not isinstance(spec, dict):
        spec = (payload.get("extra_body") or {}).get("response_format")
    if isinstance(spec, dict) and spec.get("type") in {"json_object", "json_schema"}:
        return spec
    return None


def valid_structured_output(content, spec):
    import json
    from jsonschema import SchemaError, ValidationError, validate
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        parsed = json.loads(content)
        if spec["type"] == "json_object":
            return isinstance(parsed, dict)
        validate(parsed, spec["json_schema"]["schema"], registry=Registry())
        return True
    except (KeyError, ValueError, TypeError, SchemaError, ValidationError, Unresolvable):
        return False


def valid_tool_batch(calls, tools, completed_ids=()):
    import json

    try:
        from jsonschema import ValidationError, SchemaError, validate
        from referencing import Registry
        from referencing.exceptions import Unresolvable
    except ImportError:
        logger.warning("ACE tool validation requires jsonschema")
        return False

    schemas = {tool["function"]["name"]: tool["function"].get("parameters", {})
               for tool in tools if tool.get("type") == "function"}
    seen = set(completed_ids)
    for call in calls:
        try:
            name, canonical_args = tool_signature(call)
            args = json.loads(canonical_args)
            if not call.id or call.id in seen or name not in schemas or not isinstance(args, dict):
                return False
            validate(args, schemas[name], registry=Registry())
            seen.add(call.id)
        except (ValueError, TypeError, AttributeError, ValidationError, SchemaError, Unresolvable):
            return False
    return True


def guarded_summary(agent, messages, output_limit):
    """Budget a toolless request and keep automatic compaction on the local model."""
    metadata = agent_ollama_context(agent)
    if metadata is None or agent._interrupt_requested:
        return None
    payload = agent._build_api_kwargs(messages)
    payload.pop("tools", None)
    payload.pop("tool_choice", None)
    payload.pop("response_format", None)
    apply_ollama_reasoning(payload, metadata, override=metadata.reduced_reasoning)
    inputs = dict(
        model=agent.model, provider=agent.provider,
        configured=agent._config_context_length, estimated_input=request_tokens(payload),
        requested_context=requested_context(payload),
        output_limit=min(output_limit, positive_int(agent.max_tokens) or output_limit),
        allow_smaller=True,
    )
    budget = assess_budget(agent._adaptive_context, metadata, **inputs)
    if budget.compression_required and metadata.runtime is None:
        metadata = probe_ollama_allocation(agent, metadata, payload["model"])
        budget = assess_budget(agent._adaptive_context, metadata, **inputs)
    logger.info("ACE_BUDGET_CHECK purpose=summary %s", budget)
    if budget.compression_required or agent._interrupt_requested:
        return None
    apply_output_budget(payload, budget)
    try:
        response = agent._interruptible_api_call(payload)
        if not agent._interrupt_requested and response.choices[0].finish_reason == "stop":
            return response
    except Exception as exc:
        logger.info("ACE_COMPRESSION_FAILED summary_error_type=%s", type(exc).__name__)
    return None


def apply_ollama_reasoning(payload, metadata, *, config=None, override=None):
    """Map declared model controls onto Ollama's OpenAI compatibility fields."""
    body = dict(payload.get("extra_body") or {})
    legacy_think = body.pop("think", None)
    payload["extra_body"] = body
    if override is not None:
        payload["reasoning_effort"] = override
        body.pop("reasoning_effort", None)
        body.pop("reasoning", None)
        return
    if "reasoning_effort" in payload or "reasoning_effort" in body or "reasoning" in body:
        return  # Explicit wire-level control takes priority.
    config = config if isinstance(config, dict) else {}
    effort = config.get("effort")
    if legacy_think is False or config.get("enabled") is False or effort == "none":
        if metadata.reduced_reasoning is not None:
            payload["reasoning_effort"] = metadata.reduced_reasoning
        else:
            logger.debug("ACE reasoning disable unavailable for this Ollama model")
    elif effort in metadata.thinking_values and isinstance(effort, str):
        payload["reasoning_effort"] = effort
    elif effort and metadata.thinking_values:
        logger.debug("ACE Ollama model uses its default thinking mode; named effort unsupported")


def probe_ollama_allocation(agent, metadata, model):
    """Warm a cold runner with a one-token, toolless compatibility request."""
    if agent._interrupt_requested:
        return metadata
    probe = {
        "model": model,
        "messages": [{"role": "user", "content": "OK"}],
        "max_tokens": 1,
    }
    apply_ollama_reasoning(probe, metadata, override=metadata.reduced_reasoning)
    budget = assess_budget(
        agent._adaptive_context, metadata, model=model, provider=agent.provider,
        configured=agent._config_context_length, output_limit=1,
        estimated_input=request_tokens(probe),
    )
    if budget.compression_required:
        return metadata
    try:
        agent._interruptible_api_call(probe)
    except Exception as exc:
        logger.info("ACE runtime probe failed error_type=%s", type(exc).__name__)
        return metadata
    if agent._interrupt_requested:
        return metadata
    return agent_ollama_context(agent, model) or metadata


def invalidate_ollama_metadata():
    _show.cache_clear()
