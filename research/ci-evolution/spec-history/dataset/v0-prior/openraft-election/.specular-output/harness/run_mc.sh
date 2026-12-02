#!/usr/bin/env bash
# Model-checking runs used for the V0 prior (each capped at 30 minutes inside TLC plus an
# outer wait timeout; TLC state under /dev/shm/specular-init-case-011, removed by the wrapper).
# Usage (from .specular-output/): bash harness/run_mc.sh <cfg-basename> bfs|sim [workers]
set -euo pipefail
OUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cfg="$1"; mode="$2"; w="${3:-20}"
export TLC_STATE_DIR=/dev/shm/specular-init-case-011
mkdir -p "$TLC_STATE_DIR"
cd "$OUT/spec"
log="output/${cfg}_${mode}.log"
extra=()
[ "$mode" = "sim" ] && extra=(-S -n 999999999 -p 120)
/work/tools/start_background.sh -s MC.tla -c "$cfg.cfg" -w "$w" -m 24G -M 24G -t 30 "${extra[@]}" -o "$log" -d "$PWD"
/work/tools/wait_for_pid.sh --pid-file "$log.pid" --timeout 40m --log "$log"
rm -f MC_TTrace_*.tla
