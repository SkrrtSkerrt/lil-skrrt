"""Guided setup for an Ollama model and the CLI's local file tools."""

import copy
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory

import httpx

from agent.context_budget import (
    ContextSettings, assess_budget, discover_ollama, probe_ollama_allocation, request_tokens,
)
from hermes_cli.config import get_config_path, load_config, save_config
from hermes_cli.setup import print_error, print_success, prompt, prompt_choice, prompt_yes_no
from hermes_cli.tools_config import _get_platform_tools
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

OLLAMA_URL = "http://127.0.0.1:11434"
RECOMMENDED_MODEL = "qwen3.5:9b"
_SAMPLE_TEXT = "Fruit inventory\napples: 5\npears: 12\nTotal: 17\n"


def _installed_models():
    response = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=5, trust_env=False)
    response.raise_for_status()
    return {
        row["name"]: row.get("size", 0)
        for row in response.json()["models"]
        if row.get("name") and not row["name"].lower().endswith(":cloud")
    }


def _check_file_access(config, workspace):
    from run_agent import AIAgent
    from toolsets import resolve_toolset
    from tools.registry import registry

    model = config["model"]["default"]
    base_url = config["model"]["base_url"]
    if discover_ollama(base_url, model) is None:
        raise RuntimeError("Ollama could not verify this model as local.")
    toolsets = _get_platform_tools(config, "cli", include_default_mcp_servers=False)
    tool_names = {name for toolset in toolsets for name in resolve_toolset(toolset)}
    # Estimate configured schemas without running optional provider availability checks.
    tools = [
        {"type": "function", "function": {**schema, "name": name}}
        for name in sorted(tool_names)
        if (schema := registry.get_schema(name)) is not None
    ]
    read_tools = [tool for tool in tools if tool["function"]["name"] == "read_file"]
    if not read_tools:
        raise RuntimeError("The CLI profile currently disables read_file.")

    with TemporaryDirectory(prefix="lil-skrrt-setup-") as profile, TemporaryDirectory(
        prefix=".lil-skrrt-check-", dir=workspace,
    ) as scratch:
        sample = Path(scratch) / "check.txt"
        expected = secrets.token_hex(8)
        sample.write_text(expected + "\n", encoding="utf-8")
        profile_token = set_hermes_home_override(profile)
        terminal = {key: os.environ.get(key) for key in ("TERMINAL_ENV", "TERMINAL_CWD")}
        os.environ.update(TERMINAL_ENV="local", TERMINAL_CWD=str(workspace))
        try:
            agent = AIAgent(
                model=model, provider="custom", api_mode="chat_completions",
                base_url=base_url, api_key="ollama", max_iterations=4, max_tokens=512,
                reasoning_config={"enabled": False}, enabled_toolsets=["file"], tool_delay=0,
                quiet_mode=True, skip_context_files=True, skip_memory=True,
            )
            agent.tools = read_tools
            agent.valid_tool_names = ["read_file"]
            execute = agent._execute_tool_calls

            def read_probe_only(message, messages, *args):
                for call in message.tool_calls:
                    try:
                        arguments = json.loads(call.arguments)
                    except (TypeError, ValueError):
                        arguments = None
                    if (call.name != "read_file" or not isinstance(arguments, dict)
                            or arguments.get("path") != str(sample)):
                        raise RuntimeError("The model tried to read outside the setup test file.")
                return execute(message, messages, *args)

            agent._execute_tool_calls = read_probe_only
            result = agent.run_conversation(
                f"Use read_file with the exact path {str(sample)!r}. "
                "Reply with only the text in the file.",
                task_id=f"local-setup-{expected}",
            )
            observed_read = any(
                msg.get("role") == "tool" and expected in str(msg.get("content", ""))
                for msg in result.get("messages", [])
            )
            if not result.get("completed") or not observed_read or expected not in (
                result.get("final_response") or ""
            ):
                raise RuntimeError("The model did not complete the read_file check.")

            metadata = discover_ollama(base_url, model)
            if metadata and metadata.runtime is None:
                metadata = probe_ollama_allocation(agent, metadata, model)
            if metadata is None or metadata.runtime is None:
                raise RuntimeError("Ollama did not report the model's running context allocation.")

            budget = assess_budget(
                ContextSettings.from_config(config.get("adaptive_context")), metadata,
                model=model, provider="custom",
                configured=config["model"].get("context_length"),
                requested_context=config["model"].get("ollama_num_ctx"),
                output_limit=config["model"].get("max_tokens"),
                estimated_input=request_tokens({
                    "messages": [{"role": "system", "content": agent._cached_system_prompt or ""}],
                    "tools": tools,
                }),
                allow_smaller=True,
            )
        finally:
            reset_hermes_home_override(profile_token)
            for key, value in terminal.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    if budget.compression_required:
        raise RuntimeError(
            f"The enabled CLI tools need about {budget.estimated_input_tokens:,} tokens. "
            f"Ollama allocated {metadata.runtime:,}. Increase the Ollama allocation "
            "for this model or reduce the enabled toolsets."
        )
    return budget



def _print_first_prompt(profile):
    sample = profile / "local-setup-example.txt"
    try:
        with sample.open("x", encoding="utf-8") as stream:
            stream.write(_SAMPLE_TEXT)
        matches_sample = True
    except FileExistsError:
        matches_sample = False
    except OSError:
        print("Try this prompt: Use read_file to list the current project directory and report up to three entries.")
        return

    print("Paste this into your first chat:")
    print(
        f"Use search_files to find the line containing 'Total' in {str(sample)!r}. "
        "Then use read_file with offset=-2 on that same file. "
        "Tell me the total and whether the search covered all matching rows. Read only."
    )
    if matches_sample:
        print("Expected: 17, with the search reporting complete coverage.")

def run_local_setup():
    """Save the model selection after a successful read and budget check."""
    try:
        models = _installed_models()
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        print_error("Start Ollama on 127.0.0.1:11434, then rerun lil-skrrt setup local.")
        return False

    names = [RECOMMENDED_MODEL, *sorted(set(models) - {RECOMMENDED_MODEL})]
    labels = [
        f"{name} ({models[name] / 1e9:.1f} GB installed)" if name in models
        else f"{name} (recommended, approximately 6.6 GB download)"
        for name in names
    ]
    selected = prompt_choice("Choose an Ollama model", labels)
    if selected < 0:
        return False
    model = names[selected]
    workspace = Path(prompt("Project directory", str(Path.cwd()))).expanduser().resolve()
    if not workspace.is_dir():
        print_error("Choose an existing project directory, then rerun setup.")
        return False

    if not prompt_yes_no(
        f"Use {model} for this profile and enable local file tools? "
        "The local backend runs with your OS user's permissions.",
        default=True,
    ):
        return False
    if model not in models:
        ollama = shutil.which("ollama")
        if not ollama:
            print_error("Install the Ollama CLI to download the recommended model.")
            return False
        if not prompt_yes_no(f"Download {model} (approximately 6.6 GB)?", default=True):
            return False
        try:
            subprocess.run(
                [ollama, "pull", model], env={**os.environ, "OLLAMA_HOST": OLLAMA_URL}, check=True,
            )
        except (subprocess.CalledProcessError, OSError):
            print_error("Ollama could not download the model. Check available disk space and its connection.")
            return False

    config = copy.deepcopy(load_config())
    model_config = config.get("model")
    base_url = f"{OLLAMA_URL}/v1"
    if not isinstance(model_config, dict) or (
        model_config.get("default"), model_config.get("provider"), model_config.get("base_url")
    ) != (model, "custom", base_url):
        model_config = {}
    config["model"] = {**model_config, "provider": "custom", "default": model, "base_url": base_url}
    config["terminal"]["backend"] = "local"
    if "file" not in _get_platform_tools(config, "cli", include_default_mcp_servers=False):
        config.setdefault("platform_toolsets", {}).setdefault("cli", ["hermes-cli"]).append("file")

    try:
        print("Checking read_file and the model's context budget…")
        budget = _check_file_access(config, workspace)
        config_path = get_config_path()
        if config_path.exists():
            backup = config_path.with_suffix(f".yaml.bak.{datetime.now():%Y%m%d_%H%M%S_%f}")
            shutil.copy2(config_path, backup)
        save_config(config)
    except (OSError, RuntimeError) as exc:
        print_error(f"Local setup stopped before completion. {exc}")
        return False

    print_success(f"read_file worked. Ollama context: {budget.runtime_context_capacity:,} tokens.")
    print(f"Start in your project with: cd {shlex.quote(str(workspace))} && lil-skrrt")
    _print_first_prompt(config_path.parent)
    return True
