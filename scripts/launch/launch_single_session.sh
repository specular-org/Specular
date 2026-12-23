#!/usr/bin/env bash
# Run one single-session main session per target (analysis through validation).
set -euo pipefail
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SPECULAR_PYTHON:-python3}" -I "$SCRIPT_DIR/../../src/specular/phaselib.py" main "$@"
