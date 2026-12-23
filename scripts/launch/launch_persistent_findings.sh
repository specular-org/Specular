#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SPECULAR_PYTHON:-python3}" -I "$SCRIPT_DIR/../../src/specular/persistent_findings.py" "$@"
