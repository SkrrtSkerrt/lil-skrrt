from types import SimpleNamespace

import pytest

from agent.context_budget import (
    ContextSettings, OllamaContext, assess_budget, classify_truncation,
    continuation_suffix, prompt_usage, request_tokens,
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
