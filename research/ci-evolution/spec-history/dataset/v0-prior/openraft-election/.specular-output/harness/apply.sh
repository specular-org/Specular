#!/usr/bin/env bash
# Apply the instrumentation patch to the writable work-source copy (idempotent).
# The patch is relative to the neutral baseline commit of /work/work-source.
set -euo pipefail
OUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${WORK_SOURCE:-/work/work-source}"
PATCH="$OUT/harness/patches/instrumentation.patch"
cd "$SRC"
if git apply --reverse --check "$PATCH" >/dev/null 2>&1; then
  echo "instrumentation already applied"
else
  git apply "$PATCH"
  echo "instrumentation applied"
fi
