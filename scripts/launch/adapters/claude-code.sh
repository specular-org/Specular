#!/usr/bin/env bash
# Adapter: claude-code
# Capabilities: max-turns, mcp, auto-approve, background, stop-gate
#
# Thin shim → Python port (src/specular/adapters/claude_code.py). Forwards args
# verbatim; exit code (incl. 75 on rate limit) propagates via exec. Behavior
# pinned by tests/unit/adapters/test_claude_code.py. Original bash impl is in git history.
#
# Invoked by file path, NOT `python3 -m specular...`: -m would require exporting
# PYTHONPATH=src, which the spawned claude session inherits (every python the
# agent then runs inside the target repo would resolve `import specular` — and
# anything else under src/ — to this repo first), and -m puts the caller's CWD
# ahead of stdlib on sys.path (the pipeline runs from the analyzed repo, so a
# top-level json.py there would shadow `import json` inside the adapter). Path
# invocation pins sys.path[0] to the adapter's own directory and touches no env.
# Stdlib-only; runs under any python3 >= 3.10, no install or
# active venv needed.
set -euo pipefail
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SPECULAR_PYTHON:-python3}" -Es "$SCRIPT_DIR/../../../src/specular/adapters/claude_code.py" "$@"
