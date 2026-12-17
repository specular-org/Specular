# Codex

Codex (`--agent=codex`) can also run models from other providers through Codex config profiles; see [Models and accounts](#models-and-accounts).

## Setup

Install the [Codex CLI](https://github.com/openai/codex) and log in with it. Specular uses the login and configuration in `CODEX_HOME` (`~/.codex` by default).

For Codex, `specular setup` offers two options:

- `y` installs skills in `~/.agents/skills` globally or `.agents/skills` in the [selected project](README.md). Both options register MCP servers with `codex mcp add`.
- `plugin` installs `specular-codex@specular` for the entire profile. Setup asks before it changes the profile. To update the plugin, run setup and select `plugin` again.

Specular checks the local Specular marketplace first. If the plugin is unavailable, Specular looks for the standalone skill.
If neither is available, Specular gives Codex the path to the bundled skill file.
This works for analysis after `specular setup --tools-only`. It does not change your profile or install MCP servers.
For the full integration, run `specular setup` and select one of the two options above.

An existing MCP server with the same name can override a plugin server.
If setup reports a conflict, inspect the named entry before you change it. Specular does not replace custom servers.

## Models and accounts

Codex also reads `CODEX_MODEL` and `CODEX_EFFORT`. Without them it uses the values in its `config.toml`.

An agent profile's `codex_profile` selects a Codex config profile, a file `$CODEX_HOME/NAME.config.toml` that Codex layers over `config.toml`. It is a settings layer, not an account, and is mainly used to run an agent profile on another provider's model, as described in [Use other model providers with Codex](../codex-model-providers.md). The file must exist; otherwise the launch stops instead of quietly falling back to the base configuration.

## Resource monitoring

Specular reads Codex's token usage and cost after each launch with `ccusage`, which it runs through `npx`. This needs Node.js and, the first time, network access to download `ccusage`; without them the run continues and the summary marks the usage as incomplete.

Specular cannot read the Codex quota, so it waits one hour after a rate limit.
