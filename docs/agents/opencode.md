# OpenCode

Select OpenCode with `--agent=opencode`, or with `"agent": "opencode"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the executable `opencode`. The adapter checks no version; it reads `opencode run --help` only for the option described below. The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `opencode run --format=json --thinking --dangerously-skip-permissions` in the step's working directory and passes the prompt on standard input. OpenCode rejects permission prompts in non-interactive runs unless `--dangerously-skip-permissions` is given. In single-session and incremental runs, the adapter reads `opencode run --help` and uses `--auto` instead when the CLI lists it, because newer OpenCode releases renamed the option. The adapter also sets `OPENCODE_FAKE_VCS=git`, and adds the Specular checkout, the target repository and the work directory to OpenCode's `external_directory` permission (through `OPENCODE_PERMISSION`), so the agent can read and write them without asking. Rules of your own in `OPENCODE_PERMISSION` are kept: a later rule for a specific path that asks or denies still applies.

## Install and authenticate

Install the CLI with `curl -fsSL https://opencode.ai/v2/install | bash`, or with `npm install -g @opencode/cli`; other methods are in the [OpenCode documentation](https://opencode.ai/docs). Then start `opencode` once and connect your model provider with its `/connect` command. Specular uses that provider configuration and passes the environment through unchanged. `specular setup` installs Specular's skills for OpenCode but registers no MCP servers; see [Setup-time skills and MCP](#setup-time-skills-and-mcp).

## Launch

### Model selection

Set the model with `--model`, with `OPENCODE_MODEL`, or with an agent profile's `model`, in OpenCode's `provider/model` form; the adapter passes it to OpenCode as `--model`. [Matrix row](README.md#row-model-selection)

### Reasoning effort

`--effort`, `OPENCODE_EFFORT` or an agent profile's `effort` is passed to OpenCode as `--variant`, OpenCode's name for a model's reasoning level. Which values exist depends on the model. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`--max-turns` is accepted and ignored, without a warning. OpenCode runs until the agent ends its turn. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias` and `CLAUDE_ALIAS` are accepted and ignored. OpenCode uses the provider authentication configured in OpenCode. [Matrix row](README.md#row-account-selection)

### System prompt delivery

OpenCode has no system-prompt option. The adapter copies Specular's rules to `specular-rules.md` in a private temporary directory and appends that path to the `instructions` list of the configuration it passes in `OPENCODE_CONFIG_CONTENT`. OpenCode reads every `instructions` file into the system prompt of each request, so the rules survive compaction and resumed sessions, and your own instruction files are kept. The directory is removed when the launch ends. When `OPENCODE_CONFIG_CONTENT` already sets an `instructions` value that is not a list, the adapter leaves it unchanged, and the rules reach OpenCode only through the task prompt. When the file cannot be copied, the adapter prints `system prompt not staged` and continues the same way. [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

The prompt is passed on standard input, so its size is not limited by the command line. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

The adapter does not run OpenCode in Specular's sandbox. With `SPECULAR_SANDBOX=on`, the pipeline and each phase print a warning, and OpenCode runs without the sandbox. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

When `opencode` is on `PATH`, `specular setup` asks whether to install Specular's skills for it and installs them into `$XDG_CONFIG_HOME/opencode/skills` (`~/.config/opencode/skills` by default). It registers no MCP servers for OpenCode: to use Specular's MCP servers interactively, add them to OpenCode's configuration yourself. Pipeline runs do not depend on either; see [Run-scoped tools](#run-scoped-tools) and [Skill references in prompts](#skill-references-in-prompts). [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

The TLC task tools (`specular_tlc`), and in single-session and incremental runs the context tools (`specular_context`), are added to the `mcp` section of the configuration the adapter passes in `OPENCODE_CONFIG_CONTENT`, as local servers. Nothing is written to OpenCode's configuration files. The TLC server's timeout is set two minutes longer than the longest TLC wait (one hour), so OpenCode does not cut a wait short. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts refer to each skill by the path of its `SKILL.md` file under the Specular checkout, so the agent reads the checkout's copy whether or not the skill is installed. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

The adapter registers no stop hook with OpenCode. After the agents of a phase exit, the launcher audits each target's deliverables and reports missing ones. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

Specular records the session ID from OpenCode's stream (the `sessionID` of its events) and resumes that exact session with `--session <ID>`, never with `--continue`, whose "latest session" is unsafe when runs share a directory. The launch fails instead of resuming when the saved session belongs to another directory, model or effort. The adapter does not check that OpenCode still stores the session. [Matrix row](README.md#row-exact-resume)

### Native compaction

With `--orchestration=single-session` and `--incremental`, when the controller requests compaction, and as a step of policy recovery, Specular compacts the session through OpenCode's server: it starts `opencode serve` on a free local port with a random password, checks that the session exists, and asks OpenCode to summarize it, with the session's model or else the model of its last answer. The compaction succeeds when OpenCode adds a completed summary message. Its tokens and cost are added to the launch's usage. When compaction fails, single-session and incremental runs continue the same session uncompacted, and policy recovery moves on to a fresh conversation. [Matrix row](README.md#row-native-compaction)

### Context control

In single-session and incremental runs, the agent requests confirmation or compaction with the tools of the `specular_context` server (see [Run-scoped tools](#run-scoped-tools)), then ends its turn with the yield line the tool returns. The controller reads that line from the end of the readable log and resumes the same session. [Matrix row](README.md#row-context-control)

### Final answer capture

The final answer is the end of the readable log that the adapter writes from the text parts of OpenCode's stream. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

The launch succeeds only when OpenCode's stream ends with a `step_finish` event whose reason is `stop`. A stream that ends without one, or with another reason, fails the launch even when OpenCode exits 0. [Matrix row](README.md#row-completion-check)

### Failure reason

When OpenCode exits with a non-zero status, the phase failure shows `opencode adapter: CLI exited with status N:` followed by the last line OpenCode printed after its final JSON event, or else Specular's note on how the stream ended (for example `final OpenCode step_finish reason was ...; expected stop`). The text of OpenCode's `error` events is not used here; it is in the phase log. When the full text is longer, the line names the phase log that keeps it. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

An `error` event whose text reports a rate limit is a rate limit. OpenCode may retry a failed provider request itself; when a new step or new text or tool activity follows the error and the stream then ends with `stop`, the error is treated as recovered. An exit status of 75 from OpenCode is passed on as a rate limit. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

The adapter reads policy blocks from OpenCode's `error` events, and from the last text OpenCode printed when it exits with a non-zero status. An error that OpenCode recovers from, as described under [Rate-limit detection](#rate-limit-detection), is not reported. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

Temporary provider failures, including an unreachable API, are read from OpenCode's `error` events, and from the last text OpenCode printed when it exits with a non-zero status. An error that OpenCode recovers from is not reported. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

The adapter does not recognize a failed credential refresh. An exit status of 72 (or 74) from OpenCode becomes 1, an ordinary failure. If the provider login has expired, authenticate again in OpenCode. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

The token counts come from the `tokens` of each `step_finish` event in OpenCode's stream: input, output, reasoning, cache-read and cache-write tokens. OpenCode's output count already includes the reasoning tokens. Sessions that the agent starts itself (subagents) do not appear in the stream, so after each launch the adapter also reads them from OpenCode's session database, `$XDG_DATA_HOME/opencode/opencode.db` (`~/.local/share/opencode/opencode.db` by default), read-only: it adds the `step-finish` parts of every session descended from the launch's session. When the session ID, the database or the session is missing, or the database cannot be read, the usage is recorded as incomplete with a warning. [Matrix row](README.md#row-token-usage)

### Usage across retries

Each launch records only its own usage. When a turn was retried or resumed, the resource summary counts the last attempt and marks the usage as incomplete. [Matrix row](README.md#row-usage-across-retries)

### Cost

The cost is the sum of the `cost` OpenCode reports on each `step_finish` event, including those of subagent sessions read from the session database. [Matrix row](README.md#row-cost)

### Quota check

The quota depends on the provider OpenCode is configured with, so Specular checks no quota before launch. After a rate limit, Specular prints `No quota reset endpoint for opencode (...)` and waits one hour before retrying. [Matrix row](README.md#row-quota-check)

## Limitations

- **No sandbox.** With `SPECULAR_SANDBOX=on`, OpenCode runs without the sandbox after a warning ([Agent sandbox](#agent-sandbox)).
- **No MCP servers from setup.** `specular setup` installs only the skills; add Specular's MCP servers to OpenCode yourself for interactive use ([Setup-time skills and MCP](#setup-time-skills-and-mcp)).
- **Turn limit.** `--max-turns` does not bound an OpenCode run ([Turn limit](#turn-limit)).
- **No agent-side stop gate.** Missing deliverables are reported only after the agent exits ([Stop gate](#stop-gate)).
- **Retried turns.** The usage of a retried or resumed turn counts only the last attempt and is marked incomplete ([Usage across retries](#usage-across-retries)).
- **Permissions.** Every OpenCode launch skips permission prompts, and the Specular checkout, the target repository and the work directory are opened to the agent (see the start of this page).
