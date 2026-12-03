# Codex

Select Codex with `--agent=codex`, or with `"agent": "codex"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the Codex executable `codex`. The adapter checks no CLI version. The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `codex exec --dangerously-bypass-approvals-and-sandbox --json -` in the step's working directory, with the prompt on standard input, so the agent edits files and runs shell commands without prompting and without Codex's own sandbox. `--output-last-message` writes the agent's final answer to a separate file (see [Final answer capture](#final-answer-capture)). `-c tool_output_token_limit=10000` keeps one large tool result from jumping past the point where Codex compacts its context automatically. The adapter turns Codex's JSON events into the readable log and the event stream.

## Install and authenticate

Install the Codex CLI and log in with it before starting a pipeline. Specular launches the installed CLI directly and uses the existing Codex login or configuration in `CODEX_HOME` (`~/.codex` by default). `specular setup` then installs Specular's skills and MCP servers for Codex; see [Setup-time skills and MCP](#setup-time-skills-and-mcp).

## Launch

### Model selection

Set the model with `--model`, with `SPECULAR_MODEL` or `CODEX_MODEL`, or with an agent profile's `model`; the adapter passes it to Codex as `-m`. Without one, the model in Codex's `config.toml` is used. To run an agent profile on a model from another provider, select a Codex config profile (see [Account selection](#account-selection)) as described in [Use other model providers with Codex](../codex-model-providers.md).

The Specular team's observations of Codex with different models are in [Models tested by the Specular team](../Usage.md#models-tested-by-the-specular-team): GPT-6-Astra and GPT-6.1-Sol reliably completed the full workflow. [Matrix row](README.md#row-model-selection)

### Reasoning effort

Set the effort with `--effort`, with `SPECULAR_EFFORT` or `CODEX_EFFORT`, or with an agent profile's `effort` (for example `minimal`, `low`, `medium`, `high` or `ultra`); the adapter passes it as `-c model_reasoning_effort=LEVEL`, and `run.json` records it. Without one, the effort in Codex's `config.toml` is used. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`codex exec` has no option that bounds the number of turns ([openai/codex#12336](https://github.com/openai/codex/issues/12336)). The adapter nevertheless requires `--max-turns` and exits with `codex adapter: --max-turns is required` without it; Specular's launchers always pass it. The value is ignored, without a warning; the reviews between steps pass a fixed value of 30, which is ignored as well. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias` and `CLAUDE_ALIAS` are accepted and ignored. Codex uses the login in `CODEX_HOME`, which the adapter inherits from the environment unchanged.

An agent profile's `codex_profile` (or `--codex-profile=NAME` on an individual phase command) selects a **Codex config profile**, a settings layer rather than an account: the adapter passes it to Codex as `-p NAME`, and Codex layers `$CODEX_HOME/NAME.config.toml` over `config.toml`. The value must be a name, not a path, and the file must exist: Codex itself falls back to the base configuration when it is missing, which would run the wrong model or provider, so the adapter exits with `Codex profile file not found` instead. Only agent profiles with `"agent": "codex"` accept the field. A turn's resume state records the config profile, so a turn is resumed only with the same one. A config profile disables [native compaction](#native-compaction). [Matrix row](README.md#row-account-selection)

### System prompt delivery

Codex has no option that reads a system-prompt file. The adapter passes Specular's rules as Codex's `developer_instructions` setting (`-c developer_instructions=...`), which Codex gives the model as developer instructions that stay in effect after compaction and on resumed launches. The text travels on the command line, so it must stay small. When `$CODEX_HOME/config.toml` sets its own `developer_instructions`, the adapter leaves it in place, prints `sets developer_instructions; leaving it in place (system prompt file not applied)`, and the rules reach Codex only through the task prompt. [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

The prompt is passed on standard input (`-`), never as one command-line argument, whose size Linux limits, so large confirmation and debate prompts reach Codex. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

With `SPECULAR_SANDBOX=on`, Codex and every process it starts run in Specular's sandbox (see [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies)); Codex's own sandbox stays bypassed, so there is no second sandbox inside. The adapter checks for exactly `on`: any other spelling, such as `ON`, runs Codex without the sandbox and without a warning, although the rest of Specular reads the value in any letter case and treats the sandbox as on. The adapter adds no writable path of its own, so under the default policy Codex's state directory (`CODEX_HOME`, `~/.codex` by default) is read-only, and Codex fails at startup with `failed to initialize in-process app-server client: Read-only file system`; the launch exits 1. Add the directory to `SPECULAR_SANDBOX_EXTRA_WRITE`, for example `SPECULAR_SANDBOX_EXTRA_WRITE=$HOME/.codex`, or to `write.allow` in `sandbox.json`. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

For Codex, `specular setup` asks how to install Specular:

- `y` installs the skills and registers the MCP servers separately. The skills go to `~/.agents/skills` (globally) or to `.agents/skills` in the Specular checkout (locally); the global/local choice applies only to them. The three MCP servers are registered with `codex mcp add` in Codex's configuration in `CODEX_HOME`.
- `plugin` bundles the skills and MCP tools as the plugin `specular-codex@specular`, with cleaner namespacing and easier removal. Codex installs plugins into its configuration in `CODEX_HOME`, so the plugin is available in every project that uses that configuration; setup asks for confirmation before this profile-wide change. Codex does not support installing a plugin for one project. Rerun `specular setup` and choose `plugin` again to update the plugin; this also replaces the plugin installed when Specular was named Specula.

Setup leaves an existing MCP server with the same name unchanged; it reports the conflict and prints the `codex mcp add` command to run by hand. [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

The adapter adds the run's tools to the launch as Codex settings: `-c mcp_servers.specular_tlc={...}` for the TLC task server, and in single-session and incremental runs `-c mcp_servers.specular_context={...}` for the context-control server. Nothing is written to Codex's `config.toml`. The TLC server's `tool_timeout_sec` is longer than its longest wait. When Codex's Code Mode is on, a blocking TLC wait would run inside Code Mode's own execute-and-wait loop; the adapter therefore lists `mcp__specular_tlc` in `features.code_mode.direct_only_tool_namespaces`, after reading the current Code Mode state with `codex features list` so that it is kept. When that state cannot be read, the launch fails. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts refer to each skill as `($specular-codex:NAME)` when the `specular-codex` plugin is installed and enabled, and as `($NAME)` otherwise. Specular decides by running `codex plugin list --json` with the run's `HOME` and `CODEX_HOME`; when that fails, it prints a warning and uses the plain names. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

Codex reads hooks from the project layer, so when the phase launcher sets `SPECULAR_PHASE` and `SPECULAR_WORK_DIR`, the adapter writes `.codex/hooks.json` at the Git root of the working directory (or in the working directory outside Git) with a `Stop` hook that runs Specular's stop gate (60-second timeout), and removes the file when the launch ends. When the agent tries to end its turn while background jobs it started are still running, or before the phase's deliverable exists, the hook blocks the stop and tells the agent what is missing. An agent that cannot finish writes `BLOCKED.md` next to the deliverable and may then stop. After `SPECULAR_STOP_GATE_CAP` blocks (5 by default) in one launch, the gate writes `FAILED-HOOK-CAP` and lets the stop through. `SPECULAR_STOP_GATE=off` turns the gate off.

An existing `hooks.json` that already runs the stop gate is used as it is. An existing `hooks.json` without it is left untouched: the adapter prints `exists without the stop gate; leaving it untouched (gate disarmed for this run)` and Codex runs without the gate. If the file cannot be written, the adapter prints a warning and runs without the gate. In every case the launcher also audits the deliverables after the agents exit. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

The adapter reads the thread ID from Codex's `thread.started` event and records it in the turn's resume state together with the working directory, model, effort and Codex config profile. A retried or continued turn resumes that thread with `codex exec ... resume ID`, never with `--last`. A resume state recorded for another directory, model, effort or config profile is refused with `invalid or incompatible resume state`, and a stream that reports a different thread ID fails the launch. [Matrix row](README.md#row-exact-resume)

### Native compaction

Specular compacts a Codex thread through `codex app-server`: it resumes the thread with the run's model and effort, starts a compaction, and waits until Codex reports a `contextCompaction` item and a completed turn. When the agent profile sets a `codex_profile`, compaction fails, because `codex app-server` takes no config profile and the base configuration could select another provider than the one that owns the thread. Policy recovery then skips its compaction step: after the same-session continuations it starts a fresh conversation. Specular records no separate usage or cost for a compaction, because Codex reports only the context size. [Matrix row](README.md#row-native-compaction)

### Context control

In single-session and incremental runs, the agent requests confirmation or compaction with the tools of the `specular_context` server (see [Run-scoped tools](#run-scoped-tools)), then ends its turn with the yield line the tool returns. The controller reads that line from the end of the final-answer file and resumes the same thread. [Matrix row](README.md#row-context-control)

### Final answer capture

Codex's standard output is a complete transcript of the turn, not the agent's answer, so the adapter keeps it in the log for diagnosis and asks Codex for the final answer separately with `--output-last-message`, in `<log name>.last-message.txt`. The adapter deletes that file before each launch, so a failed or retried turn never reuses the answer of an earlier one. When the file is missing after the launch, the turn is incomplete; Specular never reads the transcript as the answer. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

A missing final-answer file makes the turn incomplete. Otherwise the exit status of Codex decides: when it exits 0, the launch counts as successful even if the stream has no `turn.completed` event. [Matrix row](README.md#row-completion-check)

### Failure reason

When Codex exits with a non-zero status, the adapter returns the status without printing why, so the phase failure shows only the exit status. Codex's own error output is kept in the phase log. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

The launch exits with 75 when Codex exits with 75, or when a `turn.failed` event's error reports a rate limit. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

A `turn.failed` event whose error is a provider's content-policy block exits with 76. When Codex exits with a non-zero status, the last plain line it printed is read as well. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

A `turn.failed` event whose error is a temporary provider failure exits with 74. When Codex exits with a non-zero status, the last plain line it printed is read as well. An exit status of 74 from Codex itself becomes 1. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

The adapter does not recognize a failed credential refresh. An exit status of 72 from Codex becomes 1, an ordinary failure. If the login has expired, log in to Codex again. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

Each launch's log, event stream (`.activity.jsonl`, when recorded), final answer (`.last-message.txt`) and token usage (`.usage.json`) are kept. Codex reports no usage in its stream, so after each launch the adapter finds the thread's session file (`rollout-*-<thread ID>.jsonl` under `$CODEX_HOME/sessions`) and runs `npx --yes ccusage@20.0.19 codex session --json`. It adds up the thread and the subagent and forked threads started from it: input, cache-read, cache-write, output, reasoning and total tokens. The counts are running totals for the whole thread, including earlier launches that resumed it. When the thread ID was not captured, the session file is not found, `npx` is missing or `ccusage` fails, the adapter prints `usage unavailable` and records no token counts, and the resource summary marks the usage as incomplete. `npx --yes` downloads `ccusage` on first use, so it needs Node.js and network access. [Matrix row](README.md#row-token-usage)

### Usage across retries

Each launch records the running totals of its thread. When every attempt of a retried or resumed turn recorded its thread ID, the resource summary counts each attempt's increase, so each token is counted once. When an attempt has no thread ID, only the last attempt is counted and the usage is marked as incomplete. [Matrix row](README.md#row-usage-across-retries)

### Cost

The cost is the sum of `ccusage`'s `costUSD` for the same threads. When `ccusage` cannot run, the cost is left empty and the resource summary marks it as incomplete. Native compaction is not priced. [Matrix row](README.md#row-cost)

### Quota check

Specular does not read Codex's quota (`codex app-server` reports the ChatGPT plan's limits, but Specular does not query them yet). There is no check before a launch; after a rate limit (exit 75), Specular prints `No quota reset endpoint for codex (...)` and waits one hour before retrying. [Matrix row](README.md#row-quota-check)

## Limitations

- **The sandbox needs `CODEX_HOME` writable.** Under the default sandbox policy Codex fails at startup; add `CODEX_HOME` to `SPECULAR_SANDBOX_EXTRA_WRITE` ([Agent sandbox](#agent-sandbox)).
- **Sandbox switch is case-sensitive.** Only `SPECULAR_SANDBOX=on` puts Codex in the sandbox; `ON` runs it unsandboxed without a warning ([Agent sandbox](#agent-sandbox)).
- **`--max-turns` is required and ignored.** Calling the adapter directly without it fails; the value never bounds a run ([Turn limit](#turn-limit)).
- **A zero exit is success, and failures show no reason.** A launch that exits 0 and leaves a final-answer file counts as successful, and a failure shows only the exit status; read the phase log ([Completion check](#completion-check), [Failure reason](#failure-reason)).
- **Config profiles disable compaction.** With `codex_profile`, compaction requests fail and policy recovery starts fresh conversations instead ([Native compaction](#native-compaction)).
- **Usage and cost need `ccusage`.** Without `npx`, or when `ccusage` fails, token counts and cost are left empty ([Token usage](#token-usage)).
- **A foreign `hooks.json` disarms the stop gate.** A `.codex/hooks.json` at the Git root that Specular did not write turns the gate off for every Codex launch there. Codex agents running at the same time under one Git root share the file Specular writes, and the first to finish removes it; agents already running are not affected, because Codex reads hooks when it starts ([Stop gate](#stop-gate)).
- **Your `developer_instructions` win.** A `developer_instructions` setting in `config.toml` keeps Specular's rules out of the developer instructions ([System prompt delivery](#system-prompt-delivery)).
