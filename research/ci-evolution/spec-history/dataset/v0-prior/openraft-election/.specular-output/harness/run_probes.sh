#!/usr/bin/env bash
# Reachability / non-vacuity probes: each probe invariant is checked alone against the
# constants of a given MC cfg; a probe is "REACHED" when TLC reports it violated.
# Usage (from .specular-output/): bash harness/run_probes.sh <cfg> <probe> [probe ...]
set -uo pipefail
OUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SPEC="$OUT/spec"; LOGDIR="$SPEC/output/probes"; mkdir -p "$LOGDIR"
STATE_ROOT=/dev/shm/specular-init-case-011
cfg="$1"; shift
base=$(basename "$cfg" .cfg)
for p in "$@"; do
  pc="$SPEC/.probe_${base}_${p}.cfg"
  # keep SPECIFICATION/CONSTANTS/CONSTRAINT, replace invariants/properties by the probe
  awk '/^INVARIANT|^PROPERTY|^PROPERTIES|^\\\* ---/{next} {print}' "$SPEC/$cfg" > "$pc"
  echo "INVARIANT $p" >> "$pc"
  md="$STATE_ROOT/probe-$base-$p-$$"; rm -rf "$md"
  ( cd "$SPEC" && timeout ${PROBE_TIMEOUT:-1800} java -XX:+UseParallelGC -Xmx16g -cp /work/lib/tla2tools.jar:/work/lib/CommunityModules-deps.jar \
      tlc2.TLC -workers 20 -metadir "$md" -config "$(basename "$pc")" MC.tla ) > "$LOGDIR/${base}_${p}.log" 2>&1
  rm -rf "$md" "$pc"
  f="$LOGDIR/${base}_${p}.log"
  if grep -q "Invariant $p is violated" "$f"; then
    n=$(grep -c "^State [0-9]*:" "$f"); echo "REACHED $base $p (counterexample length $n)"
  elif grep -q "No error has been found" "$f"; then
    echo "NOT-REACHED $base $p (exhaustive)"
  else
    echo "INCONCLUSIVE $base $p"
  fi
  rm -f "$SPEC"/MC_TTrace_*.tla
done
