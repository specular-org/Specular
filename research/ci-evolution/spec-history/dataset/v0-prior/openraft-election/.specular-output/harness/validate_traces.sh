#!/usr/bin/env bash
# Trace validation: same TLC invocation as the trace-debugger MCP tool
# (-lncheck final, TraceMatched property), but with TLC state under /dev/shm and logs kept.
# Usage (from .specular-output/): bash harness/validate_traces.sh [trace.ndjson ...]
set -uo pipefail
OUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SPEC="$OUT/spec"
LOGDIR="${LOGDIR:-$SPEC/output/trace_validation}"
STATE_ROOT="${TLC_STATE_ROOT:-/dev/shm/specular-init-case-011}"
mkdir -p "$LOGDIR" "$STATE_ROOT"
CP=/work/lib/tla2tools.jar:/work/lib/CommunityModules-deps.jar
files=("$@")
if [ ${#files[@]} -eq 0 ]; then files=("$OUT"/traces/*.ndjson); fi
pass=0; fail=0
for t in "${files[@]}"; do
  name=$(basename "$t" .ndjson)
  abs=$(readlink -f "$t")
  md="$STATE_ROOT/tv-$name-$$"
  rm -rf "$md"
  ( cd "$SPEC" && JSON="$abs" timeout 900 java -XX:+UseParallelGC -Xmx4G -cp "$CP" \
      tlc2.TLC -config Trace.cfg Trace.tla -lncheck final -metadir "$md" -fpmem 0.9 ) > "$LOGDIR/$name.log" 2>&1
  rc=$?
  rm -rf "$md"
  lines=$(grep -c '"tag": *"trace"' "$t")
  if grep -q "Model checking completed. No error has been found." "$LOGDIR/$name.log"; then
    depth=$(grep -o "depth of the complete state graph search is [0-9]*" "$LOGDIR/$name.log" | grep -o "[0-9]*$")
    echo "PASS $name events=$lines depth=$depth"; pass=$((pass+1))
  else
    lastl=$(grep -o "/\\\\ l = [0-9]*" "$LOGDIR/$name.log" | tail -1)
    echo "FAIL $name events=$lines rc=$rc last:${lastl}"; fail=$((fail+1))
  fi
done
echo "summary: pass=$pass fail=$fail"
