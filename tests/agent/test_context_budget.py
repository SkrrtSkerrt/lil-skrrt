from types import SimpleNamespace

import pytest

from agent.context_budget import (
    ContextSettings, OllamaContext, assess_budget, classify_truncation,
    continuation_suffix, preflight_prompt_tokens, prompt_usage, request_tokens,
)


def budget(tokens, metadata=OllamaContext(65536, 131072), **kwargs):
    return assess_budget(ContextSettings(), metadata, model="local-model",
                         provider="custom", estimated_input=tokens, **kwargs)


def test_reproduced_saturation_reserves_generation():
    unsafe = budget(64222, configured=65536, output_limit=65536)
    assert unsafe.available_output_tokens == 0
    assert unsafe.required_tokens_to_reclaim == 8926
    assert unsafe.compression_required
    rebuilt = budget(55296, configured=65536, output_limit=65536)
    assert rebuilt.effective_output_tokens == 8192
    assert not rebuilt.compression_required


@pytest.mark.parametrize("capacity", [1, 512, 4096, 32768, 65536])
def test_context_boundaries(capacity):
    for tokens in [0, capacity // 2, capacity, capacity * 10]:
        result = budget(tokens, OllamaContext(capacity, 131072), allow_smaller=True)
        if result.effective_output_tokens:
            assert tokens + result.effective_output_tokens + result.safety_margin <= capacity
        else:
            assert result.compression_required


def test_precedence_and_explicit_small_output():
    b = budget(100, OllamaContext(8192, 131072), configured=65536,
               requested_context=16384, output_limit=128)
    assert b.effective_context_capacity == 8192
    assert b.effective_output_tokens == 128
    assert budget(100, OllamaContext(advertised=131072)).effective_context_capacity == 4096
    assert ContextSettings.from_config({"max_recovery_attempts": -1}).max_recovery_attempts == 5


def test_large_tool_schema_is_budgeted():
    payload = {"messages": [{"role": "user", "content": "hi"}],
               "tools": [{"function": {"description": "t" * 250000}}]}
    assert budget(request_tokens(payload)).compression_required


def test_usage_counts_cached_tokens_once():
    assert prompt_usage(SimpleNamespace(
        prompt_tokens=1300, prompt_tokens_details={"cached_tokens": 1000},
    )) == 1300
    assert prompt_usage(SimpleNamespace(input_tokens=300, cache_read_input_tokens=1000)) == 1300
    assert prompt_usage(None) is None


@pytest.mark.parametrize(("data", "expected"), [
    (dict(prompt=64222, completion=1313), "CONTEXT_SATURATED"),
    (dict(prompt=100, completion=8192), "OUTPUT_LIMIT_REACHED"),
    (dict(prompt=64222, completion=1313, interrupted=True), "NETWORK_STREAM_INTERRUPTED"),
    (dict(tool_calls=True), "TRUNCATED_TOOL_CALL"),
    (dict(invalid_tools=True), "INVALID_STRUCTURED_OUTPUT"),
    (dict(reasoning_only=True), "REASONING_BUDGET_EXHAUSTED"),
    (dict(suspicious=True), "SUSPICIOUS_STOP"),
    ({}, "UNKNOWN_TRUNCATION"),
])
def test_truncation_classification(data, expected):
    assert classify_truncation(budget=budget(100), **data) == expected


def test_overlap_leaves_short_repetition_and_code_intact():
    repeated = "A detailed section of prose containing enough context to recognise a repeated prefix. " * 2 + "\n\n"
    assert continuation_suffix("opening\n" + repeated, repeated + "next") == "next"
    assert continuation_suffix("repeat\n\n", "repeat\n\nnext") == "repeat\n\nnext"
    assert continuation_suffix("```\n" + repeated, repeated + "next") == repeated + "next"


def test_tokenized_budget_can_replace_a_conservative_estimate():
    measured = budget(55000, actual_prompt=55000)
    assert measured.effective_output_tokens == 8192
    assert measured.actual_prompt_tokens == 55000
    assert measured.token_estimation_confidence == "tokenized"
    assert budget(58570).compression_required


def test_dense_input_triggers_preflight_when_the_character_estimate_is_low(monkeypatch):
    agent = SimpleNamespace(
        _config_context_length=65536, _adaptive_context=ContextSettings(),
        base_url="http://127.0.0.1:11434/v1", api_key="",
    )
    metadata = OllamaContext(65536, model_path="/models/test", llamacpp=True)
    monkeypatch.setattr("agent.ollama_prompt_count.count_ollama_prompt", lambda *_: 51000)
    payload = {"messages": [{"role": "user", "content": "界" * 17000}]}
    assert request_tokens(payload) < 10000
    assert preflight_prompt_tokens(agent, metadata, payload, request_tokens(payload), 8192) == 51000


def test_long_output_uses_verified_headroom_and_honors_an_explicit_cap():
    measured = budget(49151, actual_prompt=49151, long_output=True)
    assert measured.effective_output_tokens == 14337
    assert 49151 + measured.effective_output_tokens + measured.safety_margin == 65536
    assert budget(49151, actual_prompt=49151, long_output=True, output_limit=9000).effective_output_tokens == 9000
    assert budget(49151, long_output=True).effective_output_tokens == 8192
    assert budget(62000, actual_prompt=62000, long_output=True).compression_required


@pytest.mark.parametrize("retry_finish", ["stop", "length"])
def test_guarded_compaction_retries_once_without_tools_and_never_accepts_partial(monkeypatch, retry_finish):
    from unittest.mock import Mock

    from agent.context_budget import guarded_summary

    first = SimpleNamespace(choices=[SimpleNamespace(finish_reason="length")])
    retry = SimpleNamespace(choices=[SimpleNamespace(finish_reason=retry_finish)])
    agent = SimpleNamespace(
        model="local-test", provider="custom", base_url="http://localhost:11434/v1", api_mode="chat_completions",
        api_key="", _adaptive_context=ContextSettings(), _config_context_length=65536,
        _interrupt_requested=False, max_tokens=5000,
        _build_api_kwargs=lambda messages: {
            "model": "local-test", "messages": messages, "tools": [{"function": {"name": "tool"}}],
            "extra_body": {"tool_choice": "auto"},
        },
        _interruptible_api_call=Mock(side_effect=[first, retry]),
    )
    monkeypatch.setattr("agent.context_budget.discover_ollama", lambda *_: OllamaContext(65536))
    messages = [{"role": "user", "content": "Summarize the completed work."}]
    result = guarded_summary(agent, messages, 2600, retry_on_length=True)
    assert result is (retry if retry_finish == "stop" else None)
    payloads = [call.args[0] for call in agent._interruptible_api_call.call_args_list]
    assert [p["max_tokens"] for p in payloads] == [2600, 5000]
    assert all("tools" not in p and "tool_choice" not in p["extra_body"] for p in payloads)
    assert "concise, complete handoff" in payloads[1]["messages"][-1]["content"]
    assert messages == [{"role": "user", "content": "Summarize the completed work."}]
