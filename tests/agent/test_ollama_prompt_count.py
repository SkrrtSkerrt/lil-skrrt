import json

import httpx

from agent.context_budget import OllamaContext
from agent import ollama_prompt_count


def test_counts_full_rendered_prompt_on_the_matching_local_runner(monkeypatch):
    requests = []
    model_path = "/models/sha256-test"
    metadata = OllamaContext(65536, thinking_values=("high",), model_path=model_path, llamacpp=True)
    messages = [
        {"role": "user", "content": "Read the file."},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call-1", "function": {"name": "read_file", "arguments": '{"path":"notes.txt"}'},
        }]},
        {"role": "tool", "content": "notes", "tool_call_id": "call-1"},
    ]
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    client = httpx.Client

    def handle(request):
        requests.append((request.url.port, request.url.path))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{
                "id": model_path, "owned_by": "llamacpp", "meta": {"n_ctx": 65536},
            }]})
        if request.url.path == "/api/chat":
            body = json.loads(request.content)
            assert body["truncate"] is False
            assert body["_debug_render_only"] is True
            assert body["think"] == "high"
            assert body["tools"] == tools
            assert body["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"path": "notes.txt"}
            assert body["messages"][2]["tool_name"] == "read_file"
            return httpx.Response(200, json={"_debug_info": {"rendered_template": "rendered"}})
        assert request.url.path == "/tokenize"
        assert json.loads(request.content) == {"content": "rendered", "add_special": True}
        return httpx.Response(200, json={"tokens": [1, 2, 3]})

    monkeypatch.setattr(ollama_prompt_count, "_loopback_listeners", lambda: {11434: 123, 23456: 456, 34567: 123})
    monkeypatch.setattr(ollama_prompt_count.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handle),
    ))
    count = ollama_prompt_count.count_ollama_prompt(
        "http://127.0.0.1:11434/v1", "", metadata, {
            "model": "test", "messages": messages, "tools": tools, "reasoning_effort": "high",
        },
    )
    assert count == 3
    assert requests == [(34567, "/v1/models"), (11434, "/api/chat"), (34567, "/tokenize")]


def test_unverified_socket_owner_produces_no_count(monkeypatch):
    metadata = OllamaContext(65536, model_path="/models/test", llamacpp=True)
    monkeypatch.setattr(ollama_prompt_count, "_loopback_listeners", lambda: {11434: 123, 23456: 456})
    assert ollama_prompt_count.count_ollama_prompt("http://127.0.0.1:11434/v1", "", metadata, {
        "model": "test", "messages": [{"role": "user", "content": "test"}],
    }) is None
