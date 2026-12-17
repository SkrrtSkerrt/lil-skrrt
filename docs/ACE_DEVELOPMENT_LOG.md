# Lil-Skrrt Adaptive Context Engine v0.1–v0.3

## Failure and root cause

The reported Ollama requests used a 65,536-token runtime window.

| Request | Prompt | Generated | Total | Result |
| --- | ---: | ---: | ---: | --- |
| 486 | 64,222 | 1,313 | 65,535 | Truncated |
| 1052 | 64,304 | 1,232 | 65,536 | Truncated |
| 1603 | 64,338 | 1,198 | 65,536 | Truncated |

Ollama reported that it could not find a decoding memory slot and stopped with `truncated = 1`. The continuation prompts consumed additional space. The former retry logic scaled the output cap up to a fixed 32,768 even when the prompt left very little physical capacity. The early compressor could skip large prompts when message counts were below the protection threshold. Stream interruptions, repaired tool-call JSON and token-limited responses could all enter the same length-retry path. The Chat Completions SSE endpoint always emitted a final `stop`.

The deterministic regression uses 64,222 input tokens, an 8,192-token output target and a 2,048-token safety margin. It requires 8,926 tokens of reclamation. The highest safe input for that budget is 55,296 tokens.

## How to use ACE

ACE is enabled by default for local Ollama Chat Completions. Restart Lil-Skrrt to load the new code and configuration defaults. The active configuration at `/home/linuxbox/.hermes/config.yaml` was verified and left byte-for-byte unchanged. Existing installations need the pinned `jsonschema` dependency from the updated project metadata.

The optional settings below are under `adaptive_context` in the active Hermes profile. Invalid settings fall back to these defaults. Attempt settings accept integers from 1 through 20.

```yaml
adaptive_context:
  enabled: true
  preferred_output_tokens: 8192
  minimum_output_tokens: 2048
  safety_margin_tokens: 2048
  max_compression_attempts: 3
  max_recovery_attempts: 5
```

Set `enabled: false` to return to legacy budgeting and recovery. The existing `compression.enabled` still controls automatic reclamation. The pre-dispatch budget remains enforced when compression is disabled. Small explicit output caps are honoured. ACE may reduce the preferred output only when the remaining space meets the resolved minimum. For small windows, the desired output is capped at half the window and the safety margin at one eighth, subject to the extreme-boundary check. The reasoning and visible response share the output allowance.

### Precedence and runtime discovery

1. The existing request builder resolves explicit caller/model settings, matched provider overrides and global model settings. ACE reads the resulting output cap and takes the lower of that cap, its preferred budget and the window-dependent cap. The resolved request includes the final system and user messages, tools, memory, reasoning history, continuation tail and supported formatting options.
2. The effective context is capped by the verified allocation from Ollama `/api/ps`, advertised metadata from `/api/show`, the resolved `context_length` and any requested `options.num_ctx`. An explicit Modelfile `num_ctx` is the next source when there is no running allocation. With no reliable allocation or model parameter, ACE starts conservatively at 4,096 and can make a toolless, one-token warm-up request when the original request would otherwise be held back. The probe sends fixed text without task content. ACE reads the allocation again. If a verified runner later unloads, ACE can probe again during the same turn. A failed probe remains bounded until the runner is observed again.
3. A requested `num_ctx` is a client-side cap for budgeting. On Ollama 0.40.21, sending 3,072 and 8,192 through `options.num_ctx` on `/v1/chat/completions` produced a 65,536-token allocation in both cases. Configure the allocation in Ollama or in the model's Modelfile, then verify the runner. [Ollama OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility#setting-the-local-context-size)
4. Model switches clear cached model metadata and temporary overrides. The live allocation is refreshed at dispatch, including loop retries and provider switches. ACE uses the final payload's model. Other providers retain their existing generation behavior.
5. On Ollama, declared thinking capabilities determine the available reasoning controls. Named settings are applied only where advertised. Boolean-only models use their default thinking mode for named efforts. ACE can temporarily request a supported lower setting or `reasoning_effort: none`. On this installation, both models emitted reasoning with a raw `think: false` request and stopped emitting it with `reasoning_effort: none`. An unsuccessful adjustment does not repeat indefinitely. [Ollama thinking](https://docs.ollama.com/capabilities/thinking) [OpenAI-compatible reasoning fields](https://docs.ollama.com/api/openai-compatibility#v1chatcompletions)

The active config still specifies the Qwen4 model, `model.max_tokens: 65536`, `model.context_length: 65536`, high reasoning, and automatic compression. ACE's default preferred cap reduces the initial output target to 8,192 while preserving the configured model. The separate `Ollama Model` provider entry names `qwen3.8-27b-uncensored-hermes:latest`. Provider normalization drops its top-level `max_tokens`, `num_predict` and `num_ctx` fields. Supported custom-provider fields include `extra_body` and `context_length`. `num_predict` belongs to the native Ollama API. The existing startup `query_ollama_num_ctx()` reads the Modelfile or trained maximum. It is useful as model metadata, while `/api/ps` is the allocation measurement.

## Implementation notes

- `agent/context_budget.py` contains deterministic budget arithmetic, runtime discovery, usage normalization, output validation, continuation overlap and the bounded local summary call.
- `agent/agent_init.py`, `agent/agent_runtime_helpers.py` and `hermes_cli/config.py` integrate profile settings and model-switch invalidation. `pyproject.toml` and `uv.lock` declare the pinned JSON Schema validator.
- `agent/conversation_loop.py` guards the assembled request in the common dispatch loop, which is also used by subagents. It records usage from incomplete attempts, asks the compressor to reclaim space, verifies the next request and stops on irreducible pressure. Evidence distinguishes backend saturation, output exhaustion, reasoning-only output, broken tool calls, invalid structured output and interrupted streams.
- `agent/conversation_compression.py` and `agent/context_compressor.py` reuse existing serialization, tool-pair handling, session rotation and memory lifecycle hooks. During ACE compaction they protect the active request and persist oversized tool results through `tools/tool_result_storage.py` when a retrievable sandbox file is available. Failed summaries preserve the original context even with `abort_on_summary_failure: false`. Automatic ACE summaries use the current local model and have a separate toolless request budget. An explicitly configured alternate auxiliary model or endpoint makes ACE stop automatic summarisation after deterministic reclamation. Existing manual and ACE-disabled compaction retain the existing auxiliary routing.
- `agent/chat_completion_helpers.py` and `run_agent.py` keep ordinary streaming and prevent repair of malformed Ollama arguments before validation. Complete tool batches use existing permission and approval checks. Continuation text is assembled outside active context, with a bounded tail and opening excerpt. Retries that could replay an already completed tool action stop with a partial result. The existing iteration-limit summary also receives a budget.
- `gateway/platforms/api_server.py` reports completed, partial and failed Chat Completions consistently in streaming and non-streaming responses. An SSE response that produced no text deltas can deliver the final diagnostic.
- `tests/agent/test_context_budget.py`, `tests/run_agent/test_adaptive_truncation_recovery.py` and `tests/gateway/test_api_server.py` cover the original arithmetic, the final dispatch guard, real compressor rebuilds, tool validation, reasoning, model changes, cancellation, streaming status, no progress and failure preservation.

Diagnostics use the `ACE_` prefix. Budget checks and recovery events give numerical context estimates, actual usage when returned, reclamation and classification. CLI and gateway status callbacks surface pressure, reclamation and recovery.

## Regression results

The baseline passed 725 tests across 11 suites, including 150 gateway API tests run from the pre-ACE source snapshot after installing the suite's pinned `aiohttp` dependency. The ACE release passed 766 tests across 15 suites with the repository's isolated test runner. The final run covered Chat Completions transport, context and 413 recovery, Ollama budgets, model switching and fallback, Anthropic compatibility, streaming, gateway caching and gateway API behavior. The exact test output is saved as `ace-release-tests.txt` in the backup folder.

## Live validation on Ollama 0.40.21

Used an isolated Hermes profile and loaded one model at a time. The final benchmark unloaded the runners. The 9B runner reported 8.21 GB total and in VRAM. The active Qwen4 runner reported 32.82 GB assigned, of which 21.26 GB was in VRAM. These are Ollama runner measurements. Both allocated 65,536 tokens, compared with advertised maxima of 262,144 and 1,048,576 respectively.

| Case | Estimated / actual input | Generated | Result |
| --- | ---: | ---: | --- |
| 9B short | 451 / 323 on retry | 2 on successful retry | Reasoning recovery completed |
| 9B long prompt | See control log / 3,555 | 396 | Completed in 4.68 s |
| 9B long-form | See control log / 324 on retry | 543 on successful retry | Completed in 13.82 s |
| 9B read-only tool task | 2,794 / 2,308 final pass | 120 final pass | One read, then completed in three passes |
| 9B near-window history | 59,810 / 50,789 | 198 | Completed in 24.67 s |
| 9B oversized tool result | 67,238 before / 3,108 after / 2,598 actual | 76 | Spilled 211,200 characters, reclaimed an estimated 64,130 tokens and completed |
| 9B conversation summary | 59,791 before / 1,524 after / 1,046 actual | 80 after compaction | Reclaimed an estimated 58,267 tokens and completed |
| 9B 96-token output cap | See per-attempt control log | At most 96 per call | Stopped after five recovery attempts and preserved the partial response |
| 9B oversized active prompt | About 111,136 / no dispatch | 0 | Explicit context-pressure diagnostic |
| Active Qwen4 short | 462 / 347 | 52 | Completed in 1.88 s |

Ollama's compatibility usage reports total prompt tokens and cached prompt details. On the 9B probe a second request reported all 26 prompt tokens, including 22 cached. Separate reasoning token counts were absent on the sampled compatibility responses. A separate native, toolless 9B probe reported 118.51 generated tokens per second over 35 tokens. The original saturation traces are the before-data. The controlled runs use synthetic requests. The original conversation remains local to its session.

## Follow-up on runner eviction

The installed Ollama service sets `OLLAMA_KEEP_ALIVE=1`. A real Qwen4 tool turn verified 65,536 tokens, then the runner unloaded during the turn. ACE had already spent its one probe and dropped to an unverified 4,096-token fallback. That triggered unnecessary compaction and stopped dispatch at approximately 28,000–36,000 estimated input tokens. ACE now reopens probing when a verified runner expires. Failed probes remain bounded and oversized requests still require verification. The summary guard can also warm and verify a cold runner. No Ollama service or user profile settings were changed. The targeted suite passed 42 tests. A live Qwen4 read-only test waited for Ollama to unload after its first tool call. The next request reverified 65,536 tokens, skipped compaction, and completed with the expected result after two task requests. The backup contains the regression log and isolated benchmark script.

## Follow-up on compaction during an active turn

A live Qwen4 turn reached about 62,175 estimated input tokens after accumulating tool results. Three ACE compression attempts found no eligible region, then manual compaction could reclaim history. ACE had capped its compression window at the active user message even when that message was already in the protected head. The fix keeps that message and the latest tool call/result pairs intact, and summarizes completed work within the active turn using the verified runtime budget. Compaction now clears stale request markers before protecting the current request. The targeted suite passed 134 tests, including a regression that drives the ordinary conversation loop through repeated tool steps and automatic compaction in its first turn.

## Backup and rollback

- Branch and base commit were `main` at `dd5a4a098da896a3d20e18d7ffcfcc348019f640` (`v1.0.1-69-gdd5a4a098`). The private backup is `/home/linuxbox/lil-skrrt-ace-backup.9YXH6enU`. It contains `project.tar`, the active config, the pre-existing patch, branch and commit records, test logs and live benchmark logs. The 3.6 GiB archive includes the working tree, untracked files and Git history.
- For a reversible operational rollback, set `adaptive_context.enabled: false` and restart. For a source-only rollback, run `git apply -R --check /home/linuxbox/lil-skrrt-ace-backup.9YXH6enU/ace-tracked.patch` from the repository, then repeat without `--check` if it succeeds. The patch covers ACE's tracked-file edits. The added files are listed in `ace-added-files.txt` and can be moved out of the checkout individually. Keep any later edits that you want to retain.
- To inspect a complete recovery copy, extract `project.tar` into a new directory. The archive contains the pre-ACE virtual environment. The original config backup is private and only needs restoration if you separately change the profile configuration.
- For controlled benchmark reproduction, the backup contains `live.py`. From the checkout, set `PYTHONPATH` to the current directory and `HERMES_HOME` to a temporary profile. Run `.venv/bin/python -u /home/linuxbox/lil-skrrt-ace-backup.9YXH6enU/live.py` against an idle Ollama server. Set `ACE_BENCH_FOCUS=pressure` after the control run to exercise spilling and summary compression. Use `ACE_BENCH_MODEL` to select a different installed model.

## Remaining limits and next phase

Token estimates include request structure and a margin, but tokenizer and image-template counts are approximate. Calibration increases estimates after actual provider usage exposes an underestimate in the same turn. Ollama can change its allocation after a probe. Compression and overlap recovery are bounded. Very large mandatory user inputs need explicit task decomposition, and prose deduplication is deliberately conservative around code and structured output. Recovery preserves accepted text but buffers subsequent continuation requests before emitting them. A later connection failure can leave only the last verified segment available. Tool-result spill files use the existing sandbox lifecycle and retention behavior.

For v0.4, add durable artifact retention across sessions and range-aware retrieval. Later phases can add task decomposition and execution checkpoints, capacity and throughput profiling by model, and a monitoring surface.

## 2026-12-08 hardware and Lil-Skrrt performance baseline

### Verified runtime

AMD Radeon RX 7900 XTX with 24 GB VRAM, Ollama 0.40.21, Vulkan, and the llamacpp runner. The only loaded model was `orcarouter/Qwen4-35B-A3B-abliterated:mix-33g` (ID `8999826d632f`). Throughout the baseline, Ollama reported 21,623,398,726 bytes allocated and the same number of bytes in VRAM, with a 65,536-token context. The service reported `OLLAMA_KV_CACHE_TYPE=q8_0`, Flash Attention enabled, one parallel request, a 30-minute keep-alive, and a one-model limit. The runner remained loaded for the benchmark. The service, backend, model quantisation, and active user profile were preserved.

The supplied short-context hardware measurements were 29.60 tok/s before tuning, 109.25 tok/s cold, and 109.66 and 104.93 tok/s warm after tuning, with a 107.95 tok/s mean and approximately 0.36 ms warm model loading. The supplied hardware run observed no significant active swapping. These are separate measurements from the Lil-Skrrt turns below.

### Procedure and metrics

The benchmark called the existing `AIAgent.run_conversation()` loop against the local Ollama Chat Completions endpoint. It used the current working tree at base commit `dd5a4a098da896a3d20e18d7ffcfcc348019f640`, including the in-progress ACE changes. An isolated profile used the active model and compression settings with high reasoning, the `file` toolset and ACE defaults. The benchmark omitted user memory and project context files for reproducibility. Each turn recovered markers placed early, midway and late in synthetic filler, called `read_file` on an isolated fixture, and returned three markers plus two file values in a fixed format. The four file-tool schemas stayed stable across both requests in a turn.

Each tier has one initial turn with a new synthetic prompt and one repeat with byte-identical first-request messages and schemas. Each repetition starts a fresh agent against the same loaded runner. The compatibility API reported zero cached tokens on every initial first request. Two extra initial turns served as prompt-sizing trials. Prompt counts include Ollama's rendered template and cached tokens.

- Native decode is the runner's generated-token count divided by its decode time. Runner journal entries were matched in order to the two compatibility requests per turn. The decoded counts matched API completion counts, and evaluated plus cached input matched API prompt counts.
- TTFT begins at dispatch and ends at the first reasoning, tool-call or visible text delta. The visible-text column starts at the second request's dispatch and ends at its first answer text delta.
- Effective throughput is the sum of completion tokens from both requests divided by the wall time of the complete agent turn, including prompt evaluation, the file read and local overhead. The API did not report separate reasoning token counts. The generated counts include reasoning and tool-call tokens. The output caps are the actual limits sent on the wire.
- "First / follow-up" columns describe the request that selected the tool and the request that consumed its result.

| Target | Pass | Input first → tool follow-up | ACE estimate first → follow-up | Output caps | Cached first → follow-up | Native decode first / follow-up (tok/s) | TTFT first / follow-up (s) | Follow-up visible TTFT (s) | Turn (s) | Generated | Effective (tok/s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4,096 | sizing | 4,451 → 4,578 | 5,020 → 5,200 | 8,192 / 8,192 | 0 → 4,447 | 136.63 / 131.57 | 1.863 / 0.203 | 0.823 | 3.683 | 169 | 45.89 |
| 4,096 | initial | 4,103 → 4,230 | 4,669 → 4,986 | 8,192 / 8,192 | 0 → 4,099 | 124.29 / 126.24 | 1.603 / 0.201 | 1.109 | 4.508 | 330 | 73.20 |
| 4,096 | repeat | 4,103 → 4,230 | 4,669 → 4,976 | 8,192 / 8,192 | 4,099 → 4,099 | 126.91 / 140.14 | 0.043 / 0.201 | 0.972 | 2.599 | 304 | 116.97 |
| 16,384 | sizing | 16,145 → 16,272 | 17,406 → 17,799 | 8,192 / 8,192 | 0 → 16,141 | 130.36 / 125.45 | 6.642 / 0.222 | 1.078 | 9.991 | 394 | 39.44 |
| 16,384 | initial | 16,378 → 16,505 | 17,640 → 17,874 | 8,192 / 8,192 | 0 → 16,374 | 112.89 / 125.67 | 6.543 / 0.214 | 1.127 | 8.835 | 242 | 27.39 |
| 16,384 | repeat | 16,378 → 16,505 | 17,640 → 17,990 | 8,192 / 8,192 | 16,374 → 16,374 | 134.96 / 122.29 | 0.042 / 0.213 | 0.988 | 2.863 | 331 | 115.60 |
| 32,768 | initial | 32,767 → 32,894 | 35,053 → 35,583 | 8,192 / 8,192 | 0 → 32,763 | 128.78 / 122.65 | 15.627 / 0.247 | 1.294 | 20.274 | 550 | 27.13 |
| 32,768 | repeat | 32,767 → 32,894 | 35,053 → 35,576 | 8,192 / 8,192 | 32,763 → 32,763 | 116.56 / 138.32 | 0.063 / 0.251 | 1.036 | 4.481 | 499 | 111.37 |
| 49,152 | initial | 49,151 → 49,278 | 52,378 → 52,803 | 8,192 / 8,192 | 0 → 49,147 | 113.47 / 112.36 | 27.542 / 0.270 | 1.009 | 31.127 | 367 | 11.79 |
| 49,152 | repeat | 49,151 → 49,278 | 52,378 → 52,826 | 8,192 / 8,192 | 49,147 → 49,147 | 116.81 / 121.48 | 0.072 / 0.270 | 2.709 | 5.473 | 604 | 110.36 |
| 55,000 | initial | 55,000 → 55,127 | 58,570 → 58,940 | 4,918 / 4,548 | 0 → 54,996 | 122.95 / 118.85 | 32.557 / 0.270 | 1.198 | 36.043 | 381 | 10.57 |
| 55,000 | repeat | 55,000 → 55,127 | 58,570 → 58,918 | 4,918 / 4,570 | 54,996 → 54,996 | 118.98 / 129.10 | 0.073 / 0.270 | 1.139 | 3.216 | 344 | 106.97 |

All 10 on-target turns and both sizing trials returned all five values in the requested format, executed exactly one `read_file` against the expected path, and finished in two streamed requests. There were zero failed or partial turns and zero generation-recovery attempts. The tool executed successfully in every turn, as verified by the tool logs and the two values available only in the file. These observations cover one synthetic retrieval and single-tool workflow. The native rates reflect short generations with variable output lengths and do not establish a monotonic scaling curve or performance on long-form output, large toolsets, or concurrent workloads.

### What changed with prompt length

- **Prefill and cache.** Uncached first-request TTFT rose from 1.603 s at 4,103 tokens to 32.557 s at 55,000. At 55K the runner evaluated 55,000 tokens on the initial request and four on the repeat, reusing 54,996 tokens (99.99%). TTFT fell to 0.073 s and the full turn fell from 36.043 s to 3.216 s. Every baseline tool follow-up reused all but four tokens of its initial prompt and evaluated 131 new or replayed tokens. Effective throughput on the initial 55K turn was 10.57 tok/s, versus 106.97 tok/s on the repeat.
- **Native decode.** First-request rates across the 10 paired turns ranged from 112.89 to 134.96 tok/s. At 48K they were 113.47 and 116.81 tok/s, and at 55K they were 122.95 and 118.98 tok/s. Both 48K samples were lower than their respective 4K samples. The 55K samples were higher than the 48K samples. The much larger long-context penalty in this workload was uncached prefill.
- **Budget pressure.** ACE overestimated every sampled prompt. At 55K it estimated 58,570 tokens for the 55,000-token first request, a 3,570-token (6.49%) overestimate. With the default 2,048-token safety margin, the actual prompt could accommodate the preferred 8,192 output tokens. ACE attempted compaction on both dispatches of each 55K turn. The protected active request left no reclaimable history. The compressor made no additional inference requests and ACE fell back to 4,918 output tokens on the first request and 4,548 or 4,570 on the follow-up. Neither turn used its reduced cap. Both preserved the active prompt and completed.
- **Host swap.** System-wide kernel counters increased by 15,804 pages in and 7,297 pages out during the baseline, about 61.7 MiB and 28.5 MiB at 4 KiB per page. The first sizing turn accounted for 10,367 pages in and 3,357 out. These counters include unrelated processes. Ollama continued to report its full allocation in VRAM.

### Near-55K diagnostic controls

These controls reused the same synthetic task. They changed request settings only within new benchmark agents. All three controls executed exactly one successful read and retrieved all five values. The reasoning-off response added field labels and failed the exact-format check.

| Control | Input first / follow-up | ACE estimate first / follow-up | Output caps | Cached first / follow-up | Native decode first / follow-up (tok/s) | TTFT first / follow-up (s) | Follow-up visible TTFT (s) | Turn (s) | Generated | Effective (tok/s) | Exact format |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Four schemas, reasoning none | 55,001 / 55,128 | 58,570 / 58,732 | 4,918 / 4,756 | 0 / 55,049 | 123.46 / 123.97 | 32.960 / 0.241 | 0.241 | 33.790 | 89 | 2.63 | Fail |
| Read-only schema, high, initial | 53,822 / 53,949 | 57,093 / 57,460 | 6,395 / 6,028 | 0 / 53,818 | 121.51 / 126.31 | 32.058 / 0.277 | 0.705 | 34.935 | 309 | 8.85 | Pass |
| Read-only schema, high, repeat | 53,822 / 53,949 | 57,093 / 57,420 | 6,395 / 6,068 | 53,818 / 53,818 | 117.49 / 131.65 | 0.076 / 0.278 | 0.744 | 2.710 | 278 | 102.59 | Pass |

The switch to `reasoning_effort: none` after the high-reasoning repeat reported zero first-request cache hits despite identical API message and tool hashes. The server counted one additional rendered input token. No reasoning deltas were emitted. The response used 89 generated tokens versus 381 on the uncached high-reasoning baseline and missed the requested format. This was one mode-switch observation. The schema control selected `read_file` before the turn and kept it stable through the tool follow-up. It saved 1,178 rendered prompt tokens per request and increased the first output cap by 1,477 tokens. The initial schema control followed the reasoning-off run and therefore changed both settings relative to the immediately preceding turn. Its exact repeat restored 99.99% first-request reuse. The controls all ended normally without generation recovery.

### Lil-Skrrt optimisation priorities

1. **Context budgeting.** Validate model-specific counts against the exact Ollama-rendered request, including tools, the template and output reserve. Calibrate both overestimates and underestimates across sessions using measured usage. The current upward-only calibration leaves the observed 55K overestimate in place.
2. **Prompt cache preservation.** Keep the system prompt, tool ordering and retained messages stable. Track reused tokens as an absolute count and a share of input. Treat reasoning settings and tool schemas as part of the provider's prefix identity when evaluating cache behaviour.
3. **Prompt content.** Measure the system prompt, conversation, tool results and schema contribution at assembly. Prevent avoidable duplication in new prompt material and use the existing storage mechanism for large completed tool results under pressure.
4. **Adaptive reasoning.** Choose effort before the turn using task complexity and output constraints. Gate any automatic reduction on recall, format and tool outcomes. Include the cost of a cache miss when comparing settings.
5. **Tool schema loading.** Select a minimal schema set at session start when the required capabilities are known. Hold the selection stable across follow-ups and measure savings and tool-task coverage against the full toolset.
6. **Truncation recovery.** Skip ineffective compaction when the remaining messages are protected. Recompute available output space before dispatch and preserve completed tool actions. Validate separate paths for reasoning exhaustion, genuine context saturation and interrupted streams.
7. **Inference telemetry.** Record per-dispatch native decode, prefill, cached and evaluated tokens, reasoning or visible TTFT, actual versus estimated input, output caps, and ACE decisions. Report turn latency, ground-truth completion and accepted tool calls alongside throughput.

The isolated regression runner passed 35 tests from `tests/agent/test_context_budget.py` and `tests/run_agent/test_adaptive_truncation_recovery.py`. The live near-55K workload exercised the pressure fallback. The regression cases covered forced truncation and recovery.

The reproducibility scripts and full evidence are in `/home/linuxbox/lil-skrrt-ace-benchmark-20261208/`. `results.jsonl` and `controls.jsonl` contain the raw per-turn measurements. `benchmark.log` and `controls.log` contain ACE decisions and tool execution. `report.py` checks API counts against native timing and verifies that the first-prompt hashes match across baseline pairs. `regression.log` records the targeted suite. To rerun, copy the scripts to a fresh evidence directory and use a private temporary `HERMES_HOME` with the active configuration copied into it. From the Lil-Skrrt checkout, set `PYTHONPATH` to the checkout and run `benchmark.py` with `.venv/bin/python -u` against the loaded model. Run `controls.py` immediately after the baseline if reproducing the reasoning transition. Using a different fixture path may slightly change the prompt counts. The copied active configuration was removed from the benchmark evidence directory after use.

## 2026-12-08 follow-up on context budgeting and tool schemas

ACE now asks the local Ollama instance to render long text prompts with truncation disabled and counts the rendered text using the tokenizer of the verified, already-loaded llama.cpp runner. The count includes system and user messages, reasoning settings, tool schemas and serialized tool history. The preflight uses render-only and tokenization requests. It does not decode tokens or run prompt evaluation. The runtime capacity, output target and 2,048-token safety margin still constrain dispatch. The request-size heuristic remains the fallback for unsupported endpoints, unavailable runners, media and structured-output requests. The exact-count path currently requires a direct Linux IPv4 loopback Ollama instance and a runner that reports the matching GGUF path and capacity. [Ollama 0.40.21 chat rendering](https://github.com/ollama/ollama/blob/v0.40.21/server/routes.go#L3547-L3575)

The built-in compressor now checks its protected boundaries before invoking compaction. A protected-only prompt can still use the smaller output allowance when it fits, and oversized prompts fail before generation. Existing tool-result spilling still runs when a recoverable artifact can free space.

The new opt-in `file_read` toolset exposes only `read_file`. Use `lil-skrrt chat --toolsets file_read` for a new CLI session with a known read-only task. It keeps one schema through the file call and final response. The existing `file` toolset still exposes the four file tools. The benchmark retained high reasoning.

### Live recheck

The following runs replayed the original 48K and 55K benchmark inputs or the corresponding one-schema control. Earlier requests had already cached the same prefixes, including for rows labelled initial. TTFT is measured from dispatch and excludes preflight. Complete turn times include preflight.

| Target and pass | Prompt tokens first / follow-up | Cached tokens first / follow-up | Native decode first / follow-up (tok/s) | TTFT first / follow-up (s) | Turn (s) | Effective (tok/s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 49,152 initial | 49,151 / 49,278 | 49,147 / 49,147 | 125.26 / 124.45 | 0.369 / 0.259 | 3.645 | 92.73 |
| 49,152 repeat | 49,151 / 49,278 | 49,147 / 49,147 | 126.51 / 113.04 | 0.071 / 0.263 | 3.329 | 104.25 |
| 55,000 initial | 55,000 / 55,127 | 54,996 / 54,996 | 115.61 / 119.61 | 0.332 / 0.267 | 3.108 | 89.77 |
| 55,000 repeat | 55,000 / 55,127 | 54,996 / 54,996 | 122.28 / 104.55 | 0.074 / 0.269 | 3.189 | 95.01 |
| 55,000 file read initial | 53,822 / 53,949 | 53,818 / 53,818 | 127.05 / 113.97 | 0.404 / 0.264 | 3.874 | 97.32 |
| 55,000 file read repeat | 53,822 / 53,949 | 53,818 / 53,818 | 119.49 / 130.03 | 0.070 / 0.267 | 3.105 | 104.99 |

The preflight counts matched all 12 compatibility API prompt counts. Every dispatch kept the full 8,192 output tokens. All six turns returned all five expected fields with exactly one successful read, and none attempted compaction. The `file_read` toolset saved 1,178 rendered tokens per request. An oversized 68,822-token protected prompt produced an explicit ACE context-pressure error with zero generation requests, zero tool calls and no compaction attempt. The render-only request was visible in the journal, with no native inference timing for that case.

The regression runner passed 179 tests across seven files, covering the context budget, renderer and tokenizer path, compressor, truncation recovery and toolset resolution. The Ollama service PID, service unit hashes and active Lil-Skrrt profile hash matched the baseline. The same runner still reported 100% GPU offload and a 65,536-token context.

A second recheck used fresh synthetic prefixes via the active profile's `localhost` origin. The first request of each pair reported zero cached tokens, which confirms that preflight did not populate the prompt cache. Both repeats reused all but four first-request tokens. Every request used the full 8,192-token output allowance, and all four turns returned five correct fields and executed one file read.

| Target and pass | Prompt tokens first / follow-up | Cached tokens first / follow-up | Native decode first / follow-up (tok/s) | TTFT first / follow-up (s) | Turn (s) | Effective (tok/s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 49,152 initial | 49,152 / 49,279 | 0 / 49,148 | 109.72 / 113.82 | 27.668 / 0.279 | 30.235 | 7.34 |
| 49,152 repeat | 49,152 / 49,279 | 49,148 / 49,148 | 118.56 / 119.69 | 0.082 / 0.276 | 3.710 | 104.30 |
| 55,000 initial | 55,002 / 55,129 | 0 / 54,998 | 119.29 / 118.96 | 32.470 / 0.277 | 36.035 | 10.49 |
| 55,000 repeat | 55,002 / 55,129 | 54,998 / 54,998 | 125.55 / 117.71 | 0.077 / 0.272 | 3.009 | 104.01 |

Recheck scripts, raw measurements, ACE decision logs, and regression output are in `/home/linuxbox/lil-skrrt-ace-fixes-20261208/`. `verified/` contains the original-input recheck and explicit overflow diagnostic. `fresh-prefix/` contains the cache-miss and repeat measurements. The isolated configuration copy was removed after verification.

## 2026-12-09 long-output mode and continuation

Set `adaptive_context.long_output: true` in a Lil-Skrrt profile to opt in. For an exactly counted local Ollama text request, ACE can use the remaining context for output after preserving the 2,048-token safety margin and applying the configured per-request output limit. It keeps the 8,192-token default when the option is disabled or an exact count is unavailable. Extra output headroom alone never triggers compaction. Reasoning and visible text share the output budget.

Long-output mode buffers a generation before publishing it. When a prose generation is cut off, ACE publishes complete paragraphs and includes the last 2,400 characters and recent headings in a separately budgeted continuation request. It retains the unfinished fragment for a partial result if recovery stops. If a cutoff occurs in a long single paragraph, ACE can resume from the supplied tail. Exact, substantial repeated prose at the join is removed from both the streamed result and the saved answer. Completeness beyond these checks still depends on the model following the task.

JSON recovery regenerates a whole document and validates it against the requested format or schema before completion. An exhausted retry can return the longest unvalidated draft with partial status. Long-output mode also detects open Markdown code fences and attempts a replacement when it can do so without overwriting committed prose. The check validates fence structure. Language syntax and behavior depend on any tools or tests explicitly used for the task.

A final-answer retry keeps the tool schema prefix stable, requests no tool calls, and rejects actions locally even if a provider still emits one. An invalid tool call can still be retried before any action executes. If all safe recovery attempts are exhausted, ACE returns the available partial content. Local oversized tool results can be kept as private files in the profile's `tool-results/` directory when `read_file` is available. Files are retained across turn cleanup and can be paged with `offset` and `limit`. An oversized pasted input remains protected. For explicit chunked work, supply the source as a file and specify ranges or sections to process.

The live test used high reasoning, the `file_read` toolset, and a synthetic 600-record document. Each run verified the complete output byte for byte and observed exactly one successful file read.

| Output cap | Answer generation tokens by request | Forced cutoffs | Records | Turn time |
| ---: | --- | ---: | ---: | ---: |
| 5,000 | 5,000 + 5,000 + 900 | 2 | 600 of 600 | 79.67 s |
| 13,000 | 10,289 | 0 | 600 of 600 | 75.93 s |

Token counts are the provider's completion counts for answer requests and may include reasoning. The file-selection requests generated another 125 and 58 tokens, respectively. Both continuation requests specified `tool_choice: none`. The document had no duplicated, missing, or reordered records in either run. A separate local test preserved all 45,000 characters of a tool artifact with mode `0600` and read lines 1,500–1,502 after the originating sandbox closed.

The targeted regression run passed 432 tests across nine files. The Ollama service files and active Lil-Skrrt profile matched the previous hashes. The Vulkan runner still reported 100% GPU offload and a 65,536-token context. The live script, outputs, artifact check and regression logs are in `/home/linuxbox/lil-skrrt-ace-long-output-20261209/`.

## 2026-12-09 ACE flight recorder and context boundary tests

ACE enables the flight recorder and recovery checkpoints by default. Set `adaptive_context.flight_recorder: false` in the Lil-Skrrt profile to opt out. It can run with or without long-output mode. ACE keeps up to 192 events per trace and the 20 newest trace files under the profile's `ace/traces/`. Events include preflight latency and token counts, the actual output cap, cache hits, first observable reasoning, text and tool deltas, gaps between deltas, and recovery decisions. Buffered requests report the first observable output at delivery. Trace files contain operational metadata without prompt, response, or tool-result bodies.

The corresponding recovery file lives under `ace/recovery/<recovery_id>.json` with mode `0600`. It stores the current task text, accepted output, any unfinished fragment, the stream draft, completed tool results, and tool outcomes that were still unknown when the checkpoint was written. Local large tool results use the durable profile artifact path when `read_file` is available. ACE writes a checkpoint before entering a tool batch, after applying a tool result, and before sending a continuation. During streaming it also saves the first visible delta and subsequently flushes after roughly one second or 4 KiB of arriving text. The most recent unflushed deltas and data still held by the backend can be lost on abrupt exit. Confirm unknown tool outcomes before manually resuming. Incomplete checkpoints remain available for manual recovery. The CLI reports their ID, and Chat Completions returns that ID in the response metadata when applicable.

The Chat Completions gateway now lets ACE budget the full text within the existing HTTP body limit. An oversized request rejected before generation returns HTTP 400 and `context_length_exceeded` in JSON mode. SSE has already sent its HTTP headers by then and delivers the same error code in the terminal chunk. The boundary tests fix the output cap at one token and check 63,486, 63,487 and 63,488 rendered input tokens against a 65,536-token window with a 2,048-token reserve.

An isolated live agent ran a real file read, hit a 640-token output cutoff, and was terminated immediately before the continuation reached Ollama. The on-disk checkpoint retained 2,269 accepted characters and the completed file result. The trace excluded the fixture content. An isolated gateway also forwarded all 280,013 characters of a synthetic input. Ollama rendered 70,885 prompt tokens, and ACE blocked generation in both JSON and SSE modes. The targeted suite passed 440 tests across ten files. Reproduction scripts, traces, and test logs are in `/home/linuxbox/lil-skrrt-ace-flight-recorder-20261209/`.

## 2026-12-09 live deployment and model-specific context caps

The live CLI was using a console-script shebang and editable package entry from an earlier backup checkout. The gateway was using the older installation under the active profile. Neither launch path loaded the new flight recorder. The CLI editable install now resolves to `/home/linuxbox/lil-skrrt`, including when launched from outside that checkout. The gateway's systemd user drop-in sets the checkout as its working directory and Python import path. The gateway retains its existing Python environment for platform dependencies. The WhatsApp bridge uses the current checkout and its matching Node dependency lock. The restarted gateway is active and WhatsApp reconnected. The pre-existing Discord connection timeout still occurs.

The active profile replaced its global 65,536-token context cap with model-specific caps on both loopback endpoints. Qwen4 remains at 65,536 and Qwen3.8 uses the runner's verified 131,072-token context. The profile's default model and Ollama's service settings were preserved. Previously the 70,929-token Qwen3.8 turn got a 2,156-token output cap and could not continue within the stale application limit.

The live Qwen3.8 smoke test used an isolated copy of the relevant profile settings and synthetic input. ACE counted 71,028 prompt tokens before dispatch, matching the reported usage. It dispatched with the full 8,192-token output allowance and completed in one request without compaction. The request took 109.6 seconds, including 108.1 seconds of uncached prefill. Ollama reported `truncated = 0`, and the default flight recorder recorded the turn. The smoke test requested reasoning off for the one-word answer. The existing interactive CLI process was left open so its session could be resumed deliberately with the corrected launcher.

The original profile, gateway unit, CLI entry point, editable package registration, and smoke test evidence are backed up in `/home/linuxbox/lil-skrrt-runtime-fix.3mupvc/`.

## 2026-12-09 aggregate tool-result reclamation and compaction summary retry

The 15:30 and 15:34 Qwen4 stalls reached 63,336 and 63,342 input tokens in a verified 65,536-token runner. After the safety reserve, only 152 and 146 output tokens remained. Three compaction calls finished at their 2,600-token caps. The earlier Qwen3.8 context correction applied to its own model. The affected Qwen4 turn kept a separate recovery checkpoint with 24 tool results and zero unknown outcomes.

When a tool-heavy turn reaches context pressure, ACE now considers the combined size of eligible text tool results. It archives enough older completed results to restore output headroom, with short previews and retrievable references. It preserves the active request, tool-call IDs, and result pairing, and prefers keeping the newest tool batch inline. Local archived files survive sandbox cleanup when durable profile storage is enabled. A resumed local turn can initialise its file environment for this step. Deterministic archival does not use up the LLM summary attempts.

When an automatic local compaction summary ends at the output cap, ACE attempts one concise rewrite with up to twice the initial requested cap, constrained by the model, profile and verified context. It budgets the retry again. A second incomplete draft is discarded and the original history remains available.

The isolated live Qwen4 test used six medium-sized synthetic tool results. ACE archived three full results, reduced the exact prompt from 63,845 to 51,146 tokens, restored the 8,192-token allowance and completed in one generation request. The three archive files matched their original synthetic contents. A separate live test forced an eight-token summary cutoff and accepted a complete response on the single retry, which was capped at 256 tokens. All 342 targeted tests passed. Scripts, trace and test output are in `/home/linuxbox/lil-skrrt-ace-aggregate-20261209/`.

## 2026-12-09 Strata HIP and Ollama Vulkan pilot

Tested [Strata v0.2.29](https://github.com/Niko1221/Strata/releases/tag/v0.2.29) on the RX 7900 XTX with its pinned Linux HIP 0.1.76 engine. Both release archives matched the feed's SHA-256 digests. The Strata launcher rejected the original merged Ollama GGUF at model selection, including with the Qwen4 family supplied. The isolated run used the documented [Qwen4 trunk conversion](https://github.com/Niko1221/Strata/blob/main/docs/QWEN4_35B.md#2-the-trunk-view-and-the-pack) on that exact GGUF. The original supplied the PLE table and 40 trunk blocks supplied the rest of the model. The conversion kept the expert and PLE bytes and rounded 302 tensors to BF16 for compatibility. Strata also applied its default gfx11 Q8 hyper-connection option at load. The Strata run used int8 KV, lookup drafting and no MTP sidecar. Treat this as an engine and configuration comparison using the same source model.

Strata served 65,536 tokens on loopback port 18081. The short streaming answer matched exactly with a 0.212 s time to first token. The OpenAI-compatible API emitted one `read_file` call with the expected path and returned the correct code after receiving the synthetic tool result. Strata filled all 10,240 expert slots and reported 1,318 MiB of spare VRAM after load.

Both engines received the same synthetic three-marker recall prompts, with matching measured token counts. Each size had one uncached request followed by one identical repeat, with the model already loaded. Reasoning was off, temperature was zero and the output cap was 128 tokens. Native rates came from engine decode timings. Effective rates divide output tokens by the full client-observed request duration. Each cell gives first request / repeat.

| Prompt tokens | Ollama TTFT (s) | Strata TTFT (s) | Ollama native (tok/s) | Strata native (tok/s) | Ollama effective (tok/s) | Strata effective (tok/s) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4,098 | 1.650 / 0.039 | 4.665 / 0.042 | 127.3 / 129.3 | 82.5 / 82.9 | 11.57 / 104.23 | 4.28 / 74.55 |
| 16,387 | 6.489 / 0.042 | 7.156 / 0.041 | 140.7 / 145.6 | 90.4 / 90.5 | 2.87 / 109.76 | 2.85 / 80.67 |
| 32,771 | 15.914 / 0.053 | 10.775 / 0.420 | 145.8 / 152.9 | 92.2 / 92.5 | 1.18 / 106.82 | 1.73 / 31.05 |
| 49,155 | 30.163 / 0.096 | 16.778 / 0.434 | 128.3 / 145.3 | 91.7 / 91.9 | 0.63 / 83.15 | 1.12 / 30.27 |
| 55,003 | 33.041 / 0.078 | 44.074 / 0.047 | 138.6 / 146.0 | 91.0 / 91.2 | 0.57 / 90.63 | 0.43 / 78.62 |

All first requests reported zero reused prompt tokens. At every repeat Ollama reported four fresh tokens and Strata reported five, giving 54,999 and 54,998 cached tokens respectively at 55,003. All responses contained the three correct values. Strict text matched on 8/10 Ollama and 6/10 Strata requests. The other responses wrapped otherwise correct text in Markdown bold.

Strata hit non-finite logits after reading 54,998 tokens on the first 55K request and recorded a 10.69 s GPU pause during driver memory movement. It dropped cached state and retried the entire prompt automatically, returning the correct answer. The 44.074 s TTFT includes both attempts. The repeat then hit the cache. Strata also reported GPU paging during some shorter calls. Ollama's initial 48K request coincided with Strata model preparation and approximately 8.2 GiB of system-wide swap writes. Treat that latency comparison as confounded. These are short synthetic outputs and one pair per size, so they provide an initial comparison of latency, recall and cache reuse.

Raw request timings, replies, engine logs and the isolated harness are under `/home/linuxbox/strata-ace-test.NLT2ML/`.

The 128K pilot used `--max-context 131072`, 32,768 KV cells per QSA layer resident in VRAM, 1.29 GiB of pinned host RAM for KV and a 3,072 MiB VRAM reserve. The engine reported 3,234 MiB free and 9,241 resident expert slots. It returned all markers exactly on both 70,003-token requests. First/repeat TTFT was 23.510/0.070 s, native decode was 39.1/53.6 tok/s and effective throughput was 0.79/47.12 tok/s. The repeat reused 69,998 tokens. These measurements establish successful inference at 70K within a 131,072-token configured window.

At 70,155 input tokens, Strata emitted the expected structured file call in 22.961 s. The follow-up at 70,203 tokens reused 70,183 and returned the exact file value in 0.338 s. This used the OpenAI-compatible API and a simulated file result. Lil-Skrrt's end-to-end routing and recovery on Strata remain untested.

The production Ollama service stayed active through the isolated test windows. After each Strata run, the original model was reloaded with its 65,536-token context and 100% GPU allocation. The Strata test endpoint was stopped.

After model preparation and the Strata runs finished, a separate Ollama 49,155-token pair returned both answers exactly. First/repeat TTFT was 28.294/0.070 s, native decode was 133.5/148.5 tok/s, and effective throughput was 0.67/95.15 tok/s. The repeat reused 49,151 tokens. System swap writes during the two requests were 1,093 and 0 pages. Use this pair for the 48K Ollama comparison.

## 2026-12-09 protected-context handoff

When the verified Ollama context budget still rejects a request after ACE's normal reclamation and compaction, the flight recorder now saves a private handoff before returning the recovery ID. The checkpoint preserves the original text, accepted output, unfinished text, completed tool results and any unknown tool outcomes. It contains compact task and progress excerpts even if the model summary is unavailable. If the turn made progress and compression is enabled, ACE also budgets a small, tool-free summary call with one retry for an output cutoff. ACE appends a complete summary to the saved evidence and keeps the evidence on its own when the summary is malformed. A fresh session can use the handoff with targeted reads of the original material.

An isolated live Qwen4 test read a synthetic file, then injected the reported 61,567-token count to exercise the protected-context stop. The live model wrote a valid summary, and a separate agent with a fresh conversation recovered the correct file value from the handoff without repeating the file read. The tool result was present in the checkpoint and the checkpoint file was mode `0600`. The 212 targeted tests passed. Live evidence is in `/home/linuxbox/lil-skrrt-ace-handoff.Q3BL8r/smoke-final.log`.

## 2026-12-10 terminal session rollover

The classic terminal CLI now accepts `/rollover`. It saves a private snapshot of the current conversation and uses the ACE handoff generator to capture completed work and the next step. It starts a fresh session and submits the continuation prompt there in the same terminal. `/rollover <recovery ID>` uses a saved handoff from the active profile and calls out any tool actions with unknown outcomes. The command keeps the original session available through `/resume`. An invalid or missing handoff leaves the active session open.

In an isolated interactive terminal, Qwen4 created the handoff for a synthetic inventory task. The original session remained readable, and the CLI sent the handoff as the first message to a different session. The new session returned the expected value `TOPAZ-86`. The 86 targeted tests passed. Smoke evidence is in `/home/linuxbox/lil-skrrt-rollover.IfqloO/profile/`.
