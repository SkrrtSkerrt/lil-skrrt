import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.context_budget import ContextSettings, OllamaContext
from hermes_constants import PARTIAL_STREAM_STUB_ID
from run_agent import AIAgent


@pytest.fixture
def local_agent(monkeypatch):
    schema = {"type": "function", "function": {"name": "example", "description": "Example",
              "parameters": {"type": "object", "required": ["item"],
                             "properties": {"item": {"type": "string"}}}}}
    with (patch("run_agent.get_tool_definitions", return_value=[schema]),
          patch("run_agent.check_toolset_requirements", return_value={}),
          patch("run_agent.OpenAI")):
        agent = AIAgent(model="local-model", api_key="test-key",
                        base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True)
    agent.client = MagicMock()
    agent.provider = "custom"
    agent.api_mode = "chat_completions"
    agent.base_url = "http://127.0.0.1:11434/v1"
    agent._cached_system_prompt = "System"
    agent._adaptive_context = ContextSettings()
    agent.compression_enabled = True
    agent.tool_delay = 0
    agent.save_trajectories = False
    agent._interruptible_api_call = MagicMock()
    agent._cleanup_task_resources = MagicMock()
    agent._persist_session = MagicMock()
    monkeypatch.setattr("agent.context_budget.discover_ollama",
                        lambda *_: OllamaContext(65536, 131072, thinking_values=(False, True)))
    return agent


def response(content=None, finish="stop", *, prompt=100, completion=100,
             reasoning=None, calls=None, response_id="test"):
    return SimpleNamespace(
        id=response_id, choices=[SimpleNamespace(
            finish_reason=finish, message=SimpleNamespace(
                content=content, tool_calls=calls, reasoning_content=reasoning,
            ),
        )],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion,
                              total_tokens=prompt + completion),
    )


def tool_call(arguments, call_id="one"):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name="example", arguments=arguments))


def test_short_history_large_tool_result_is_rebuilt_before_dispatch(local_agent, monkeypatch):
    history = [
        {"role": "user", "content": "Use the previous result"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "old", "type": "function", "function": {"name": "example", "arguments": "{}"}},
        ]},
        {"role": "tool", "content": "x" * 215000, "tool_call_id": "old"},
    ]
    compress = MagicMock(side_effect=lambda agent, messages, *args, **kwargs: (
        [dict(m, content="Persisted output reference") if m["role"] == "tool" else m
         for m in messages], "System", True,
    ))
    monkeypatch.setattr("agent.conversation_compression.adaptive_compress_context", compress)
    local_agent._interruptible_api_call.return_value = response("Done.")
    outcome = local_agent.run_conversation("Finish the task", conversation_history=history)
    assert outcome["completed"]
    compress.assert_called_once()
    local_agent._interruptible_api_call.assert_called_once()
    payload = local_agent._interruptible_api_call.call_args.args[0]
    assert payload["max_tokens"] == 8192
    assert any(m["content"] == "Persisted output reference" for m in payload["messages"])


def test_failed_compression_blocks_dispatch_and_preserves_original(local_agent):
    text = "x" * 220000
    outcome = local_agent.run_conversation(text)
    assert not outcome["completed"]
    assert outcome["messages"][0]["content"] == text
    local_agent._interruptible_api_call.assert_not_called()


def test_rendered_prompt_count_preserves_output_allowance(local_agent, monkeypatch):
    monkeypatch.setattr("agent.conversation_loop.preflight_prompt_tokens", lambda *_, **__: 55000)
    local_agent._interruptible_api_call.return_value = response("Finished.", prompt=55000)
    outcome = local_agent.run_conversation("x" * 195000)
    assert outcome["completed"]
    assert local_agent._interruptible_api_call.call_args.args[0]["max_tokens"] == 8192


def test_protected_overflow_never_invokes_compressor(local_agent, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.conversation_loop.preflight_prompt_tokens", lambda *_, **__: 69000)
    compress = MagicMock()
    monkeypatch.setattr(local_agent.context_compressor, "compress", compress)
    outcome = local_agent.run_conversation("Protected request")
    assert outcome["turn_exit_reason"] == "ace_context_pressure"
    assert "69,000 counted input tokens" in outcome["final_response"]
    local_agent._interruptible_api_call.assert_not_called()
    compress.assert_not_called()
    recovery = tmp_path / "ace" / "recovery" / f"{outcome['recovery_id']}.json"
    checkpoint = json.loads(recovery.read_text())
    assert checkpoint["request_text"] == "Protected request"
    assert "fresh context" in checkpoint["handoff"]
    assert "Handoff saved" in outcome["error"]
    assert outcome["rollover_recovery_id"] == outcome["recovery_id"]


@pytest.mark.parametrize("summary_outcome", ["valid", "length", "invalid"])
def test_context_pressure_handoff_summarises_progress_or_preserves_fallback(
    local_agent, monkeypatch, tmp_path, summary_outcome,
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    prompt_counts = iter((1000, 61567))
    monkeypatch.setattr(
        "agent.conversation_loop.preflight_prompt_tokens",
        lambda *_, **__: next(prompt_counts),
    )
    monkeypatch.setattr("agent.context_budget.preflight_prompt_tokens", lambda *_, **__: 1000)
    tool = MagicMock(return_value="private checkpoint artifact")
    monkeypatch.setattr("run_agent.handle_function_call", tool)
    apply_summary = response(
        "Answer instead of a handoff." if summary_outcome == "invalid" else (
            "Goal: Inspect the files.\nCompleted: Verified the artifact.\nNext: Continue with the next file."
        ),
        finish="length" if summary_outcome == "length" else "stop",
    )
    local_agent._interruptible_api_call.side_effect = [
        response(finish="tool_calls", calls=[tool_call('{"item":"artifact"}')]),
        apply_summary,
        apply_summary,
    ]

    outcome = local_agent.run_conversation("Finish inspecting the files")

    assert outcome["turn_exit_reason"] == "ace_context_pressure"
    tool.assert_called_once()
    calls = local_agent._interruptible_api_call.call_args_list
    assert len(calls) == (3 if summary_outcome == "length" else 2)
    for call in calls[1:]:
        payload = call.args[0]
        assert "tools" not in payload
        assert "private checkpoint artifact" in payload["messages"][-1]["content"]
    recovery = tmp_path / "ace" / "recovery" / f"{outcome['recovery_id']}.json"
    checkpoint = json.loads(recovery.read_text())
    assert checkpoint["request_text"] == "Finish inspecting the files"
    assert checkpoint["tool_results"][0]["content"] == "private checkpoint artifact"
    assert checkpoint["tool_outcomes_unknown"] == []
    if summary_outcome == "valid":
        assert "Continue with the next file." in checkpoint["handoff"]
        assert "private checkpoint artifact" in checkpoint["handoff"]
    else:
        assert "private checkpoint artifact" in checkpoint["handoff"]
        assert "Continue with the next file." not in checkpoint["handoff"]
    trace = (tmp_path / "ace" / "traces" / recovery.name).read_text()
    assert "private checkpoint artifact" not in trace


@pytest.mark.parametrize("network", [False, True])
def test_continuation_preserves_partial_without_compression(local_agent, network):
    local_agent._interruptible_api_call.side_effect = [
        response("First part, ", "length", completion=8192,
                 response_id=PARTIAL_STREAM_STUB_ID if network else "test"),
        response("continued."),
    ]
    outcome = local_agent.run_conversation("Write prose")
    assert outcome["completed"]
    assert outcome["final_response"] == "First part, continued."
    assert outcome["messages"][-1]["content"] == "First part, continued."
    assert not any("Response tail:" in (m.get("content") or "") for m in outcome["messages"])
    assert local_agent._interruptible_api_call.call_count == 2


@pytest.mark.parametrize(("content", "reasoning"), [("<think>thinking", None), (None, "thinking")])
def test_reasoning_exhaustion_uses_single_temporary_override(local_agent, content, reasoning):
    local_agent._interruptible_api_call.side_effect = [
        response(content, "length", reasoning=reasoning, completion=8192),
        response(content, "length", reasoning=reasoning, completion=8192),
    ]
    outcome = local_agent.run_conversation("Answer")
    assert outcome["partial"]
    first, second = local_agent._interruptible_api_call.call_args_list
    assert first.args[0].get("reasoning_effort") != "none"
    assert second.args[0]["reasoning_effort"] == "none"
    local_agent._interruptible_api_call.reset_mock(side_effect=True)
    local_agent._interruptible_api_call.return_value = response("Done.")
    assert local_agent.run_conversation("Another task")["completed"]
    assert local_agent._interruptible_api_call.call_args.args[0].get("reasoning_effort") != "none"


def test_bad_tool_arguments_do_not_execute_and_valid_regeneration_proceeds(local_agent):
    local_agent._interruptible_api_call.side_effect = [
        response(finish="tool_calls", calls=[tool_call('{"item":')]),
        response(finish="tool_calls", calls=[tool_call('{"item":"ok"}')]),
        response("Done."),
    ]
    def record_result(assistant, messages, *_):
        messages.append({"role": "tool", "content": "ok", "tool_call_id": assistant.tool_calls[0].id})
    local_agent._execute_tool_calls = MagicMock(side_effect=record_result)
    assert local_agent.run_conversation("Use the example tool")["completed"]
    local_agent._execute_tool_calls.assert_called_once()


def test_cancellation_during_reclamation_blocks_followup(local_agent, monkeypatch):
    def cancel(agent, messages, *args, **kwargs):
        agent._interrupt_requested = True
        return messages, "System", False
    monkeypatch.setattr("agent.conversation_compression.adaptive_compress_context", cancel)
    result = local_agent.run_conversation("x" * 220000)
    assert result["interrupted"]
    assert not result["completed"]
    local_agent._interruptible_api_call.assert_not_called()


def test_reported_saturation_requires_recalculation(local_agent):
    local_agent._adaptive_context = ContextSettings(max_recovery_attempts=2)
    local_agent._interruptible_api_call.side_effect = [
        response("A first piece, ", "length", prompt=64222, completion=1313),
        response("more work, ", "length", prompt=64304, completion=1232),
        response("still incomplete", "length", prompt=64338, completion=1198),
    ]
    outcome = local_agent.run_conversation("Write a response")
    assert outcome["partial"]
    assert not outcome["completed"]
    assert "A first piece," in outcome["final_response"]
    assert outcome["rollover_recovery_id"] == outcome["recovery_id"]
    calls = local_agent._interruptible_api_call.call_args_list
    assert len(calls) == 3
    assert calls[0].args[0]["tools"]
    assert all("tools" not in call.args[0] for call in calls[1:])


@pytest.mark.parametrize("finish,response_id", [("content_filter", "test"), ("length", PARTIAL_STREAM_STUB_ID)])
def test_exhausted_non_length_cutoff_has_no_automatic_handoff(local_agent, finish, response_id):
    local_agent._adaptive_context = ContextSettings(max_recovery_attempts=0)
    local_agent._interruptible_api_call.return_value = response("Partial text", finish, response_id=response_id)

    outcome = local_agent.run_conversation("Write a response")

    assert outcome["partial"]
    assert outcome["recovery_id"]
    assert outcome["rollover_recovery_id"] is None


def test_verified_runtime_changes_with_model(local_agent, monkeypatch):
    observed = []
    def discover(url, model, key):
        observed.append(model)
        return OllamaContext(65536 if model == "local-model" else 4096, 131072)
    monkeypatch.setattr("agent.context_budget.discover_ollama", discover)
    local_agent._interruptible_api_call.return_value = response("Done.")
    assert local_agent.run_conversation("One")["completed"]
    local_agent.model = "smaller"
    assert local_agent.run_conversation("Two")["completed"]
    first, second = local_agent._interruptible_api_call.call_args_list
    assert first.args[0]["max_tokens"] == 8192
    assert second.args[0]["max_tokens"] == 2048
    assert observed[-1] == "smaller"


def test_compression_that_increases_size_stops(local_agent, monkeypatch):
    def worsen(agent, messages, *args, **kwargs):
        return [*messages, {"role": "assistant", "content": "y" * 10000}], "System", True
    attempt = MagicMock(side_effect=worsen)
    monkeypatch.setattr("agent.conversation_compression.adaptive_compress_context", attempt)
    outcome = local_agent.run_conversation("x" * 220000)
    assert not outcome["completed"]
    attempt.assert_called_once()
    local_agent._interruptible_api_call.assert_not_called()


def test_streamed_prefix_is_not_resent_on_continuation(local_agent):
    chunks = []
    local_agent.stream_delta_callback = chunks.append
    def first_attempt(*args, **kwargs):
        chunks.append("First part, ")
        return response("First part, ", "length", completion=8192)
    local_agent._interruptible_streaming_api_call = MagicMock(side_effect=first_attempt)
    local_agent._interruptible_api_call.return_value = response("continued.")
    outcome = local_agent.run_conversation("Write prose")
    assert outcome["completed"]
    assert "".join(chunks) == outcome["final_response"] == "First part, continued."


def test_builtin_compression_rebuilds_request(local_agent):
    history = [
        {"role": "user", "content": "Initial goal"},
        {"role": "assistant", "content": "Initial answer"},
        {"role": "user", "content": "Start history"},
        {"role": "assistant", "content": "ledger " * 32000},
        {"role": "user", "content": "Continue history"},
        {"role": "assistant", "content": "Record total is 12."},
    ]
    local_agent._interruptible_api_call.side_effect = [
        response("## Active Task\nTrack total.\n## Progress\nThe record total is 12."),
        response("The total is 12."),
    ]
    outcome = local_agent.run_conversation("Report the total", conversation_history=history)
    assert outcome["completed"]
    summary, rebuilt = [call.args[0] for call in local_agent._interruptible_api_call.call_args_list]
    assert not summary.get("tools")
    assert rebuilt["tools"]
    assert any("Report the total" in (m.get("content") or "") for m in rebuilt["messages"])
    assert all(len(m.get("content") or "") < 10000 for m in rebuilt["messages"])


def test_bad_structured_output_is_regenerated(local_agent):
    import json

    build = local_agent._build_api_kwargs
    local_agent._build_api_kwargs = lambda messages: {
        **build(messages), "response_format": {"type": "json_object"},
    }
    local_agent._interruptible_api_call.side_effect = [
        response('{"answer":', finish="stop"),
        response('{"answer":42}'),
    ]
    outcome = local_agent.run_conversation("Answer in JSON")
    assert outcome["completed"]
    assert json.loads(outcome["final_response"]) == {"answer": 42}
    assert local_agent._interruptible_api_call.call_count == 2


def test_runner_can_be_reprobed_after_it_unloads_mid_turn(local_agent, monkeypatch):
    cold = OllamaContext(advertised=131072)
    warm = OllamaContext(65536, 131072)
    probe = MagicMock(return_value=warm)
    monkeypatch.setattr("agent.context_budget.discover_ollama", lambda *_: cold)
    monkeypatch.setattr("agent.conversation_loop.probe_ollama_allocation", probe)
    compact = MagicMock(side_effect=AssertionError("runner eviction is not context pressure"))
    monkeypatch.setattr("agent.conversation_compression.adaptive_compress_context", compact)
    local_agent._interruptible_api_call.side_effect = [
        response(finish="tool_calls", calls=[tool_call('{"item":"ok"}')]),
        response("Done."),
    ]

    def record_result(assistant, messages, *_):
        messages.append({"role": "tool", "content": "ok", "tool_call_id": assistant.tool_calls[0].id})

    local_agent._execute_tool_calls = MagicMock(side_effect=record_result)
    result = local_agent.run_conversation("Use the example tool.\n" + "orchard inventory " * 3500)
    assert result["completed"]
    assert probe.call_count == 2
    compact.assert_not_called()
    assert all(call.args[0]["max_tokens"] == 8192
               for call in local_agent._interruptible_api_call.call_args_list)


def test_unverified_runner_probe_does_not_allow_oversized_dispatch(local_agent, monkeypatch):
    cold = OllamaContext(advertised=131072)
    probe = MagicMock(return_value=cold)
    monkeypatch.setattr("agent.context_budget.discover_ollama", lambda *_: cold)
    monkeypatch.setattr("agent.conversation_loop.probe_ollama_allocation", probe)
    smaller = [{"role": "user", "content": "orchard inventory " * 3000}]
    monkeypatch.setattr("agent.conversation_compression.adaptive_compress_context",
                        lambda _, messages, *args, **kwargs: (smaller, "System", True) if messages is not smaller
                        else (messages, "System", False))
    result = local_agent.run_conversation("orchard inventory " * 3500)
    assert result["failed"]
    assert probe.call_count == 1
    local_agent._interruptible_api_call.assert_not_called()


def test_ace_compacts_completed_tools_during_the_first_user_turn(local_agent):
    from agent.context_compressor import ACTIVE_TURN_SUMMARY_PREFIX

    task = "Inventory the orchard records and report the result."
    completed_calls = []
    rebuilt_payloads = []
    summarizer_calls = []

    def fake_model(payload):
        if not payload.get("tools"):
            summarizer_calls.append(payload)
            return response("## Progress\nReviewed earlier records. Continue from the latest result.")
        if summarizer_calls:
            rebuilt_payloads.append(payload)
            return response("The orchard inventory is complete.")
        index = len(completed_calls)
        return response(
            finish="tool_calls",
            calls=[tool_call(f'{{"item":"record {index}"}}', f"call_{index}")],
        )

    def record_result(message, messages, *_):
        call = message.tool_calls[0]
        completed_calls.append(call.id)
        messages.append({
            "role": "tool",
            "name": "example",
            "tool_call_id": call.id,
            "content": "Orchard record entry. " * 850,
        })

    local_agent._interruptible_api_call.side_effect = fake_model
    local_agent._execute_tool_calls = MagicMock(side_effect=record_result)
    result = local_agent.run_conversation(task)

    assert result["completed"]
    assert len(summarizer_calls) == 1
    assert len(rebuilt_payloads) == 1
    messages = rebuilt_payloads[0]["messages"]
    assert any(m["role"] == "user" and m["content"] == task for m in messages)
    assert any(ACTIVE_TURN_SUMMARY_PREFIX in (m.get("content") or "") for m in messages)
    calls = {call["id"] for m in messages for call in m.get("tool_calls", [])}
    results = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
    assert calls == results
    assert completed_calls[-1] in results
    assert 0 < len(results) < len(completed_calls)
    assert len(completed_calls) == len(set(completed_calls))


def test_long_output_keeps_one_tool_execution_and_merges_a_verified_checkpoint(local_agent, monkeypatch):
    local_agent._adaptive_context = ContextSettings(long_output=True)
    monkeypatch.setattr("agent.conversation_loop.preflight_prompt_tokens", lambda *_, **__: 49000)
    chunks = []
    local_agent.stream_delta_callback = chunks.append
    completed = "## First\n\n" + "The first verified paragraph contains the details already delivered. " * 3 + "\n\n"
    remainder = "## Second\n\nThe remaining section finishes the answer."
    local_agent._interruptible_api_call.side_effect = [
        response(finish="tool_calls", calls=[tool_call('{"item":"ok"}')]),
        response(completed + "Discarded fragment", finish="length", completion=14488),
        response(completed + remainder),
    ]
    executor = MagicMock()
    monkeypatch.setattr(local_agent, "_execute_tool_calls", executor)
    outcome = local_agent.run_conversation("Perform the task and write a long answer.")
    assert outcome["completed"]
    assert outcome["final_response"] == completed + remainder
    assert "".join(chunk for chunk in chunks if chunk is not None).lstrip() == outcome["final_response"]
    assert outcome["messages"][-1]["content"] == outcome["final_response"]
    executor.assert_called_once()
    calls = [call.args[0] for call in local_agent._interruptible_api_call.call_args_list]
    assert calls[1]["max_tokens"] == 14488
    assert calls[2]["tool_choice"] == "none"
    assert calls[2]["tools"] == calls[1]["tools"]
    assert calls[2]["messages"][-2]["content"] == completed


def test_long_output_regenerates_an_unclosed_fence_before_publishing(local_agent):
    local_agent._adaptive_context = ContextSettings(long_output=True)
    chunks = []
    local_agent.stream_delta_callback = chunks.append
    final = "```python\nvalue = 1\n```"
    local_agent._interruptible_api_call.side_effect = [
        response("```python\nvalue =", finish="length"),
        response(final),
    ]
    outcome = local_agent.run_conversation("Return a fenced Python snippet")
    assert outcome["completed"]
    assert outcome["final_response"] == final
    assert "".join(chunks) == final
    assert local_agent._interruptible_api_call.call_args.args[0]["tool_choice"] == "none"


def test_structured_recovery_preserves_an_unvalidated_draft_as_partial(local_agent):
    local_agent._adaptive_context = ContextSettings(max_recovery_attempts=1)
    build = local_agent._build_api_kwargs
    local_agent._build_api_kwargs = lambda messages: {
        **build(messages), "response_format": {"type": "json_object"},
    }
    local_agent._interruptible_api_call.side_effect = [
        response('{"value":"unfinished', finish="length"),
        response('{"value":', finish="length"),
    ]
    outcome = local_agent.run_conversation("Return JSON")
    assert not outcome["completed"]
    assert outcome["partial"]
    assert outcome["final_response"] == '{"value":"unfinished'


def test_long_output_refuses_a_new_tool_action_during_recovery(local_agent, monkeypatch):
    local_agent._adaptive_context = ContextSettings(long_output=True)
    local_agent._interruptible_api_call.side_effect = [
        response(finish="tool_calls", calls=[tool_call('{"item":"ok"}')]),
        response("Completed paragraph.\n\nUnfinished next", finish="length", completion=8192),
        response(finish="tool_calls", calls=[tool_call('{"item":"different"}', call_id="new-id")]),
    ]
    executor = MagicMock()
    monkeypatch.setattr(local_agent, "_execute_tool_calls", executor)
    outcome = local_agent.run_conversation("Use the tool and write the answer.")
    assert outcome["partial"]
    assert not outcome["completed"]
    assert outcome["final_response"] == "Completed paragraph.\n\nUnfinished next"
    executor.assert_called_once()


def test_repeated_checkpoint_returns_partial_instead_of_claiming_completion(local_agent):
    local_agent._adaptive_context = ContextSettings(long_output=True)
    checkpoint = "Prior completed paragraph with information already accepted. " * 3 + "\n\n"
    local_agent._interruptible_api_call.side_effect = [
        response(checkpoint + "Unfinished next paragraph", finish="length", completion=8192),
        response(checkpoint),
    ]
    outcome = local_agent.run_conversation("Write the complete report.")
    assert not outcome["completed"]
    assert outcome["partial"]
    assert outcome["final_response"] == checkpoint + "Unfinished next paragraph"
    assert local_agent._interruptible_api_call.call_count == 2


@pytest.mark.parametrize(("counted", "fits"), [(63486, True), (63487, True), (63488, False)])
def test_exact_runtime_boundary_keeps_safety_margin(local_agent, monkeypatch, counted, fits):
    local_agent.max_tokens = 1
    monkeypatch.setattr("agent.conversation_loop.preflight_prompt_tokens", lambda *_, **__: counted)
    local_agent._interruptible_api_call.return_value = response("OK")
    outcome = local_agent.run_conversation("Keep all protected input.")
    assert outcome["completed"] is fits
    if fits:
        local_agent._interruptible_api_call.assert_called_once()
        assert local_agent._interruptible_api_call.call_args.args[0]["max_tokens"] == 1
    else:
        assert outcome["turn_exit_reason"] == "ace_context_pressure"
        assert outcome["api_calls"] == 0
        local_agent._interruptible_api_call.assert_not_called()


def test_flight_recorder_saves_tool_result_and_output_before_next_dispatch(local_agent, monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    local_agent._adaptive_context = ContextSettings(long_output=True, flight_recorder=True)
    tool = MagicMock(return_value="private tool content")
    monkeypatch.setattr("run_agent.handle_function_call", tool)
    prefix = "Private accepted paragraph.\n\n"

    def interrupt_during_continuation(payload):
        recorder = local_agent._ace_flight
        checkpoint = json.loads(recorder.checkpoint_path.read_text())
        assert checkpoint["status"] == "running"
        assert checkpoint["accepted_text"] == prefix
        assert checkpoint["unfinished_text"] == "Unfinished private sentence"
        assert checkpoint["tool_results"][0]["content"] == "private tool content"
        assert checkpoint["tool_outcomes_unknown"] == []
        assert payload["tool_choice"] == "none"
        raise InterruptedError()

    replies = iter([
        response(finish="tool_calls", calls=[tool_call('{"item":"private argument"}')]),
        response(prefix + "Unfinished private sentence", finish="length", completion=8192),
        None,
    ])

    def dispatch(payload):
        reply = next(replies)
        return reply if reply is not None else interrupt_during_continuation(payload)
    local_agent._interruptible_api_call.side_effect = dispatch

    outcome = local_agent.run_conversation("Private original request")
    tool.assert_called_once()
    assert outcome["partial"]
    saved = tmp_path / "ace" / "recovery" / f"{outcome['recovery_id']}.json"
    checkpoint = json.loads(saved.read_text())
    assert checkpoint["status"] == "interrupted"
    assert checkpoint["request_text"] == "Private original request"
    assert saved.stat().st_mode & 0o777 == 0o600
    trace = (tmp_path / "ace" / "traces" / saved.name).read_text()
    assert "private" not in trace.lower()
    assert {"preflight", "dispatch", "tool_result", "truncation", "turn_end"} <= {
        event["event"] for event in json.loads(trace)["events"]
    }



def test_ace_archives_medium_results_on_resumed_turn_and_keeps_tool_pairs(local_agent, monkeypatch, tmp_path):
    from pathlib import Path

    from tools.file_tools import READ_FILE_SCHEMA

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    schema = {"type": "function", "function": READ_FILE_SCHEMA}
    local_agent.tools.append(schema)
    local_agent.valid_tool_names.add("read_file")
    history = []
    original = "Orchard ledger entry. " * 1100
    assert len(original) < 32768
    for index in range(6):
        call_id = f"old-{index}"
        history.extend([
            {"role": "user", "content": "Review the next orchard ledger."},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": "example", "arguments": '{"item":"ledger"}'},
            }]},
            {"role": "tool", "tool_call_id": call_id, "name": "example", "content": original},
        ])
    request = "Keep this source verbatim for the answer. " + "orchard notes " * 4400
    local_agent._interruptible_api_call.return_value = response("Complete.")
    outcome = local_agent.run_conversation(request, conversation_history=history)
    assert outcome["completed"]
    local_agent._interruptible_api_call.assert_called_once()
    payload = local_agent._interruptible_api_call.call_args.args[0]
    assert payload["max_tokens"] == 8192
    assert any(message.get("content") == request.rstrip() for message in payload["messages"])
    result_messages = {m["tool_call_id"]: m for m in payload["messages"] if m["role"] == "tool"}
    calls = {call["id"] for m in payload["messages"] for call in m.get("tool_calls", [])}
    assert calls == set(result_messages) == {f"old-{i}" for i in range(6)}
    assert result_messages["old-5"]["content"] == original.rstrip()
    archives = [
        Path(m["content"].split("Full output saved to: ", 1)[1].splitlines()[0])
        for m in result_messages.values() if "Full output saved to: " in m["content"]
    ]
    assert len(archives) >= 2
    assert all(path.read_text() == original and path.stat().st_mode & 0o777 == 0o600 for path in archives)
