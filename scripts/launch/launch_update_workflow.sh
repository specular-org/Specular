#!/usr/bin/env bash
# Run the update workflow, given its run.py and arguments.
set -euo pipefail
exec "${SPECULAR_PYTHON:-python3}" "$@"
