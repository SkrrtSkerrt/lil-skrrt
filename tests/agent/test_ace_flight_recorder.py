import json
from types import SimpleNamespace

from agent.ace_flight_recorder import ACEFlightRecorder


def test_in_progress_checkpoint_marks_tool_outcomes_unknown_until_they_are_recorded(tmp_path):
    recorder = ACEFlightRecorder(tmp_path, "test-session", "private task")
    recorder.dispatch(streaming=True)
    recorder.delta("reasoning")
    recorder.delta("visible", "private draft")
    recorder.tools_started([SimpleNamespace(id="finished"), SimpleNamespace(id="in-flight")])
    recorder.tool_result({"role": "tool", "tool_call_id": "finished", "content": "private result"})
    # Read the on-disk snapshot without finalizing the recorder, as after a crash.
    saved = json.loads(recorder.checkpoint_path.read_text())
    assert saved["status"] == "running"
    assert saved["tool_outcomes_unknown"] == ["in-flight"]
    assert saved["tool_results"][0]["content"] == "private result"
    assert saved["draft"] == "private draft"
    trace = json.loads(recorder.trace_path.read_text())
    assert "private" not in json.dumps(trace)
    assert [event["phase"] for event in trace["events"] if event["event"] == "first_delta"] == [
        "reasoning", "visible",
    ]


def test_trace_ring_and_file_retention_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.ace_flight_recorder._TRACE_EVENTS", 3)
    monkeypatch.setattr("agent.ace_flight_recorder._TRACE_FILES", 2)
    for _ in range(4):
        recorder = ACEFlightRecorder(tmp_path, "test-session")
        for index in range(5):
            recorder.event("preflight", output_tokens=index)
        recorder.finish({"completed": True})
    assert len(list(recorder.trace_path.parent.glob("*.json"))) == 2
    trace = json.loads(recorder.trace_path.read_text())
    assert len(trace["events"]) == 3
    assert trace["events"][-1]["status"] == "completed"
