"""Count an Ollama text prompt without running inference or updating its KV cache."""

import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def _loopback_listeners():
    """Return IPv4 loopback listener ports and their kernel-reported Unix UIDs."""
    try:
        lines = Path("/proc/net/tcp").read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return {}
    listeners = {}
    for line in lines:
        fields = line.split()
        address, port = fields[1].split(":")
        if address == "0100007F" and fields[3] == "0A":
            listeners[int(port, 16)] = int(fields[7])
    return listeners


def _has_ipv6_listener(port):
    """Avoid redirecting a configured localhost endpoint to a peer on IPv4."""
    try:
        lines = Path("/proc/net/tcp6").read_text(encoding="ascii").splitlines()[1:]
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return any(
        fields[3] == "0A" and fields[1].endswith(f":{port:04X}")
        for fields in (line.split() for line in lines)
    )


def _native_messages(messages):
    """Translate the text-only Chat Completions messages that ACE can count."""
    result = []
    tool_names = {}
    for message in messages:
        role = message["role"]
        content = message.get("content")
        calls = message.get("tool_calls") or []
        if not isinstance(content, str) and not (content is None and calls):
            return None
        native = {"role": role, "content": content or ""}
        if message.get("reasoning"):
            native["thinking"] = message["reasoning"]
        if calls:
            native_calls = []
            for call in calls:
                function = call["function"]
                arguments = json.loads(function["arguments"])
                if not isinstance(arguments, dict):
                    return None
                tool_names[call["id"]] = function["name"]
                native_calls.append({
                    "id": call["id"],
                    "function": {"name": function["name"], "arguments": arguments},
                })
            native["tool_calls"] = native_calls
        if role == "tool":
            call_id = message.get("tool_call_id", "")
            native["tool_call_id"] = call_id
            native["tool_name"] = message.get("name") or tool_names.get(call_id, "")
        result.append(native)
    return result


def count_ollama_prompt(base_url, key, metadata, payload):
    """Render without truncation, then tokenize on the verified local runner.

    Ollama does not expose its llama.cpp tokenizer on the public API. Only
    send prompt text to a loopback listener owned by the Ollama API's Unix
    account whose runner reports the exact GGUF path from Ollama /api/show.
    """
    if not (metadata.runtime and metadata.llamacpp and metadata.model_path):
        return None
    endpoint = urlsplit(base_url)
    if (endpoint.scheme != "http" or endpoint.hostname not in {"localhost", "127.0.0.1"}
            or endpoint.path.rstrip("/") not in {"", "/v1"}):
        return None
    extra = payload.get("extra_body") or {}
    if payload.get("response_format") or any(
        name in extra for name in ("messages", "tools", "model", "response_format", "format", "think")
    ):
        return None
    try:
        messages = _native_messages(payload["messages"])
        if not messages:
            return None
        listeners = _loopback_listeners()
        port = endpoint.port or 80
        uid = listeners.get(port)
        if uid is None or (endpoint.hostname == "localhost" and _has_ipv6_listener(port)):
            return None
        reasoning = extra.get("reasoning", payload.get("reasoning"))
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
        effort = effort if effort is not None else extra.get("reasoning_effort", payload.get("reasoning_effort"))
        render_payload = {
            "model": payload["model"], "messages": messages, "tools": payload.get("tools") or [],
            "_debug_render_only": True, "truncate": False, "stream": False,
            "options": {"num_predict": 1},
        }
        if effort == "none":
            render_payload["think"] = False
        elif effort in metadata.thinking_values:
            render_payload["think"] = effort
        elif effort:
            # Unknown/default mappings depend on Ollama and the model.
            return None
        origin = f"http://127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        with httpx.Client(timeout=2, trust_env=False, follow_redirects=False) as client:
            for candidate, owner in listeners.items():
                if candidate == port or owner != uid:
                    continue
                runner = f"http://127.0.0.1:{candidate}"
                try:
                    models = client.get(f"{runner}/v1/models")
                    models.raise_for_status()
                    matches = any(
                        model.get("owned_by") == "llamacpp" and model.get("id") == metadata.model_path
                        and model.get("meta", {}).get("n_ctx") == metadata.runtime
                        for model in models.json().get("data", [])
                    )
                except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                    continue
                if not matches:
                    continue
                response = client.post(f"{origin}/api/chat", headers=headers, json=render_payload)
                response.raise_for_status()
                debug = response.json().get("_debug_info", {})
                rendered = debug.get("rendered_template")
                if not isinstance(rendered, str) or not rendered or debug.get("image_count"):
                    return None
                current = _loopback_listeners()
                if current.get(port) != uid or current.get(candidate) != uid:
                    return None
                counted = client.post(f"{runner}/tokenize", json={"content": rendered, "add_special": True})
                counted.raise_for_status()
                tokens = counted.json().get("tokens")
                return len(tokens) if isinstance(tokens, list) and tokens else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None
