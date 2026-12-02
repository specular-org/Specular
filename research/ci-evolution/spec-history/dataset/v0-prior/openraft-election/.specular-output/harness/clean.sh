#!/usr/bin/env bash
# Revert the instrumentation in the work-source copy back to the neutral baseline.
set -euo pipefail
SRC="${WORK_SOURCE:-/work/work-source}"
cd "$SRC" && git checkout -- . && git clean -fd openraft/src/tla_trace.rs >/dev/null 2>&1 || true
