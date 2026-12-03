# GitHub Copilot CLI

Select GitHub Copilot CLI with `--agent=copilot-cli`, or with `"agent": "copilot-cli"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the executable `copilot`. The adapter checks for options by reading `copilot --help` rather than by parsing the version: it fails before launching when the CLI does not list `--autopilot`. Every Specular launch passes a resume state, so the CLI must also list `--output-format`, `--resume` and `--session-id` (Copilot CLI 1.0.51 or newer); see [Exact resume](#exact-resume). The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

Specular runs `copilot -p <prompt> --allow-all --autopilot --silent --output-format json --stream on` in the step's working directory. `--allow-all` lets the agent run tools without prompting, `--autopilot` lets it continue on its own until the task is done, and `--silent` keeps the version-specific statistics footer out of the output. `--stream on` is added only when the CLI lists it.

## Install and authenticate

Install the CLI with `npm install -g @github/copilot` (Node.js 22 or newer), or on macOS and Linux with `curl -fsSL https://gh.io/copilot-install | bash`. Then run `copilot` once and log in with its `/login` command. For runs without an interactive login, set `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` (in that order of precedence) to a fine-grained personal access token with the "Copilot Requests" permission. Other install methods are in GitHub's [Copilot CLI installation guide](https://docs.github.com/en/copilot/how-tos/set-up/install-copilot-cli).

Specular uses the existing login or token and passes the environment through unchanged; `COPILOT_HOME`, when set, selects Copilot's configuration and state directory (`~/.copilot` by default).

`specular setup` installs Specular's skills and registers its three MCP servers for Copilot CLI; see [Setup-time skills and MCP](#setup-time-skills-and-mcp). Native compaction also needs the Copilot Python SDK, which setup installs into the context-control environment only with Python 3.11 or newer; setup prints a warning when it is missing.

## Launch

### Model selection

Set the model with `--model`, with `COPILOT_MODEL`, or with an agent profile's `model`; the adapter passes it to Copilot as `--model`. The adapter removes `COPILOT_MODEL` from the environment before starting Copilot, so `--model=` with an empty value returns to the model in Copilot's own settings. [Matrix row](README.md#row-model-selection)

### Reasoning effort

`--effort`, `SPECULAR_EFFORT` or an agent profile's `effort` is passed to Copilot as `--reasoning-effort` (or as `--effort` on a build that lists only that alias). The installed CLI must list one of them, which Copilot CLI 1.0.4 and newer do; otherwise the launch fails with `--effort requires Copilot CLI 1.0.4+`. There is no `COPILOT_EFFORT` variable. Without an effort, Copilot uses its configured default. [Matrix row](README.md#row-reasoning-effort)

### Turn limit

`--max-turns=N` is passed to Copilot as `--max-autopilot-continues N`, which bounds how many times autopilot continues on its own. `--max-turns=0` omits the option, so autopilot is not bounded. The reviews between steps pass a fixed value of 30 instead of the pipeline's `--max-turns`. [Matrix row](README.md#row-turn-limit)

### Account selection

`--claude-alias` and `CLAUDE_ALIAS` are accepted and ignored. Copilot uses the login stored in its configuration directory: `~/.copilot`, or `COPILOT_HOME` when set. [Matrix row](README.md#row-account-selection)

### System prompt delivery

Copilot CLI has no system-prompt option. The adapter copies Specular's rules to `AGENTS.md` in a private temporary directory and appends that directory to `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`, keeping any directories already listed there. Copilot loads the file as custom instructions into the system prompt of every session, including resumed ones, so the rules survive compaction. The directory is removed when the launch ends. If the file cannot be staged, the adapter prints `system prompt not staged; continuing without it`, and the rules reach Copilot only through the task prompt. [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

Copilot CLI takes the prompt only as a command-line argument (`-p`); it has no standard-input or prompt-file input. A single argument is limited to 128 KiB on Linux, so the adapter stops a prompt over 124,000 bytes before launching, with:

```text
copilot-cli adapter: prompt is N bytes, over the ~124000-byte limit the copilot CLI accepts as a command-line argument (it has no stdin/prompt-file input). Use --agent=codex or --agent=claude-code for large-context or --debate prompts.
```

The message is also written to the phase log. Debate turns, which embed a previous transcript, are the usual cause; run them with another agent. [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

With `SPECULAR_SANDBOX=on` (in any letter case), Copilot runs in Specular's sandbox (see [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies)). Copilot exits unless it can register its session, so the sandbox also allows writes to:

- this launch's session directory in `session-state` under Copilot's directory (`~/.copilot`, or `COPILOT_HOME`), and its lock in `session-state/.session-operation-locks`. For a new session the adapter chooses the ID up front with `--session-id`, and removes the directory afterwards if Copilot never wrote to it;
- the session database `session-store.db` and its `-wal`, `-shm` and `-journal` files, which hold the token usage reported in `.usage.json`.

Other sessions, settings, MCP configuration, agents, skills, hooks and plugins stay read-only. The launch fails when the CLI does not list `--session-id` (Copilot CLI older than 1.0.51), or when neither `HOME` nor `COPILOT_HOME` is set. With the network open, the sandbox also lets Copilot verify TLS certificates on macOS through the system's `trustd` service. On Linux, Copilot cannot create the session database inside the sandbox, so sandboxed runs record no token usage until Copilot has run once outside it. [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

`specular setup` asks whether to install for Copilot CLI and whether to install the skills globally or into this checkout:

- globally, into `~/.agents/skills`. Setup also removes Specular's own skill links from `$COPILOT_HOME/skills` (or `~/.copilot/skills`), which would otherwise take precedence, and an old Specular-owned `~/.github/skills`;
- locally, into `.github/skills` in the Specular checkout. Copilot finds them only when it starts in the checkout or one of its subdirectories.

With Copilot CLI 1.0.21 or newer, setup then registers Specular's three MCP servers with `copilot mcp add`. The registration is user-level and follows `COPILOT_HOME`, whatever the skill scope. An existing server with the same name is left unchanged and reported as a conflict, and when `mcp-config.json` is a symbolic link setup leaves it alone; in both cases, and when `copilot mcp add` fails, setup prints the command to run by hand. With an older Copilot CLI, setup installs the skills and skips MCP registration with an upgrade warning. [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

The TLC task tools (`specular_tlc`), and in single-session and incremental runs the context tools (`specular_context`), are passed to Copilot as JSON with `--additional-mcp-config` on each launch. Copilot takes one such configuration per launch: in single-session and incremental runs it holds both servers, otherwise only the TLC server. Nothing is written to Copilot's own MCP configuration. [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

Specular's prompts name each skill by its name only, which Copilot resolves among the installed skills. [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

Copilot CLI has no stop-hook mechanism, and the adapter registers none. After the agents of a phase exit, the launcher audits each target's deliverables and reports missing ones. [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

Specular records the session ID from Copilot's JSON stream: the `sessionId` of the `session.start` event, or the top-level `sessionId` of the final `result` event, because Copilot may start streaming after the session has been created. It resumes that exact session with `--resume <ID>`. The adapter refuses a saved ID that is not a full UUID, and never resumes with `--session-id`, which would create an empty session under a stale ID; `--resume` with a full UUID fails when no stored session matches. The launch fails instead of resuming when the saved session belongs to another directory, model or effort. [Matrix row](README.md#row-exact-resume)

### Native compaction

With `--orchestration=single-session` and `--incremental`, when the controller requests compaction, and as a step of policy recovery, Specular compacts the session through the Copilot Python SDK (`github-copilot-sdk` 1.0.13): the SDK starts `copilot` in the session's directory, Specular resumes the session with its model and effort, and calls the session's history compaction. The receipt records whether Copilot reported success. When compaction fails, single-session and incremental runs continue the same session uncompacted, and policy recovery moves on to a fresh conversation. The SDK needs Python 3.11 or newer in the context-control environment. The tokens a compaction uses are not recorded, so the usage of a launch that included one is marked incomplete. [Matrix row](README.md#row-native-compaction)

### Context control

In single-session and incremental runs, the agent requests confirmation or compaction with the tools of the `specular_context` server (see [Run-scoped tools](#run-scoped-tools)). Because autopilot would otherwise continue, the tool tells Copilot to yield by calling its native `task_complete` tool with the yield line as its summary, rather than by writing the line as text. The adapter writes a successful `task_complete` summary to the readable log as text, so the controller reads the yield line from the end of the log and resumes the same session. [Matrix row](README.md#row-context-control)

### Final answer capture

The final answer is the end of the readable log that the adapter writes from Copilot's stream: the text of `assistant.message` events and the summary of a successful `session.task_complete` event. [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

The adapter treats a final `result` event with a non-zero `exitCode` as a failure only when its text is classified as a rate limit, policy block or temporary failure. Otherwise, when Copilot exits 0 the launch succeeds, even when the stream has no `result` event. [Matrix row](README.md#row-completion-check)

### Failure reason

When Copilot exits with a non-zero status that is not classified, the adapter exits with the same status and prints no reason. Read Copilot's error in the phase log. [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

A `session.error` event, or a `result` event with a non-zero `exitCode`, whose text reports a rate limit is a rate limit. An exit status of 75 from Copilot is passed on as a rate limit. [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

The adapter reads policy blocks from `session.error` events and from `result` events with a non-zero `exitCode`, and, when Copilot exits with a non-zero status, from the last text it printed. With a Copilot CLI that has no JSON output, the adapter searches the failed log instead. [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

Temporary provider failures, including an unreachable API, are read from the same events as policy blocks, and from the last text Copilot printed when it exits with a non-zero status. [Matrix row](README.md#row-transient-recovery)

### Credential refresh

The adapter does not recognize a failed credential refresh. An exit status of 72 (or 74) from Copilot becomes 1, an ordinary failure. If the login has expired, log in to Copilot again. [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

Copilot's stream carries no token counts. After each launch, the adapter reads them from Copilot's session database, `session-store.db` in `COPILOT_HOME` (or `~/.copilot`), using the launch's exact session ID. It opens the database read-only and queries only the `assistant_usage_events` table, so no prompt, response or other session content is read or exported. Copilot counts cache reads and cache writes inside its input tokens; Specular subtracts both to get the uncached input, so cache traffic is not counted twice. Copilot's output count already includes the reasoning tokens.

The `.usage.json` file also keeps the request count, the tokens per model, the reasoning tokens, the duration, and the nano-AIU and AI Credits used. When the session ID, the database, its events or the expected table layout is missing, the usage is recorded as incomplete with a warning, never as zero. [Matrix row](README.md#row-token-usage)

### Usage across retries

The usage read from the database covers the whole session, so a resumed launch records a running total. The resource summary turns the running totals of a session into the usage of each launch, so each token is counted once. [Matrix row](README.md#row-usage-across-retries)

### Cost

The cost is computed from the nano-AIU in the session database with GitHub's fixed conversion: 1 AI Credit per 1,000,000,000 nano-AIU, and $0.01 per AI Credit. It is the value of the usage; the amount added to a bill may be lower when included or pooled credits cover it. [Matrix row](README.md#row-cost)

### Quota check

Copilot has no documented query for the remaining quota, so Specular checks no quota before launch. After a rate limit, Specular prints `No quota reset endpoint for copilot-cli (...)` and waits one hour before retrying. [Matrix row](README.md#row-quota-check)

## Limitations

- **Prompt size.** Prompts over about 124,000 bytes, such as debate turns, cannot be sent to Copilot ([Prompt size](#prompt-size)).
- **CLI version.** Specular launches need Copilot CLI 1.0.51 or newer with `--autopilot` and JSON output; `--effort` needs 1.0.4 or newer, and MCP registration in `specular setup` needs 1.0.21 or newer.
- **Effort in the environment.** There is no `COPILOT_EFFORT`; set the effort with `--effort`, `SPECULAR_EFFORT` or an agent profile ([Reasoning effort](#reasoning-effort)).
- **No completion check or failure reason.** A zero exit counts as success even without a final result, and a failed launch shows only its exit status; read the phase log ([Completion check](#completion-check), [Failure reason](#failure-reason)).
- **No agent-side stop gate.** Missing deliverables are reported only after the agent exits ([Stop gate](#stop-gate)).
- **Sandboxed usage on Linux.** Sandboxed runs record no token usage until Copilot has run once outside the sandbox ([Agent sandbox](#agent-sandbox)).
- **Compaction usage.** The tokens used by a compaction are not recorded ([Native compaction](#native-compaction)).
