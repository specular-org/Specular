#!/usr/bin/env bash
# Draw diagrams for reproduced model-checking findings.
set -euo pipefail
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SPECULAR_PYTHON:-python3}" -I "$SCRIPT_DIR/../../src/specular/phaselib.py" finding_diagrams "$@"
