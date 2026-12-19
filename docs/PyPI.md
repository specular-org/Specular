# Specular

Specular uses AI agents and TLA+ to find bugs in systems code.

Use Linux, macOS, or WSL2. Install Python 3.10 or later, Bash, Git, JDK 21, Maven, and a
[supported agent CLI](https://github.com/specular-org/Specular/tree/main/docs/agents).
Sign in to the agent.

To use Specular across projects, install it with pipx:

```sh
pipx install specular-cli
specular --version
specular setup
specular run --artifact=/absolute/path/to/project my-project
```

Alternatively, run `python -m pip install specular-cli` in a virtual environment.

In a terminal, setup asks before it downloads tools and builds the analyzer. You choose which agents to configure.
Specular stores runs and tools in `~/.specular` by default. To change this location, set `SPECULAR_HOME` before setup.
After an upgrade, run `specular setup --check`. To repair tools without changing agent profiles, run `specular setup --tools-only`.

Use a trusted project. Agents can execute commands and send code to their provider.
An agent run can incur charges.

See the [usage guide](https://github.com/specular-org/Specular/blob/main/docs/Usage.md)
for options, CI, and examples.
