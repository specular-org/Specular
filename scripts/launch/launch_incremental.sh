#!/usr/bin/env bash
# Run one Agent through the complete incremental-modeling skill.
set -euo pipefail
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SPECULAR_PYTHON:-python3}" -I "$SCRIPT_DIR/../../src/specular/phaselib.py" incremental "$@"
