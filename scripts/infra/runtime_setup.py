"""Isolated entry point for checkout and installed setup."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from specular import layout, registrations  # noqa: E402
from specular.runtime import ROOT, setup  # noqa: E402

if __name__ == "__main__":
    action = sys.argv[1]
    project = Path(sys.argv[2]) if layout.installed(ROOT) else ROOT
    if action in {"registration", "skills", "plugin", "claude-profile"}:
        try:
            if action == "claude-profile":
                registrations.show_claude_profile(project, sys.argv[3])
                sys.exit(0)
            if action == "plugin":
                registrations.remember(ROOT, registrations.locations(project)["codex"], plugin=True)
                broken = registrations.inspect_servers(ROOT, project, "codex", selected=True, plugin=True)
                sys.exit(3 if broken else 0)
            if action == "skills":
                registrations.remember(ROOT, Path(sys.argv[3]))
                if "--shadow-root" in sys.argv:
                    shadow = Path(sys.argv[sys.argv.index("--shadow-root") + 1])
                    registrations.receipt(ROOT, shadow).unlink(missing_ok=True)
                sys.exit(0)
            agent = sys.argv[3]
            # Copilot can also read servers from other configuration sources.
            if agent != "copilot":
                registrations.remember(ROOT, registrations.locations(project)[agent])
            sys.exit(registrations.reuse(ROOT, project, agent, sys.argv[4]))
        except (OSError, ValueError, EOFError) as exc:
            print(f"Cannot configure {sys.argv[3] if len(sys.argv) > 3 else action}: {exc}", file=sys.stderr)
            sys.exit(3)
    sys.exit(setup(action, project))
