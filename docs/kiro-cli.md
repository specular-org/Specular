# Kiro CLI

Select Kiro CLI with `--agent=kiro-cli`, or with `"agent": "kiro-cli"` in a profile of a [hybrid agent configuration](Usage.md#hybrid-agent-configuration). Specular runs the Kiro CLI executable `kiro-cli`. It has been tested with Kiro CLI 3.7.1 on Linux; older builds still run but print a warning. Kiro CLI 3.5.0 or newer is required for the error details Specular uses to classify failures.

## Install and authenticate

Install the CLI from [kiro.dev/cli](https://kiro.dev/cli), then authenticate once with `kiro-cli login`, or set `KIRO_API_KEY` for headless use. Kiro uses a stored login in preference to `KIRO_API_KEY`; run `kiro-cli logout` to use the key. `specular setup` then installs Specular's skills and MCP servers for Kiro; see [Skills and MCP servers](#skills-and-mcp-servers).

## Models and reasoning effort

Set the model with `--model`, with `KIRO_MODEL`, or with a profile's `model`. `kiro-cli chat --list-models` lists the model IDs, for example `claude-sonnet-5.5`.

Set the reasoning effort with `--effort`, with `KIRO_EFFORT`, or with a profile's `effort`. Specular passes it to Kiro as `--effort`, and the levels a model accepts depend on the model. Without a model or effort, Kiro uses its own defaults (the `chat.defaultModel` setting, or the selected agent's model).

```json
"profiles": {
  "kiro": {"agent": "kiro-cli", "model": "claude-sonnet-5.5", "effort": "high"}
}
```

## How Specular runs Kiro

Specular runs `kiro-cli chat --v3 --no-interactive --trust-all-tools --output-format stream-json` in the step's working directory, so the agent edits files and runs shell commands without prompting. The prompt is passed on standard input, so its size is not limited by the command line.

A headless Kiro run loads the hooks, agents, and MCP servers of the directory it runs in, including a `.kiro` directory that the analyzed repository ships, without asking. Specular does not change that. Run Specular on repositories you are willing to execute code from, as with any agent.

Kiro takes its system prompt from an agent configuration, so Specular places its rules at the start of the prompt instead of writing a configuration into your repository or your Kiro settings. Skills are referenced by their file paths under the Specular checkout. Kiro still applies your own steering files and global settings from `~/.kiro` to every run.

Each run's readable log, raw event stream (`.activity.jsonl`), and usage (`.usage.json`) are recorded. The activity stream leaves out Kiro's bookkeeping updates and the output of successful tool calls. Kiro reports no token counts and no dollar cost; it reports the credits each turn used. Specular records them as `credits` in `.usage.json`, and the token counts and `total_cost_usd` stay at zero and `null`, so the resource summary marks Kiro cost as incomplete.

Specular resumes the exact Kiro session recorded for a turn with `--resume-id`, never `--resume`, which takes the newest session of the directory. Kiro refuses an unknown session ID, so a session that has been deleted is reported instead of replaced by an empty one.

## Failures and retries

Kiro ends a failed run with a `runError` record whose `errorType` and `retryErrorType` fields are present when the backend classified the error. Specular treats a throttling error (`ThrottlingException`, `THROTTLING`) as a rate limit, and a server error (`SERVER_ERROR`) as a temporary failure that it resumes in the same session. Other failures, such as an unknown model or a missing login, are shown with Kiro's own message next to the phase failure.

## Skills and MCP servers

`specular setup` installs the skills into `~/.kiro/skills` and registers Specular's three MCP servers with `kiro-cli mcp add --scope global`. It does not overwrite an existing server of the same name; it prints the command to run by hand with `--force` instead. Pipeline runs do not depend on the installed skills, but interactive use does. Rerun `specular setup` after moving or updating the checkout.

The TLC task tools (`specular_tlc`) and the context tools (`specular_context`) exist only for one run. Specular does not pass them to Kiro, because Kiro has no option to add an MCP server for a single launch without writing a configuration file into the working directory or into your Kiro settings. The agent uses the equivalent shell scripts for TLC tasks. `--orchestration=single-session` and `--incremental` rely on the context tools and have not been tested with Kiro CLI.

## Usage check

Specular has no usage check for Kiro CLI, so it relies on the adapter reporting a rate limit.

## Single-session and incremental runs

Kiro CLI has no command that compacts a conversation from a script. Policy recovery skips its compaction step for Kiro CLI: after the same-session continuations it starts a fresh conversation.

## Sandbox

`SPECULAR_SANDBOX=on` does not support Kiro CLI. Specular prints a warning and runs Kiro without Specular's sandbox. Kiro has a sandbox of its own, which you can configure with its `sandbox.json` settings.
