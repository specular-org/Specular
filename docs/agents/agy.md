# Antigravity CLI

Select Antigravity CLI with `--agent=agy`, or with `"agent": "agy"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the executable `agy`. The adapter makes no version check. The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `agy --input-format stream-json --output-format stream-json --dangerously-skip-permissions --disable-slash-commands --settings '{"allowNonWorkspaceAccess":true}'` in the step's working directory, so the agent runs tools without asking and may work outside its workspace, and prompt text is never read as a slash command. The prompt reaches `agy` on standard input as a single JSON `user` event. The directories of the Specular checkout, the target repository and the work directory are added with `--add-dir` when they exist and differ from the working directory.

## Install and authenticate

Install Antigravity CLI so that `agy` is on your `PATH`, then authenticate once in an interactive `agy` session; Specular uses that existing authentication. `specular setup` then installs Specular's skills and MCP servers for Antigravity CLI; see [Setup-time skills and MCP](#setup-time-skills-and-mcp).

## Launch

### Model selection

Set the model with `--model`, with `AGY_MODEL`, or with an agent profile's `model`; the adapter passes it to `agy` as `--model`. `agy models` lists the model slugs. When none is set, Antigravity CLI uses its own default model. [Matrix row](README.md#row-model-selection)

### Reasoning effort

Set the effort with `--effort`, with `AGY_EFFORT`, or with an agent profile's `effort`; the adapter passes it to `agy` as `--effort`. The value is interpreted by Antigravity CLI, and `run.json` records it. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`--max-turns` is accepted and ignored, without a warning. Antigravity CLI runs until the agent ends its turn. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias` and `CLAUDE_ALIAS` are accepted and ignored. Antigravity CLI uses the login stored by an interactive `agy` session. The adapter passes the environment through unchanged. [Matrix row](README.md#row-account-selection)

### System prompt delivery

The adapter places Specular's rules at the start of the prompt, separated by a `---` line, unless the prompt already contains them. It does this on every launch, including resumed conversations, so a continuation prompt also starts with the rules. [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

The adapter writes the prompt into a temporary file as one JSON line, `{"event": "user", "message": {"content": …}}`, and passes that file on standard input (`--input-format stream-json`), so the prompt's size is not limited by the command line. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

With `SPECULAR_SANDBOX=on` (in any letter case), Antigravity CLI runs in Specular's sandbox (see [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies)). Antigravity CLI saves its conversations (the ones a resume continues), transcripts, caches and logs in `~/.gemini/antigravity-cli` and exits on a conversation it cannot save there, so the sandbox also allows writes to that directory. The adapter creates the directory first, because the sandbox ignores a write path that does not exist; when it cannot, the launch fails. The rest of `~/.gemini`, including Antigravity CLI's settings, skills, hooks and MCP configuration, stays read-only.

On macOS, Antigravity CLI runs are also allowed to open pseudo-terminals, which it uses to run shell commands; without them it fails with `failed to create PTY: operation not permitted`. With the network open, the sandbox also lets Antigravity CLI verify TLS certificates on macOS, which it does through the system's `trustd` service. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

When `agy` is on your `PATH`, `specular setup` asks once whether to install Specular's skills for it; on yes, it installs them into `.agents/skills` in the Specular checkout and registers Specular's three MCP servers (`tracedebugger`, `spec_analyzer` and `inv_checking_tool`) with `agy mcp add --env SPECULAR_ROOT=<checkout> <name> <python> <server>`. When `agy mcp add` fails, setup prints that command to run by hand. Pipeline runs do not depend on the installed skills, because the prompts name each skill's file in the checkout (see [Skill references in prompts](#skill-references-in-prompts)). [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

The adapter passes no run-scoped tools to Antigravity CLI: neither the TLC task tools (`specular_tlc`) nor, in single-session and incremental runs, the context tools (`specular_context`). The agent runs TLC through Specular's shell scripts, and requests confirmation through the `request.py` shell bridge (see [Context control](#context-control)). Only the three MCP servers registered by `specular setup` are available. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts refer to each skill by the path of its `SKILL.md` file under the Specular checkout ("read the local Specular skill file at …"), so the agent reads the checkout's copy whether or not the skill is installed. The checkout is added with `--add-dir` so that the agent can read it. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

The adapter registers no stop hook with Antigravity CLI. After the agents of a phase exit, the launcher audits each target's deliverables and reports missing ones. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

Specular records the conversation ID from Antigravity CLI's stream (`conversation_id`, at the top level of an event or inside its `result` or `step_update`) and resumes that exact conversation with `--conversation <id>`. The recorded conversation is bound to the working directory, model and effort, and a resume with any of them changed is refused. The adapter does not check that Antigravity CLI still stores the conversation. [Matrix row](README.md#row-exact-resume)

### Native compaction

Specular has no compactor for Antigravity CLI. With `--orchestration=single-session` and `--incremental`, if the agent requests compaction (the prompts name no way to do so without the context tools; see [Context control](#context-control)), Specular records the compaction as failed ("Native compaction is not available for agy") and continues the same conversation without compacting it. Policy recovery likewise skips its compaction step for `agy`: after the same-session continuations it starts a fresh conversation. [Matrix row](README.md#row-native-compaction)

### Context control

The adapter passes no context tools, so in single-session and incremental runs the agent requests confirmation by running `python3 "$SPECULAR_ROOT/tools/context_control/request.py" --confirm`, as the prompts instruct when the `request_bug_confirmation` tool is unavailable, and ends its turn with the yield line that `request.py` prints. The controller reads that line from the end of the readable log and resumes the same conversation. The prompts name no such bridge for compaction requests and tell the agent to continue without compaction when the tool is absent. [Matrix row](README.md#row-context-control)

### Final answer capture

The final answer is the end of the readable log that the adapter writes from the text deltas of Antigravity CLI's `agent_response` steps. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

The launch succeeds only when Antigravity CLI's stream ends with a `result` event whose `status` is `SUCCESS`. A stream that ends without a `result` event, or with another status, fails the launch even when `agy` exits 0. [Matrix row](README.md#row-completion-check)

### Failure reason

When `agy` exits with a non-zero status, the phase failure shows `agy adapter: CLI exited with status N:` followed by the error: the `error` of a failed `result` event (or its status), or else the last line `agy` printed after its final JSON event, or else the reason the completion check failed (for example `stream ended without an agy result event`). When the full text is longer, the line names the phase log that keeps it. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

A `result` event whose `status` is not `SUCCESS` and whose `error` reports a rate limit, a usage limit or an exhausted quota (for example `429` or `RESOURCE_EXHAUSTED`) is a rate limit. The adapter reads only that `error` text, never the agent's response. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

The adapter reads policy blocks from the `error` of a failed `result` event, and from the last text `agy` printed when it exits with a non-zero status. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

Antigravity CLI retries provider failures itself and reports them only in a failed `result` event's `error`, after its own retries are exhausted, for example `API error (attempt 1): UNAVAILABLE (code 503): The service is currently unavailable.` Besides Specular's general patterns for temporary failures, the adapter treats these `error` texts as temporary: an HTTP 500, 502, 503 or 504 (`(code 503)`), `MODEL_CAPACITY_EXHAUSTED`, an error of the form `API error (attempt N): request failed: …: EOF` (or `unexpected EOF`), and `The stream was interrupted. Please continue the task you were working on.` It also reads temporary failures from the last text `agy` printed when it exits with a non-zero status. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

The adapter does not recognize a failed credential refresh. An exit status of 72 from `agy` becomes 1, an ordinary failure. If the login has expired, authenticate again in an interactive `agy` session. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

Each run's readable log, raw event stream (`.activity.jsonl`), and token usage (`.usage.json`) are recorded. The token counts are the sum of the `usage` of each finished (`DONE`) `step_update` event: input, output, thinking and cache-read tokens. The output count already includes the thinking tokens. Antigravity CLI reports no cache-write tokens. [Matrix row](README.md#row-token-usage)

### Usage across retries

Each launch records only its own usage. When a turn was retried or resumed, the resource summary counts the last attempt and marks the usage as incomplete. [Matrix row](README.md#row-usage-across-retries)

### Cost

The adapter reads no cost from Antigravity CLI's stream, so the cost is left empty and the resource summary marks the cost as incomplete. [Matrix row](README.md#row-cost)

### Quota check

Specular does not read the quota that `agy -p /usage` reports. After a rate limit (exit 75), Specular prints `No quota reset endpoint for agy (agy -p /usage reports remaining quota, not wired up yet)` and waits one hour before retrying. [Matrix row](README.md#row-quota-check)

## Limitations

- **No run-scoped tools.** The TLC task tools and the context tools are not offered; the agent uses Specular's shell scripts and the `request.py` bridge instead ([Run-scoped tools](#run-scoped-tools)).
- **No compaction.** Compaction requests and policy recovery continue the same conversation or start a fresh one ([Native compaction](#native-compaction)).
- **Rules in the prompt.** Specular's rules are part of each prompt, not of a system prompt, so they appear in the transcript ([System prompt delivery](#system-prompt-delivery)).
- **No cost.** The cost of Antigravity CLI runs is not recorded ([Cost](#cost)).
- **Turn limit.** `--max-turns` does not bound an Antigravity CLI run ([Turn limit](#turn-limit)).
- **No agent-side stop gate.** Missing deliverables are reported only after the agent exits ([Stop gate](#stop-gate)).
- **Usage of retried turns.** A retried or resumed turn counts only its last attempt, and the usage is marked incomplete ([Usage across retries](#usage-across-retries)).
