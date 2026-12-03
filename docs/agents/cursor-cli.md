# Cursor CLI

Select Cursor CLI with `--agent=cursor-cli`, or with `"agent": "cursor-cli"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the Cursor CLI executable `cursor-agent`. On each launch the adapter runs `cursor-agent --version` and prints a warning when the CLI is older than 2026.11.22, the oldest build it has been tested with; older builds still run. The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `cursor-agent -p --output-format stream-json --stream-partial-output --trust --force` in the step's working directory, so the agent edits files and runs shell commands without prompting. Without `--force`, Cursor rejects shell commands silently and still exits 0. `--stream-partial-output` keeps the boundary between messages: without it, Cursor joins the text the agent writes after a background command finishes onto its previous message, which can hide a final verdict line. The directories of the Specular checkout, the target repository and the work directory are added with `--add-dir` when they exist and differ from the working directory.

## Install and authenticate

Install the CLI with `curl https://cursor.com/install -fsS | bash`, then authenticate once with `cursor-agent login`, or set `CURSOR_API_KEY`. `specular setup` then installs Specular's skills and MCP servers for Cursor; see [Setup-time skills and MCP](#setup-time-skills-and-mcp).

## Launch

### Model selection

Set the model with `--model`, with `CURSOR_MODEL`, or with an agent profile's `model`; the adapter passes it to Cursor as `--model`. `cursor-agent models` lists the names. Avoid the `-fast` model variants unless you want Cursor's faster, higher-priced models.

```json
"profiles": {
  "cursor": {"agent": "cursor-cli", "model": "grok-4.7-low"}
}
```

[Matrix row](README.md#row-model-selection)

### Reasoning effort

Cursor CLI has no reasoning-effort option. The effort is part of the model name, so choose a model name that includes it, for example `grok-4.7-low` or `grok-4.7-high`. Names do not follow one pattern: some put the effort at the end, some in the middle (`claude-opus-5-thinking-high`), and some have no effort levels.

`--effort`, `CURSOR_EFFORT`, and an agent profile's `effort` are accepted, but Cursor does not use them: each agent launch prints a warning that the effort is ignored and names the model to use instead. `run.json` still records the requested effort. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`--max-turns` is accepted and ignored, without a warning. Cursor runs until the agent ends its turn. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias` and `CLAUDE_ALIAS` are accepted and ignored. Cursor uses the login stored by `cursor-agent login`, or `CURSOR_API_KEY`. The adapter passes the environment through unchanged, so `CURSOR_CONFIG_DIR` and `CURSOR_DATA_DIR`, when set, select Cursor's configuration and data directories. [Matrix row](README.md#row-account-selection)

### System prompt delivery

Cursor has no system-prompt option and reads rule files (`AGENTS.md`, `.cursor/rules`) only from the workspace, which Specular does not modify. The adapter therefore places Specular's rules at the start of the prompt, separated by a `---` line, unless the prompt already contains them. Your Cursor account's User Rules and Team Rules also apply; see [Limitations](#limitations). [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

The prompt is passed on standard input, so its size is not limited by the command line. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

With `SPECULAR_SANDBOX=on` (in any letter case), Cursor runs in Specular's sandbox (see [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies)). Cursor exits unless it can write its own state, so the sandbox also allows writes to this workspace's entries in Cursor's state directories, following the names Cursor CLI uses:

- `chats/<MD5 of the directory>` in Cursor's configuration directory (`~/.cursor`, or `CURSOR_CONFIG_DIR`);
- in `projects` under Cursor's data directory (`~/.cursor`, or `CURSOR_DATA_DIR`): the entries named after the directory, after its Git root, and after each directory Specular adds with `--add-dir` (Cursor trusts each one), and the directory of the workspace's worker socket.

On every launch, even with `--sandbox disabled`, Cursor checks that its own sandbox can run on this host: it writes a temporary policy file to `CURSOR_SANDBOX_POLICY_DIR` (`~/.cursor/sandbox-policies` by default), runs its sandbox helper with it, and deletes it. The adapter points `CURSOR_SANDBOX_POLICY_DIR` to a directory private to the launch, removed afterwards, so `~/.cursor/sandbox-policies`, which also holds the walk cache of Cursor's own sandbox, stays read-only. Everything else, including `mcp.json`, skills, rules, hooks, plugins, and other workspaces' chats and project data, stays read-only. If a Cursor CLI release names these entries differently, Cursor fails to start in the sandbox (for example `EROFS` or `Failed to trust workspace`); the adapter follows Cursor CLI 2026.12.01. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

`specular setup` installs the skills into `~/.cursor/skills` and registers Specular's three MCP servers in `~/.cursor/mcp.json`. It never overwrites an existing entry with the same name; it prints the entry to add by hand instead. Pipeline runs do not depend on the installed skills, but interactive use does. The Cursor editor reads the same `~/.cursor/mcp.json`, so the servers also appear there.

Cursor also loads skills from `~/.claude/skills`, `~/.codex/skills`, and `~/.agents/skills`. A skill in `~/.cursor/skills` takes precedence over one with the same name there, so rerun `specular setup` after moving or updating the checkout to keep the agent from reading another checkout's copy. [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

The TLC task tools (`specular_tlc`), and in single-session and incremental runs the context tools (`specular_context`), exist only for one run. Specular writes them into a temporary Cursor plugin and passes it with `--plugin-dir` on every Cursor launch, including resumed chats, then deletes it when the launch ends. The plugin is created in the run's `.tlc-tasks` directory, so one left behind by a launch that Specular had to kill stays inside the run. Cursor loads these servers without approval and does not add them to `~/.cursor/mcp.json` or the working directory, so they never appear outside Specular runs, and runs in the same directory do not affect each other. They appear to the agent as `plugin-specular-specular_tlc` and `plugin-specular-specular_context`. Cursor CLI builds without `--plugin-dir` reject the option and the launch fails; update the CLI to the tested version or later.

Cursor ends every MCP tool call after 60 seconds. Each TLC wait therefore returns after at most 45 seconds and the agent waits again. Other MCP calls that run longer than 60 seconds fail, and the agent falls back to the equivalent shell scripts. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts refer to each skill by the path of its `SKILL.md` file under the Specular checkout, so the agent reads the checkout's copy whether or not the skill is installed. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

The adapter registers no stop hook with Cursor. After the agents of a phase exit, the launcher audits each target's deliverables and reports missing ones. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

Specular records the chat ID from Cursor's stream (every event carries it as `session_id`) and resumes that exact chat with `--resume`, never with `--continue`. Cursor does not reject an unknown chat ID: it silently starts an empty chat under that ID. Before resuming, Specular therefore checks that Cursor still stores the chat (a `meta.json` or `store.db` under `$CURSOR_CONFIG_DIR/chats`, `$XDG_CONFIG_HOME/cursor/chats` when that exists, or `~/.cursor/chats`), and refuses to resume one that has been removed. If that directory does not exist, the check is skipped. [Matrix row](README.md#row-exact-resume)

### Native compaction

Cursor CLI has no command that compacts a conversation from a script. With `--orchestration=single-session` and `--incremental`, when the controller requests compaction, Specular records the compaction as failed and continues the same chat without compacting it; Cursor summarizes the conversation itself when the context window fills. Policy recovery likewise skips its compaction step for Cursor CLI: after the same-session continuations it starts a fresh conversation. [Matrix row](README.md#row-native-compaction)

### Context control

In single-session and incremental runs, the agent requests confirmation or compaction with the tools of the `plugin-specular-specular_context` server (see [Run-scoped tools](#run-scoped-tools)), then ends its turn with the yield line the tool returns. The controller reads that line from the end of the readable log and resumes the same chat. [Matrix row](README.md#row-context-control)

### Final answer capture

The final answer is the end of the readable log that the adapter writes from Cursor's stream. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

The launch succeeds only when Cursor's stream ends with a `result` event whose `subtype` is `success` or absent and whose `is_error` is not set. A stream that ends without a `result` event, or with a failed one, fails the launch even when Cursor exits 0. [Matrix row](README.md#row-completion-check)

### Failure reason

When Cursor exits with a non-zero status, the phase failure shows `cursor-cli adapter: CLI exited with status N:` followed by Cursor's error: the text of a failed `result` event, or else the last line Cursor printed after its final JSON event. When the full text is longer, the line names the phase log that keeps it. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

A failed `result` event whose text reports a rate or usage limit is a rate limit. Cursor usually reports these limits only as text on its error output, without an event, so the adapter also treats that final text as a rate limit when the stream did not end successfully. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

The adapter reads policy blocks from the text of a failed `result` event, and from the last text Cursor printed when it exits with a non-zero status. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

Temporary provider failures, including an unreachable API, are read from the text of a failed `result` event, and from the last text Cursor printed when it exits with a non-zero status. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

The adapter does not recognize a failed credential refresh. An exit status of 72 from Cursor becomes 1, an ordinary failure. If the login has expired, run `cursor-agent login` again. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

Each run's readable log, raw event stream (`.activity.jsonl`), and token usage (`.usage.json`) are recorded. The token counts come from the `usage` of Cursor's `result` event: input, output, reasoning, cache-read and cache-write tokens. Cursor's output count already includes the reasoning tokens. [Matrix row](README.md#row-token-usage)

### Usage across retries

Each launch records only its own usage. When a turn was retried or resumed, the resource summary counts the last attempt and marks the usage as incomplete. [Matrix row](README.md#row-usage-across-retries)

### Cost

Cursor reports no cost, so the cost is left empty and the resource summary marks Cursor cost as incomplete. [Matrix row](README.md#row-cost)

### Quota check

Specular checks your Cursor plan usage only when `SPECULAR_CURSOR_QUOTA=1` is set, because the check reads an endpoint Cursor does not document (the one behind the CLI's `/usage`), with the login stored by `cursor-agent login`. With it set, when the plan usage for a run's model is above the threshold (95% by default; `QUOTA_LONG`, or `--threshold-long` for `specular batch`), Specular waits for the billing cycle to reset if that is at most seven days away. Otherwise the run stops, and `specular batch` skips the task and continues with the queue. If the usage cannot be read, for example when `CURSOR_API_KEY` is set, the run proceeds without the check. [Matrix row](README.md#row-quota-check)

## Limitations

- **Account and team rules.** Cursor applies the User Rules of your Cursor account (Cursor Settings → Rules) and any Team Rules set by your team's administrators to every Specular run, including headless ones. They are stored with the account rather than on this machine, so they apply on every machine where you are logged in, and Specular cannot turn them off. A rule meant for interactive use can change Specular's results: for example, a rule asking for replies in another language makes agents write confirmation reports in that language. Review these rules before starting a run and remove ones that conflict with Specular's workflow.
- **State left in `~/.cursor`.** Cursor keeps chats and other per-directory state under `~/.cursor` for every working directory it runs in, including the temporary directories used for bug confirmation. Specular does not remove them.
- **Effort.** `--effort` does not change Cursor's effort; choose it in the model name ([Reasoning effort](#reasoning-effort)).
- **Turn limit.** `--max-turns` does not bound a Cursor run ([Turn limit](#turn-limit)).
- **No agent-side stop gate.** Missing deliverables are reported only after the agent exits ([Stop gate](#stop-gate)).
- **No scripted compaction.** Compaction requests and policy recovery continue the same chat or start a fresh one ([Native compaction](#native-compaction)).
- **60-second MCP calls.** MCP tool calls longer than 60 seconds fail ([Run-scoped tools](#run-scoped-tools)).
- **Sandbox state names.** The sandbox follows the state-directory names of Cursor CLI 2026.12.01; a release that renames them fails to start in the sandbox ([Agent sandbox](#agent-sandbox)).
