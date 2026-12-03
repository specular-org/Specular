# Pi

Select Pi with `--agent=pi`, or with `"agent": "pi"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the executable `pi`. The adapter makes no version check. The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `pi --print --mode json --approve` in the step's working directory, so Pi prints its events as JSON lines and runs tools without asking. The prompt is passed on standard input. For each launch the adapter creates a private temporary directory and sets `TMPDIR` to it for Pi and every process Pi starts; Pi subagents can write their session files there, and the adapter reads their token usage from it before deleting it (see [Token usage](#token-usage)).

## Install and authenticate

Install the Pi CLI so that `pi` is on your `PATH`, and configure the authentication of your model provider in Pi itself; Specular uses Pi's existing provider authentication and has no login step of its own. Authenticate before starting a pipeline. `specular setup` then installs Specular's skills for Pi; see [Setup-time skills and MCP](#setup-time-skills-and-mcp).

## Launch

### Model selection

Set the model with `--model`, with `PI_MODEL`, or with an agent profile's `model`; the adapter passes it to Pi as `--model`. Pi model names use `provider/model` syntax. When none is set, Pi uses its own default model. [Matrix row](README.md#row-model-selection)

### Reasoning effort

Set the effort with `--effort`, with `PI_EFFORT`, or with an agent profile's `effort`; the adapter passes it to Pi as a thinking level, `--thinking`. The value is interpreted by Pi, and `run.json` records it. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`--max-turns` is accepted and ignored, without a warning. Pi runs until the agent ends its turn. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias` and `CLAUDE_ALIAS` are accepted and ignored. Pi uses the provider authentication configured in the Pi CLI. Apart from `TMPDIR`, the adapter passes the environment through unchanged, so Pi's own environment variables apply. [Matrix row](README.md#row-account-selection)

### System prompt delivery

Specular's rules are passed with `--append-system-prompt <file>`, which appends the file's contents to Pi's system prompt. Pi rebuilds its system prompt on every launch, including resumed sessions, and the adapter passes the option every time, so the rules stay in effect after compaction. [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

The prompt is passed on standard input, so its size is not limited by the command line. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

The adapter does not run Pi in Specular's sandbox. With `SPECULAR_SANDBOX=on`, the pipeline and each phase print `WARNING: SPECULAR_SANDBOX=on, but agent 'pi' does not support the sandbox; running it without the sandbox (supported: …)`, and Pi runs without it. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

When `pi` is on your `PATH`, `specular setup` offers to install Specular's skills into the `skills` directory of Pi's agent directory (`$PI_CODING_AGENT_DIR`, or `~/.pi/agent`). It registers no MCP servers for Pi. Pipeline runs do not depend on the installed skills, because the prompts name each skill's file in the checkout (see [Skill references in prompts](#skill-references-in-prompts)). [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

Specular gives Pi its run-scoped tools as Pi extensions, passed with `--extension` on every launch, rather than as MCP servers:

- The TLC task tools `start_tlc` and `wait_tlc` come from `tools/tlc_tools/pi-extension.js` in the Specular checkout, whenever the run provides TLC task tools. The extension calls Specular's TLC task worker directly, without an MCP transport. `wait_tlc` waits inside the tool, by default for up to one hour.
- In single-session and incremental runs, the context tools `request_bug_confirmation` and `request_context_compaction` come from `tools/context_control/pi-extension.js`. Each tool runs Specular's `request.py` and returns its yield instruction.

The extensions exist only for the launch that passes them; nothing is written to Pi's own configuration. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts refer to each skill by the path of its `SKILL.md` file under the Specular checkout ("read the local Specular skill file at …"), so the agent reads the checkout's copy whether or not the skill is installed. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

The adapter registers no stop hook with Pi. After the agents of a phase exit, the launcher audits each target's deliverables and reports missing ones. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

Specular records the session ID from the `id` of Pi's `session` event and resumes that exact session with `--session <id>`, never Pi's "continue the latest session". The recorded session is bound to the working directory, model and effort, and a resume with any of them changed is refused. The adapter does not check that Pi still stores the session. When the adapter runs without a resume state (outside the pipeline), it passes `--no-session`, so Pi keeps no session. [Matrix row](README.md#row-exact-resume)

### Native compaction

To compact, Specular starts `pi --mode rpc --session <id>` (with the session's `--model` and `--thinking`), checks through the RPC `get_state` call that Pi opened the same session, and sends `compact`. The compaction fails when Pi opened a different session, or returns no summary or no `firstKeptEntryId`. The tokens and cost of the compaction are added to the turn's usage. Compaction runs in single-session and incremental runs when the agent requests it with `request_context_compaction` (see [Context control](#context-control)), and as a step of policy recovery. [Matrix row](README.md#row-native-compaction)

### Context control

In single-session and incremental runs, the agent requests confirmation or compaction with the `request_bug_confirmation` and `request_context_compaction` tools (see [Run-scoped tools](#run-scoped-tools)), then ends its turn with the yield line the tool returns. The controller reads that line from the end of the readable log and resumes the same session. [Matrix row](README.md#row-context-control)

### Final answer capture

The final answer is the end of the readable log that the adapter writes from Pi's stream: the text deltas of the assistant's messages, or a message's full text when Pi streamed no deltas for it, and the text returned by a tool that ends the agent loop. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

The launch succeeds only when the last assistant `message_end` event of Pi's stream has the `stopReason` `stop`, or, when it is `toolUse`, a tool that ends the agent loop has completed (its result carries `terminate: true`) and an `agent_end` event follows. A stream that ends otherwise fails the launch even when Pi exits 0. [Matrix row](README.md#row-completion-check)

### Failure reason

When Pi exits with a non-zero status, the phase failure shows `pi adapter: CLI exited with status N:` followed by Pi's error: the `errorMessage` of an assistant message that stopped with `stopReason` `error` or `aborted`, or else the last line Pi printed after its final JSON event, or else the reason the completion check failed. When the full text is longer, the line names the phase log that keeps it. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

The adapter reads rate limits from an assistant message that stopped with `stopReason` `error` or `aborted`, and from Pi's `error` events. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

The adapter reads policy blocks from an assistant message that stopped with `stopReason` `error` or `aborted`, from Pi's `error` events, and from the last text Pi printed when it exits with a non-zero status. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

Temporary provider failures, including an unreachable API, are read from an assistant message that stopped with `stopReason` `error` or `aborted`, from Pi's `error` events, and from the last text Pi printed when it exits with a non-zero status. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

The adapter does not recognize a failed credential refresh. An exit status of 72 from Pi becomes 1, an ordinary failure. If the provider login has expired, authenticate again in Pi. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

Each run's readable log, raw event stream (`.activity.jsonl`), and token usage (`.usage.json`) are recorded. The token counts come from the `usage` of each assistant `message_end` event: input, output, cache-read and cache-write tokens.

Pi subagents run in sessions of their own. Their tokens are added to the launch's counts, and `.usage.json` also keeps the `parent`, `subagents` and `combined` totals separately. The adapter takes a subagent's usage from the result of the `subagent` tool when it is reported there, and otherwise reads it from the subagent's session file. It reads every `session.jsonl` file in the launch's private `TMPDIR`, and follows the session files that results name, including nested subagents. When a subagent's usage cannot be found or a session file cannot be read, `.usage.json` sets `usage_complete` to false and says why in `usage_warning`. [Matrix row](README.md#row-token-usage)

### Usage across retries

Each launch records only its own usage. When a turn was retried or resumed, the resource summary counts the last attempt and marks the usage as incomplete. [Matrix row](README.md#row-usage-across-retries)

### Cost

The cost is the sum of the `cost.total` that Pi reports in the usage of each assistant message, and of the cost of each subagent. The cost of a compaction is added as well. [Matrix row](README.md#row-cost)

### Quota check

Specular has no quota check for Pi, because Pi has no usage query. After a rate limit (exit 75), Specular prints `No quota reset endpoint for pi (pi has no usage query)` and waits one hour before retrying. [Matrix row](README.md#row-quota-check)

## Limitations

- **No sandbox.** `SPECULAR_SANDBOX=on` does not apply to Pi; the run proceeds without it after a warning ([Agent sandbox](#agent-sandbox)).
- **No MCP servers.** `specular setup` installs skills only, and Specular's three MCP servers are not set up for Pi. Only the TLC and context tools reach Pi, as extensions in pipeline runs ([Setup-time skills and MCP](#setup-time-skills-and-mcp), [Run-scoped tools](#run-scoped-tools)).
- **Private `TMPDIR`.** Pi and every command it runs see a `TMPDIR` that the adapter deletes when the launch ends, so files written there do not outlive the launch ([Token usage](#token-usage)).
- **Turn limit.** `--max-turns` does not bound a Pi run ([Turn limit](#turn-limit)).
- **No agent-side stop gate.** Missing deliverables are reported only after the agent exits ([Stop gate](#stop-gate)).
- **Usage of retried turns.** A retried or resumed turn counts only its last attempt, and the usage is marked incomplete ([Usage across retries](#usage-across-retries)).
