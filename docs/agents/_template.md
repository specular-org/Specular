<!--
Agent page template. Copy this file to docs/agents/<agent name>.md and replace every
placeholder in angle brackets.

Rules:
- Keep the sections and the capabilities in this order: it is the order of the matrix
  in README.md.
- Describe the adapter's mechanism for each capability: the flags, environment
  variables, files, protocols and required CLI versions it uses, and what the user sees.
  When the agent does not provide a capability, say what happens instead.
- Never write a support status (supported, partial, unsupported, pending) on this page.
  The status lives only in the matrix; each entry links to its matrix row.
- When the adapter changes, update this page and the agent's matrix column together.
- Delete this comment.
-->

# <Agent display name>

Select <Agent display name> with `--agent=<agent name>`, or with `"agent": "<agent name>"` in an agent profile of a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular runs the executable `<executable>`. <Oldest CLI version the adapter accepts, or the version checks it makes.> The support tier and the CLI version last tested are in the [support tiers](README.md#support-tiers).

<How Specular runs the agent: the base command line and what each fixed option is for.>

## Install and authenticate

<How to install the CLI, how to log in, and what `specular setup` does for this agent.>

## Launch

### Model selection

<Mechanism.> [Matrix row](README.md#row-model-selection)

### Reasoning effort

<Mechanism.> [Matrix row](README.md#row-reasoning-effort)

### Turn limit

<Mechanism.> [Matrix row](README.md#row-turn-limit)

### Account selection

<Mechanism.> [Matrix row](README.md#row-account-selection)

### System prompt delivery

<Mechanism.> [Matrix row](README.md#row-system-prompt-delivery)

### Prompt size

<Mechanism.> [Matrix row](README.md#row-prompt-size)

## Environment

### Agent sandbox

<Mechanism.> [Matrix row](README.md#row-agent-sandbox)

### Setup-time skills and MCP

<Mechanism.> [Matrix row](README.md#row-setup-time-skills-and-mcp)

### Run-scoped tools

<Mechanism.> [Matrix row](README.md#row-run-scoped-tools)

### Skill references in prompts

<Mechanism.> [Matrix row](README.md#row-skill-references-in-prompts)

## Quality gate

### Stop gate

<Mechanism.> [Matrix row](README.md#row-stop-gate)

## Continuity

### Exact resume

<Mechanism.> [Matrix row](README.md#row-exact-resume)

### Native compaction

<Mechanism.> [Matrix row](README.md#row-native-compaction)

### Context control

<Mechanism.> [Matrix row](README.md#row-context-control)

### Final answer capture

<Mechanism.> [Matrix row](README.md#row-final-answer-capture)

## Failure handling

### Completion check

<Mechanism.> [Matrix row](README.md#row-completion-check)

### Failure reason

<Mechanism.> [Matrix row](README.md#row-failure-reason)

### Rate-limit detection

<Mechanism.> [Matrix row](README.md#row-rate-limit-detection)

### Policy-block detection

<Mechanism.> [Matrix row](README.md#row-policy-block-detection)

### Transient recovery

<Mechanism.> [Matrix row](README.md#row-transient-recovery)

### Credential refresh

<Mechanism.> [Matrix row](README.md#row-credential-refresh)

## Accounting

### Token usage

<Mechanism.> [Matrix row](README.md#row-token-usage)

### Usage across retries

<Mechanism.> [Matrix row](README.md#row-usage-across-retries)

### Cost

<Mechanism.> [Matrix row](README.md#row-cost)

### Quota check

<Mechanism.> [Matrix row](README.md#row-quota-check)

## Limitations

- <A known problem, what the user sees, and how to work around it.>
