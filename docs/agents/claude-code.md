# Claude Code

Select Claude Code with `--agent=claude-code`, or with `"agent": "claude-code"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). It is the default agent when neither is given. Specular runs the Claude Code executable `claude`. The adapter checks no CLI version. The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `claude --print --dangerously-skip-permissions` in the step's working directory, so the agent edits files and runs shell commands without prompting. When Specular records the agent's event stream, or the turn can be resumed, the adapter asks for `--output-format stream-json --verbose` and writes the readable log from the stream; otherwise it asks for `--output-format json`. Before starting Claude Code, the adapter removes the variables that mark a nested Claude Code session (`CLAUDECODE`, `CLAUDE_CODE_SSE_PORT` and `CLAUDE_CODE_ENTRYPOINT`). It also sets `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` unless the variable is already set: headless Claude Code stops background subagents when the main turn ends, so subagents and shell commands are kept in the foreground. Parallel foreground subagents still run at the same time.

## Install and authenticate

Install Claude Code and log in once by running `claude`. Specular launches the installed CLI directly and uses the login stored in the configuration directory of the selected alias, `~/.claude` by default; see [Account selection](#account-selection). `specular setup` then installs Specular's skills and MCP servers for Claude Code; see [Setup-time skills and MCP](#setup-time-skills-and-mcp).

## Launch

### Model selection

Set the model with `--model`, with `SPECULAR_MODEL` or `CLAUDE_MODEL`, or with an agent profile's `model`; the adapter passes it to Claude Code as `--model`. Without one, Claude Code uses its own default model for the account.

The Specular team's observations of Claude Code with different models are in [Models tested by the Specular team](../Usage.md#models-tested-by-the-specular-team): Claude Opus 5.5 and Fable 5.2 reliably completed the full workflow; GLM-5.2 completed it with more hallucinations; Kimi 2.7 and DeepSeek V4 need `--confirm-debate` and careful review of the confirmation evidence. [Matrix row](README.md#row-model-selection)

### Reasoning effort

Set the effort with `--effort`, with `SPECULAR_EFFORT`, or with an agent profile's `effort` (`low`, `medium`, `high`, `xhigh` or `max`); the adapter passes it to Claude Code as `--effort`, and `run.json` records it. Without one, Claude Code runs at `max`: pipeline runs pass `max` explicitly, so an ambient `CLAUDE_EFFORT` is not used there. The value `default` passes no `--effort`, so Claude Code's own default applies. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`--max-turns` is accepted and ignored, without a warning; the adapter marks the option as deprecated. The reviews between steps pass a fixed value of 30, which is ignored as well. The adapter also accepts `--max-budget=N` and passes it to Claude Code as `--max-budget-usd`, but the pipeline never passes it. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias=NAME` or `CLAUDE_ALIAS=NAME` selects the Claude Code account in `~/.NAME`: the adapter sets `CLAUDE_CONFIG_DIR=$HOME/.NAME` for Claude Code, replacing any `CLAUDE_CONFIG_DIR` already in the environment. The default alias `claude` selects `~/.claude`. The quota check and native compaction use the same account. A run stores its alias: attaching to it with `--run-id` and a different alias is refused unless `--fresh-context` is given.

To add an account, log in once with `CLAUDE_CONFIG_DIR=~/.NAME claude`, then run `CLAUDE_ALIAS=NAME specular setup` so that the skills and MCP servers are installed in that account too. Other agents ignore the alias. [Matrix row](README.md#row-account-selection)

### System prompt delivery

Specular's rules are passed with `--append-system-prompt-file`, a print-mode option that `claude --help` does not list. Claude Code appends the file to its default system prompt, so the rules stay in effect after compaction. The option is passed again on resumed launches, because Claude Code rebuilds its system prompt after a compaction from the options of the current launch. The adapter passes the file's path, not its text. [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

The prompt is passed on standard input, so its size is not limited by the command line, and the prompt text does not appear in the process list. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

With `SPECULAR_SANDBOX=on` (in any letter case), Claude Code and every process it starts run in Specular's sandbox (see [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies)). The adapter adds no writable path of its own, so under the default policy Claude Code's configuration directory is read-only and Claude Code cannot write its session transcripts (`$CLAUDE_CONFIG_DIR/projects`). The launch itself succeeds, but resuming its session fails with `No conversation found with session ID`, so retries, recovery and context control that resume the session fail too. The turn and tool-use counts in `.usage.json` are also not refined (see [Token usage](#token-usage)); token counts and cost are unaffected. Add the directory to `SPECULAR_SANDBOX_EXTRA_WRITE`, for example `SPECULAR_SANDBOX_EXTRA_WRITE=$HOME/.claude/projects`, or to `write.allow` in `sandbox.json`. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

`specular setup` asks whether to install globally or for the Specular checkout only:

- globally, it installs the skills into `skills` in the alias's configuration directory (`~/.claude/skills`, or `~/.NAME/skills` with `CLAUDE_ALIAS=NAME`) and registers Specular's three MCP servers at user scope with `claude mcp add`;
- locally, it installs the skills into `.claude/skills` in the Specular checkout and registers the MCP servers at project scope.

Setup leaves an existing MCP server with the same name unchanged; it reports the conflict and prints the `claude mcp add` command to run by hand. [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

The adapter passes the run's tools with `--mcp-config`: the TLC task server (`specular_tlc`), or in single-session and incremental runs a configuration with both the context-control server (`specular_context`) and the TLC task server. Each configuration is a file written for the run; nothing is added to Claude Code's own configuration. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts name each skill by its name only; Claude Code loads the skill that `specular setup` installed under that name. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

When the phase launcher sets `SPECULAR_PHASE` and `SPECULAR_WORK_DIR`, the adapter writes `.stop-gate/claude-settings.json` in the gate's work directory (`SPECULAR_STOP_GATE_WORK_DIR`, or else `SPECULAR_WORK_DIR`) with a `Stop` hook that runs Specular's stop gate (60-second timeout), and passes it with `--settings`. When the agent tries to end its turn while background jobs it started are still running, or before the phase's deliverable exists, the hook blocks the stop and tells the agent what is missing. An agent that cannot finish writes `BLOCKED.md` next to the deliverable and may then stop. After `SPECULAR_STOP_GATE_CAP` blocks (5 by default) in one launch, the gate writes `FAILED-HOOK-CAP` and lets the stop through. `SPECULAR_STOP_GATE=off` turns the gate off. If the settings file cannot be written, the adapter prints a warning and runs without the gate. In every case the launcher also audits the deliverables after the agents exit. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

The adapter reads the session ID from Claude Code's stream (the `session_id` of its first event and of the final `result`) and records it in the turn's resume state together with the working directory, model and effort. A retried or continued turn resumes that session with `--resume ID`. A resume state recorded for another directory, model or effort is refused with `invalid resume state`, and the launch fails. When Specular records no event stream, the adapter still reads the stream into a private file that it removes afterwards, so that the ID is recorded even if the launch is interrupted before its final result. [Matrix row](README.md#row-exact-resume)

### Native compaction

Specular compacts a Claude Code session by running `claude --print --resume ID --output-format stream-json --verbose` with `/compact` on standard input, with the run's alias, model and effort. The compaction is complete when Claude Code reports a `compact_boundary` event, and is recorded as skipped when the result succeeds without one. Its token usage and cost are added to the phase's usage. Policy recovery uses the same compaction. [Matrix row](README.md#row-native-compaction)

### Context control

In single-session and incremental runs, the agent requests confirmation or compaction with the tools of the `specular_context` server (see [Run-scoped tools](#run-scoped-tools)), then ends its turn with the yield line the tool returns. The controller reads that line from the end of the readable log and resumes the same session. [Matrix row](README.md#row-context-control)

### Final answer capture

The final answer is the readable log: the `result` text of Claude Code's final result, or the log the adapter writes from the event stream. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

A failed or missing final `result` record is checked for rate limits, policy blocks, temporary failures and a failed credential refresh. Otherwise the exit status of Claude Code decides: when it exits 0, the launch counts as successful even if the stream has no successful `result` record. [Matrix row](README.md#row-completion-check)

### Failure reason

When Claude Code exits with a non-zero status, the phase failure shows `claude-code adapter: CLI exited with status N:` followed by Claude Code's error: the text of a failed `result` record, its `errors` list when the text is empty, or else the last line Claude Code printed after its final JSON event. When the full text is longer, the line names the file that keeps it: the phase log, or the `.raw.json` file for an `errors` list. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

The launch exits with 75 when Claude Code exits with 75, when a `result` record carries HTTP status 429, when a failed one says the account "hit your limit" or "hit your session limit", or when Claude Code prints that message as plain text instead of an event. A successful result that quotes an old rate-limit message is not a rate limit. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

The adapter reads policy blocks only from a failed `result` record: a refusal stop, the wording of Claude's safeguards, or a provider's content-policy error. When Claude Code fails without a final `result`, the last block of plain text it printed is read as well. A policy block exits with 76. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

A failed `result` record with HTTP status 500, 502, 503, 504 or 529, with the API error `connection_failed` (the request never reached the API), or with the text of a temporary provider failure, exits with 74. When Claude Code fails without a final `result`, its last plain line is read as well. An exit status of 74 from Claude Code itself becomes 1. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

A failed `result` record whose text is Claude Code's diagnostic for a failed refresh of its login, or that diagnostic as the last plain line when Claude Code fails without a final `result`, exits with 72. Specular then resumes the session at most twice (and no more often than `--transient-resumes` allows), so a short-lived refresh race recovers and an expired login fails quickly. An exit status of 72 from Claude Code itself becomes 1. If the login has expired, log in again with `CLAUDE_CONFIG_DIR=~/.NAME claude`. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

Each launch's readable log, raw output or final result (`.raw.json`), event stream (`.activity.jsonl`, when recorded) and token usage (`.usage.json`) are kept. The token counts come from Claude Code's `result` records: input, cache-write, cache-read and output tokens per model, summed over every `result` record of the launch. A resumed session reports running totals; the adapter subtracts the totals Claude Code restored from the session transcript, so that each launch records only its own usage. The adapter also counts the agent's turns and tool calls in the session transcript (`$CLAUDE_CONFIG_DIR/projects/<directory>/<session ID>.jsonl`), when it exists. [Matrix row](README.md#row-token-usage)

### Usage across retries

Each launch records only its own usage, so the resource summary adds up every attempt of a retried or resumed turn. [Matrix row](README.md#row-usage-across-retries)

### Cost

The cost is the `total_cost_usd` that Claude Code reports, reduced for a resumed session like the token counts. The cost of native compaction is included. [Matrix row](README.md#row-cost)

### Quota check

Before each launch, and after a rate limit, Specular reads the selected account's subscription usage from Anthropic's OAuth usage endpoint with `curl` (`scripts/exp/usage.sh`), using the credentials in the alias's configuration directory, or in the login Keychain on macOS. When a window up to a day long (the five-hour window) is above `QUOTA_SHORT` (85% by default), or a longer one (the seven-day window) is above `QUOTA_LONG` (95% by default), Specular waits until the window resets, at most `QUOTA_MAX_WAITS` times (6 by default); a reset more than seven days away stops the run. `specular batch` takes the thresholds as `--threshold` (80% by default) and `--threshold-7day` (95% by default). When the usage cannot be read, for example without `curl`, Specular prints a warning and proceeds; after a rate limit it waits at least once anyway. [Matrix row](README.md#row-quota-check)

## Limitations

- **A zero exit is success.** A launch that exits 0 counts as successful even when Claude Code's stream has no successful final result ([Completion check](#completion-check)).
- **Turn limit.** `--max-turns` does not bound a Claude Code run ([Turn limit](#turn-limit)).
- **Sandboxed sessions cannot be resumed.** Under the default sandbox policy, Claude Code cannot write its session transcripts, so resuming a session fails; make `$CLAUDE_CONFIG_DIR/projects` writable ([Agent sandbox](#agent-sandbox)).
- **The alias is Claude Code's only.** `--claude-alias` selects a Claude Code account; other agents in a hybrid configuration ignore it ([Account selection](#account-selection)).
