from types import SimpleNamespace

from hermes_cli import local_setup


def test_setup_only_saves_after_read_and_context_check(tmp_path, monkeypatch, capsys):
    current = {"model": "previous", "terminal": {"backend": "docker"},
               "platform_toolsets": {"cli": ["terminal"]}, "security": {"mode": "ask"}}
    config_path = tmp_path / "config.yaml"
    config_path.write_text("model: previous\n", encoding="utf-8")
    saved = []
    monkeypatch.setattr(local_setup, "get_config_path", lambda: config_path)
    monkeypatch.setattr(local_setup, "load_config", lambda: current)
    monkeypatch.setattr(local_setup, "save_config", saved.append)
    monkeypatch.setattr(local_setup, "_installed_models", lambda: {"qwen3.5:9b": 6600000000})
    monkeypatch.setattr(local_setup, "prompt_choice", lambda *_: 0)
    monkeypatch.setattr(local_setup, "prompt", lambda *_: str(tmp_path))
    monkeypatch.setattr(local_setup, "prompt_yes_no", lambda *_, **__: True)

    def blocked(config, workspace):
        raise RuntimeError("read_file failed")

    monkeypatch.setattr(local_setup, "_check_file_access", blocked)
    assert not local_setup.run_local_setup()
    assert not saved
    assert not list(tmp_path.glob("*.bak.*"))

    def verified(config, workspace):
        assert workspace == tmp_path
        assert config["platform_toolsets"]["cli"] == ["terminal", "file"]
        return SimpleNamespace(runtime_context_capacity=65536)

    monkeypatch.setattr(local_setup, "_check_file_access", verified)
    assert local_setup.run_local_setup()
    assert saved[0]["model"]["default"] == "qwen3.5:9b"
    assert saved[0]["terminal"]["backend"] == "local"
    assert saved[0]["security"] == current["security"]
    assert current["terminal"]["backend"] == "docker"
    assert next(tmp_path.glob("*.bak.*")).read_text() == "model: previous\n"
    sample = tmp_path / "local-setup-example.txt"
    assert "Total: 17" in sample.read_text()
    output = capsys.readouterr().out
    assert "Paste this into your first chat" in output
    assert str(sample) in output and "search_files" in output and "offset=-2" in output
    sample.write_text("User edits", encoding="utf-8")
    local_setup._print_first_prompt(tmp_path)
    assert sample.read_text() == "User edits"


def test_setup_probe_reads_real_file_with_normal_agent_tool_path(tmp_path, monkeypatch):
    import ast
    import json
    import re

    from agent.context_budget import OllamaContext
    from run_agent import AIAgent
    from toolsets import resolve_toolset
    from tools.registry import registry

    get_definitions = registry.get_definitions

    def local_definitions(tool_names, *args, **kwargs):
        assert set(tool_names) <= set(resolve_toolset("file"))
        return get_definitions(tool_names, *args, **kwargs)

    monkeypatch.setattr(registry, "get_definitions", local_definitions)
    metadata = OllamaContext(65536, 131072)
    monkeypatch.setattr(local_setup, "discover_ollama", lambda *_: metadata)
    monkeypatch.setattr("agent.context_budget.discover_ollama", lambda *_: metadata)
    monkeypatch.setattr("agent.agent_init.query_ollama_num_ctx", lambda *_, **__: None)
    monkeypatch.setattr("agent.context_compressor.get_model_context_length", lambda *_, **__: 65536)
    requested_paths = []

    def reply(_agent, payload, **_kwargs):
        tool_output = next((m["content"] for m in payload["messages"]
                            if m["role"] == "tool"), None)
        if tool_output is None:
            user = next(m["content"] for m in payload["messages"] if m["role"] == "user")
            path = ast.literal_eval(user.split("exact path ", 1)[1].split(". Reply", 1)[0])
            requested_paths.append(path)
            message = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
                id="check-call", function=SimpleNamespace(
                    name="read_file", arguments=json.dumps({"path": path}),
                ),
            )])
            stop = "tool_calls"
        else:
            match = re.search(r"\b[0-9a-f]{16}\b", tool_output)
            assert match, tool_output
            message = SimpleNamespace(content=match.group(), tool_calls=None)
            stop = "stop"
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=stop)],
                               usage=None)

    monkeypatch.setattr(AIAgent, "_interruptible_streaming_api_call", reply)
    config = {
        "model": {"default": "qwen3.5:9b", "base_url": f"{local_setup.OLLAMA_URL}/v1"},
        "platform_toolsets": {"cli": ["file", "browser"]},
    }
    result = local_setup._check_file_access(config, tmp_path)
    assert result.runtime_context_capacity == 65536
    assert len(requested_paths) == 1
    assert not list(tmp_path.glob(".lil-skrrt-check-*"))


def test_first_time_wizard_offers_local_setup_and_keeps_verified_settings(tmp_path, monkeypatch):
    from argparse import Namespace
    from unittest.mock import Mock

    from hermes_cli import setup

    config = {}
    verified = {"model": {"default": "qwen3.5:9b"}, "terminal": {"backend": "local"}}
    monkeypatch.setattr(setup, "load_config", Mock(side_effect=[config, verified]))
    monkeypatch.setattr(setup, "save_config", Mock())
    monkeypatch.setattr(setup, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(setup, "get_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(setup, "ensure_hermes_home", Mock())
    monkeypatch.setattr(setup, "is_interactive_stdin", lambda: True)
    monkeypatch.setattr(setup, "get_env_value", lambda _: None)
    monkeypatch.setattr("hermes_cli.auth.get_active_provider", lambda: None)
    monkeypatch.setattr("hermes_cli.config.is_managed", lambda: False)
    monkeypatch.setattr(setup, "_offer_openclaw_migration", lambda _: False)
    monkeypatch.setattr(setup, "prompt_choice", Mock(side_effect=[2, 1]))
    monkeypatch.setattr(setup, "setup_model_provider", Mock())
    monkeypatch.setattr(setup, "setup_terminal_backend", Mock())
    monkeypatch.setattr(setup, "_apply_default_agent_settings", Mock())
    monkeypatch.setattr(setup, "_print_setup_summary", Mock())
    monkeypatch.setattr(local_setup, "run_local_setup", Mock(return_value=True))

    setup.run_setup_wizard(Namespace())

    assert "Local setup" in setup.prompt_choice.call_args_list[0].args[1][2]
    local_setup.run_local_setup.assert_called_once()
    setup.setup_model_provider.assert_not_called()
    setup.setup_terminal_backend.assert_not_called()
    setup.save_config.assert_called_once_with(verified)
    assert "messaging" in setup.prompt_choice.call_args_list[1].args[0]
