# Agent support

Specular runs third-party coding-agent CLIs, called **agents**, to do the work of each phase. For each agent, an **adapter** turns Specular's launch options into the agent's command line and turns the agent's output back into Specular's logs, usage records and exit codes. This page shows what each adapter provides, so that you can choose an agent and know what to expect from a run.

- [Support tiers](#support-tiers) says how much each agent is used and tested.
- [The matrix](#capability-matrix) shows, for each agent and each capability, its support status.
- [Capabilities](#capabilities) defines each capability and says what Specular does when an agent does not provide it.

Each agent's page describes how its adapter provides each capability (flags, environment variables, files, protocols and required CLI versions), how to install and authenticate the agent, and its limitations. To add a page for a new agent, copy the [agent page template](_template.md).

| Agent | `--agent` value | Agent page |
|---|---|---|
| Claude Code | `claude-code` | [Claude Code](claude-code.md) |
| Codex | `codex` | [Codex](codex.md) |
| GitHub Copilot CLI | `copilot-cli` | [GitHub Copilot CLI](copilot-cli.md) |
| Cursor CLI | `cursor-cli` | [Cursor CLI](cursor-cli.md) |
| OpenCode | `opencode` | [OpenCode](opencode.md) |
| Pi | `pi` | [Pi](pi.md) |
| Antigravity CLI | `agy` | [Antigravity CLI](agy.md) |

## Support tiers

| Tier | Agents | CLI version last tested |
|---|---|---|
| Tested regularly | Claude Code, Codex | Claude Code 2.1.335, Codex 0.169.0 |
| Works, not tested regularly | Cursor CLI | 2026.12.01 |
| Experimental | GitHub Copilot CLI, OpenCode, Pi, Antigravity CLI | not recorded |

The tier says how much the Specular team runs an agent. The statuses in the matrix are read from Specular's code and say what the adapter does, not whether anyone has run it recently.

## Capability matrix

The statuses below were read from the code at commit [`86146013`](https://github.com/specular-org/Specular/commit/86146013346503092662e35a6a451a90317ea51b). A later change to an adapter may have changed a status; the change should then update this matrix and the agent's page.

| Symbol | Status | Meaning |
|---|---|---|
| ✓ | supported | The adapter provides the capability. |
| ◐ | partial | The adapter provides part of it; the footnote says which part. |
| ✗ | unsupported | The agent itself has no way to provide it. |
| … | pending | The agent could provide it, but Specular has not implemented it yet; the footnote says what happens instead. |

A footnote on a cell also records an agent whose fallback differs from the capability's default fallback.

| Capability | Claude Code | Codex | Copilot CLI | Cursor CLI | OpenCode | Pi | Antigravity CLI |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| **[Launch](#launch)** | | | | | | | |
| <a id="row-model-selection"></a>[Model selection](#model-selection) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| <a id="row-reasoning-effort"></a>[Reasoning effort](#reasoning-effort) | ✓ | ✓ | ◐[^cp-effort] | ◐[^cu-effort] | ✓ | ✓ | ✓ |
| <a id="row-turn-limit"></a>[Turn limit](#turn-limit) | …[^cc-turns] | ✗[^cx-turns] | ✓ | …[^turns-ignored] | …[^turns-ignored] | …[^turns-ignored] | …[^turns-ignored] |
| <a id="row-account-selection"></a>[Account selection](#account-selection) | ✓ | …[^cx-account] | …[^account-ambient] | …[^account-ambient] | …[^account-ambient] | …[^account-ambient] | …[^account-ambient] |
| <a id="row-system-prompt-delivery"></a>[System prompt delivery](#system-prompt-delivery) | ✓ | ◐[^cx-system] | ✓ | ✗ | ✓ | ✓ | …[^ag-system] |
| <a id="row-prompt-size"></a>[Prompt size](#prompt-size) | ✓ | ✓ | ✗ | ✓ | ✓ | ✓ | ✓ |
| **[Environment](#environment)** | | | | | | | |
| <a id="row-agent-sandbox"></a>[Agent sandbox](#agent-sandbox) | ◐[^cc-sandbox] | ◐[^cx-sandbox] | ✓[^cp-sandbox] | ✓ | …[^sandbox-pending] | …[^sandbox-pending] | ✓ |
| <a id="row-setup-time-skills-and-mcp"></a>[Setup-time skills and MCP](#setup-time-skills-and-mcp) | ✓ | ✓ | ✓[^cp-setup] | ✓ | ◐[^oc-setup] | ◐[^pi-setup] | ✓ |
| <a id="row-run-scoped-tools"></a>[Run-scoped tools](#run-scoped-tools) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | …[^ag-tools] |
| <a id="row-skill-references-in-prompts"></a>[Skill references in prompts](#skill-references-in-prompts) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| **[Quality gate](#quality-gate)** | | | | | | | |
| <a id="row-stop-gate"></a>[Stop gate](#stop-gate) | ✓ | ◐[^cx-gate] | …[^gate-pending] | …[^gate-pending] | …[^gate-pending] | …[^gate-pending] | …[^gate-pending] |
| **[Continuity](#continuity)** | | | | | | | |
| <a id="row-exact-resume"></a>[Exact resume](#exact-resume) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| <a id="row-native-compaction"></a>[Native compaction](#native-compaction) | ✓ | ◐[^cx-compaction] | ✓[^cp-compaction] | ✗ | ✓ | ✓ | …[^ag-compaction] |
| <a id="row-context-control"></a>[Context control](#context-control) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ◐[^ag-context] |
| <a id="row-final-answer-capture"></a>[Final answer capture](#final-answer-capture) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| **[Failure handling](#failure-handling)** | | | | | | | |
| <a id="row-completion-check"></a>[Completion check](#completion-check) | …[^cc-complete] | ◐[^cx-complete] | …[^cp-complete] | ✓ | ✓ | ✓ | ✓ |
| <a id="row-failure-reason"></a>[Failure reason](#failure-reason) | ✓ | …[^reason-pending] | …[^reason-pending] | ✓ | ✓ | ✓ | ✓ |
| <a id="row-rate-limit-detection"></a>[Rate-limit detection](#rate-limit-detection) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| <a id="row-policy-block-detection"></a>[Policy-block detection](#policy-block-detection) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| <a id="row-transient-recovery"></a>[Transient recovery](#transient-recovery) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| <a id="row-credential-refresh"></a>[Credential refresh](#credential-refresh) | ✓ | …[^cred-pending] | …[^cred-pending] | …[^cred-pending] | …[^cred-pending] | …[^cred-pending] | …[^cred-pending] |
| **[Accounting](#accounting)** | | | | | | | |
| <a id="row-token-usage"></a>[Token usage](#token-usage) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| <a id="row-usage-across-retries"></a>[Usage across retries](#usage-across-retries) | ✓ | ✓ | ✓ | ◐[^retry-partial] | ◐[^retry-partial] | ◐[^retry-partial] | ◐[^retry-partial] |
| <a id="row-cost"></a>[Cost](#cost) | ✓ | ◐[^cx-cost] | ✓ | ✗ | ✓ | ✓ | …[^ag-cost] |
| <a id="row-quota-check"></a>[Quota check](#quota-check) | ✓ | …[^cx-quota] | ✗ | ◐[^cu-quota] | …[^oc-quota] | ✗ | …[^ag-quota] |

## Capabilities

A capability is something Specular needs from an agent, named by its outcome. Behavior that Specular's shared code provides in the same way for every agent, such as stopping the agent's process group, the resume-state format, or the exit-code contract between adapters and the pipeline, is not listed.

Each definition ends with the **default fallback**: what Specular does when an agent does not provide the capability. A footnote in the matrix records an agent whose fallback differs.

### Launch

#### Model selection

The run chooses the agent's model with `--model`, the agent's model environment variable, or an agent profile's `model` in the agent configuration.
*Default fallback:* the agent's own default model is used.

#### Reasoning effort

The run chooses how much the model reasons with `--effort`, the agent's effort environment variable, or an agent profile's `effort`, and `run.json` records the choice.
*Default fallback:* the effort is ignored with a warning on every launch, and `run.json` still records the requested value.

#### Turn limit

`--max-turns` bounds how many turns the agent takes in one launch.
*Default fallback:* `--max-turns` is accepted and ignored without a warning.

#### Account selection

The run chooses which of several accounts of the same agent it uses, with `--claude-alias` or `CLAUDE_ALIAS`. The same account is used for the quota check and for native compaction.
*Default fallback:* the alias is ignored without a warning, and the agent uses the login stored in its default configuration directory, or in the one its own environment variable points to.

#### System prompt delivery

Specular's pinned rules reach the agent through the agent's own system-prompt mechanism, so they stay in effect after compaction and when a session is resumed. The task prompt also starts with the rules for every agent.
*Default fallback:* the rules are placed at the start of the task prompt only.

#### Prompt size

Prompts of any size reach the agent, because the adapter passes them on standard input rather than on the command line.
*Default fallback:* a prompt over the command-line limit stops the launch with an error that names the limit and suggests another agent.

### Environment

#### Agent sandbox

With `SPECULAR_SANDBOX=on`, the agent and every process it starts run inside Specular's sandbox, which allows writes only to the workspace and to the agent state directories the adapter names. See [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies).
*Default fallback:* the pipeline and each phase print a warning at start, and the agent runs without the sandbox.

#### Setup-time skills and MCP

`specular setup` installs Specular's skills and registers its three MCP servers where the agent finds them in interactive use.
*Default fallback:* setup skips the agent; install the skills and MCP servers by hand.

#### Run-scoped tools

The adapter gives the agent tools that exist only for one run: the TLC task tools (`specular_tlc`) and, in single-session and incremental runs, the context-control tools (`specular_context`). They are never written to the agent's own configuration.
*Default fallback:* the tools are not offered. The agent runs TLC through Specular's shell scripts, and requests confirmation through the `request.py` shell bridge.

#### Skill references in prompts

Specular's prompts name skills in a form the agent can load: a skill name, a plugin reference, or the path of the skill's `SKILL.md` in the Specular checkout.
*Default fallback:* the reference marker is removed and only the skill name is left in the prompt.

### Quality gate

#### Stop gate

The agent cannot end a phase until the phase's deliverables are present or it has declared failure in `BLOCKED.md`. Specular registers a hook that the agent runs when it is about to stop.
*Default fallback:* after the agents exit, the launcher audits each target's deliverables and reports missing ones (an alarm only; the exit code stays 0).

### Continuity

#### Exact resume

A retried or continued turn resumes the exact native session recorded for it, never "the latest" session, and is refused when that session is gone or belongs to another directory, model or effort.
*Default fallback:* the launch fails instead of starting a new session under the old ID.

#### Native compaction

Specular asks the agent to compact its own session (in single-session and incremental runs, and as a step of policy recovery) and then continues that session.
*Default fallback:* the compaction receipt is "failed" and the same conversation continues uncompacted; policy recovery skips its compaction step and starts a fresh conversation.

#### Context control

In single-session and incremental runs, the agent can hand control back to Specular's controller (to request confirmation or compaction) and be resumed in the same session.
*Default fallback:* the prompts tell the agent to request confirmation through the `request.py` shell bridge; they name no bridge for compaction requests.

#### Final answer capture

Specular reads the agent's final answer of a turn (verdict lines and the context-control yield line) separately from the rest of the transcript.
*Default fallback:* the turn is treated as incomplete.

### Failure handling

#### Completion check

A launch counts as successful only when the agent's output ends with a successful terminal record; a stream that stops between turns is a failure even if the CLI exits 0.
*Default fallback:* a zero exit is taken as success.

#### Failure reason

When the CLI fails, the phase failure shows one line saying why (for example not logged in, or an unknown model), and names the log that keeps the full text.
*Default fallback:* only the exit status is shown; the reason is in the phase log.

#### Rate-limit detection

The adapter recognizes the agent's rate-limit errors and exits with 75, so Specular waits for the quota to reset and resumes the same session.
*Default fallback:* a rate limit is an ordinary failure.

#### Policy-block detection

The adapter recognizes the provider's content-policy blocks and exits with 76, so Specular runs policy recovery (`--policy-retries`).
*Default fallback:* a policy block is an ordinary failure.

#### Transient recovery

The adapter recognizes temporary provider failures, including an unreachable API, and exits with 74, so Specular resumes the same session after a backoff.
*Default fallback:* a temporary failure is an ordinary failure.

#### Credential refresh

The adapter recognizes a failed refresh of the agent's login credentials and exits with 72, so Specular resumes the session up to twice.
*Default fallback:* the failure is an ordinary failure (exit 1), and the session is not resumed.

### Accounting

#### Token usage

Each launch records its token counts in the `.usage.json` file next to its log, and the resource summary adds them up.
*Default fallback:* the resource summary marks the phase's usage as incomplete.

#### Usage across retries

When a turn is retried or resumed, the resource summary counts each token once across all attempts.
*Default fallback:* the resource summary marks the phase's usage as incomplete.

#### Cost

Each launch records its cost in US dollars.
*Default fallback:* the cost is left empty, and the resource summary marks the cost as incomplete.

#### Quota check

Before a launch, and after a rate limit, Specular reads the account's remaining quota, waits for the reset when the quota is nearly used, and otherwise proceeds.
*Default fallback:* no check before launch; after a rate limit (exit 75), Specular prints "No quota reset endpoint for AGENT (reason)" and waits one hour before retrying.

[^cp-effort]: Effort is passed as `--reasoning-effort`, which needs Copilot CLI 1.0.4 or newer. With an older CLI the launch fails instead of ignoring the effort. There is no `COPILOT_EFFORT` variable, so an effort set only in the environment is not used, and `run.json` records no effort unless it came from `--effort`, `SPECULAR_EFFORT` or an agent profile.
[^cp-compaction]: Specular records no usage for the compaction itself, so the usage of a launch that included one is marked incomplete. Compaction runs through the Copilot Python SDK, which needs Python 3.11 or newer; without it, the default fallback applies.
[^cu-effort]: The effort is chosen through the model name, for example `grok-4.7-low`. `--effort`, `CURSOR_EFFORT` and an agent profile's `effort` are ignored with a warning on every launch, and `run.json` still records them.
[^cc-turns]: The adapter has deprecated `--max-turns`: it is accepted and ignored. The adapter also accepts `--max-budget`, passed to Claude Code as `--max-budget-usd`, but the pipeline never passes it.
[^cx-turns]: Unlike the default, the adapter requires `--max-turns` and exits when it is missing, then ignores it.
[^turns-ignored]: `--max-turns` is accepted and ignored without a warning (the default fallback).
[^cx-account]: The alias is ignored. An agent profile's `codex_profile` selects a Codex config profile (`$CODEX_HOME/<name>.config.toml`), which is a settings layer, not an account; the account is the one in `CODEX_HOME`, inherited from the environment.
[^account-ambient]: The alias is ignored without a warning (the default fallback). The agent uses the login in its default configuration directory, or in the one its own environment variable points to.
[^cx-system]: The rules are passed as Codex `developer_instructions`. When the user's `config.toml` sets its own `developer_instructions`, the adapter leaves it in place with a warning, and the rules reach Codex only through the task prompt.
[^ag-system]: The rules are placed at the start of the task prompt (the default fallback).
[^cc-sandbox]: The adapter makes no part of Claude Code's configuration directory writable, so Claude Code cannot write its session transcripts in the sandbox: resuming a sandboxed session fails with "No conversation found". Add `$CLAUDE_CONFIG_DIR/projects` to `SPECULAR_SANDBOX_EXTRA_WRITE` to resume.
[^cx-sandbox]: The adapter makes no part of `CODEX_HOME` writable, and under the default policy Codex fails at startup ("Read-only file system"); add `CODEX_HOME` to `SPECULAR_SANDBOX_EXTRA_WRITE`. The adapter also turns the sandbox on only when the value is exactly `on`. With any other spelling, such as `ON`, Codex runs without the sandbox and without the warning, although the rest of Specular reads the value in any letter case.
[^cp-sandbox]: Unlike the default, the launch fails when the installed Copilot CLI has no `--session-id` (older than 1.0.51). On Linux, sandboxed runs record no token usage until Copilot has run once outside the sandbox.
[^sandbox-pending]: The adapter does not wrap the agent in the sandbox. The run proceeds without it after a warning (the default fallback).
[^cp-setup]: Unlike the default, setup still installs the skills when the installed Copilot CLI is older than 1.0.21, and skips only the MCP registration, with an upgrade warning.
[^oc-setup]: `specular setup` installs the skills but registers no MCP servers for OpenCode.
[^pi-setup]: `specular setup` installs the skills but registers no MCP servers. Run-scoped tools reach Pi as extensions instead.
[^ag-tools]: The adapter passes neither the TLC task tools nor the context-control tools to Antigravity CLI (the default fallback); `specular setup` registers only the three static MCP servers.
[^cx-gate]: The hook is armed through `<git root>/.codex/hooks.json`. When that file already exists and was not written by Specular, the adapter leaves it in place, prints a warning, and runs without the gate (the default fallback then applies).
[^gate-pending]: No agent-side hook is registered. After the agents exit, the launcher audits the deliverables (the default fallback).
[^cx-compaction]: Compaction fails when the agent profile sets a `codex_profile`, because `codex app-server` takes no profile; policy recovery then skips its compaction step. The tokens used by a compaction are not priced.
[^ag-compaction]: Specular has no compactor for Antigravity CLI (the default fallback).
[^ag-context]: The adapter passes no context-control tools, so the agent can request confirmation only through the `request.py` shell bridge that the prompts name (the default fallback). The prompts name no bridge for compaction requests, and the turn still yields with its final text line.
[^cc-complete]: A failed or missing terminal `result` record is checked for rate limits, policy blocks, temporary failures and credential refresh, but when Claude Code exits 0 the launch counts as successful even without a successful result.
[^cx-complete]: The final answer comes from the `--output-last-message` file, and a missing file makes the turn incomplete. Otherwise a zero exit counts as success even when the stream has no `turn.completed` record.
[^cp-complete]: A zero exit counts as success even when the stream has no successful `result` record (the default fallback).
[^reason-pending]: When the CLI fails, the phase failure shows only the exit status; the reason is in the phase log (the default fallback).
[^cred-pending]: The adapter does not recognize a failed credential refresh, and turns an exit status of 72 from the CLI into 1 (the default fallback).
[^retry-partial]: Each launch records its own usage. When a turn was retried or resumed, only the last attempt is counted and the resource summary marks the usage as incomplete.
[^cx-cost]: The cost comes from `npx --yes ccusage@20.0.19 codex session`; without `npx`, or when it fails, the cost is left empty. Compactions are not priced.
[^ag-cost]: The adapter reads token counts from Antigravity CLI's stream and records no cost (the default fallback).
[^cx-quota]: Specular does not query Codex's quota yet (`codex app-server` reports plan limits); the default fallback applies.
[^cu-quota]: Off unless `SPECULAR_CURSOR_QUOTA=1` is set. The check reads an undocumented Cursor endpoint with the login from `cursor-agent login`, for the run's model; when the usage cannot be read, for example with `CURSOR_API_KEY`, the run proceeds without the check.
[^oc-quota]: Specular does not query quota for OpenCode, because the quota depends on the provider OpenCode is configured with; the default fallback applies.
[^ag-quota]: Specular does not query Antigravity CLI's quota yet (`agy -p /usage` reports it); the default fallback applies.
