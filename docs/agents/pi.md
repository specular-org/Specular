# Pi

Pi (`--agent=pi`) can run models from many providers. `specular setup` does not register MCP servers for it.

## Setup

Install the [Pi CLI](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) so that `pi` is on your `PATH`, and configure your model provider's login in Pi itself.

`specular setup` installs the skills into the `skills` directory of Pi's agent directory (`~/.pi/agent`, or `$PI_CODING_AGENT_DIR`) but does not register Specular's MCP servers. Pipeline runs do not need them: Specular gives Pi the tools a run needs on its own.

## Models and accounts

Specular's Pi adapter also reads `PI_MODEL` and `PI_EFFORT`. Model names take Pi's `provider/model` form, for example `--model=PROVIDER/MODEL`. Pi calls the effort the thinking level.

## Sandbox

In the sandbox, Pi uses `specular-sandbox/<hash>` inside its agent directory as its agent directory, and can write only there. The hash comes from the real path of the directory Pi runs in, so runs in different directories don't share sessions or files. Specular links everything else in the agent directory into it, so Pi reads your settings, models, extensions and skills but cannot change them. `auth.json`, `models-store.json` and `mcp-auth.json` are hard links to your files, so a login or token refresh reaches them; if one of them is on another file system than the agent directory, Specular stops before starting Pi.

Sandboxed runs keep their sessions in `specular-sandbox/<hash>/sessions` and ignore `PI_CODING_AGENT_SESSION_DIR` and the `sessionDir` setting, so `pi --resume` outside the sandbox does not list them.

## Resource monitoring

Pi has no way to report the remaining quota, so Specular waits one hour after a rate limit.

## Other notes

Specular gives each Pi launch its own temporary directory as `TMPDIR` and deletes it when the launch ends. Files that Pi or the commands it runs write to `TMPDIR` do not outlive the launch.
