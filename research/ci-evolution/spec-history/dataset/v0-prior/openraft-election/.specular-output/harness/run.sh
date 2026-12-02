#!/usr/bin/env bash
# Specular harness for openraft (exact-old): apply instrumentation, build, run the scope's
# baseline tests one at a time, each writing its own NDJSON trace.
# Usage (from .specular-output/):  bash harness/run.sh [test-key ...]
set -euo pipefail
OUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${WORK_SOURCE:-/work/work-source}"
TRACES="$OUT/traces"
LOGS="$OUT/harness/logs"
mkdir -p "$TRACES" "$LOGS"

bash "$OUT/harness/apply.sh"

# key | cargo test target | exact test path
TESTS=(
  "elect_compare_last_log|elect|t10_elect_compare_last_log::elect_compare_last_log"
  "elect_seize_leadership|elect|t11_elect_seize_leadership::elect_seize_leadership"
  "change_membership_update_state|membership|t20_change_membership::update_membership_state"
  "change_membership_retain_learner|membership|t20_change_membership::change_with_turn_removed_voter_to_learner"
  "elect_with_new_config|membership|t30_elect_with_new_config::leader_election_after_changing_0_to_01234"
  "follower_restart_does_not_interrupt|life_cycle|t50_follower_restart_does_not_interrupt::follower_restart_does_not_interrupt"
  "single_follower_restart|life_cycle|t50_single_follower_restart::single_follower_restart"
  "remove_leader_manual_step_down|membership|t31_remove_leader::remove_leader_manual_step_down"
  # Not used: t30_commit_joint_config::commit_joint_config_during_012_to_234 starts two
  # concurrent Raft instances with node id 0 (new_raft_node(0) then new_cluster), which the
  # one-instance-per-id model does not represent.
)
# REPEAT=k runs every selected test k times (natural timing variation); runs after the first
# are stored as <key>__r<i>.ndjson.
REPEAT="${REPEAT:-1}"

echo "--- build test binaries"
( cd "$SRC" && timeout 3600 cargo test -p tests --test elect --test membership --test life_cycle --no-run ) \
    > "$LOGS/build.log" 2>&1

SEL=("$@")
for spec in "${TESTS[@]}"; do
  IFS='|' read -r key target path <<<"$spec"
  if [ ${#SEL[@]} -gt 0 ] && [[ ! " ${SEL[*]} " =~ " ${key} " ]]; then continue; fi
  for i in $(seq 1 "$REPEAT"); do
    name="$key"; [ "$i" -gt 1 ] && name="${key}__r${i}"
    trace="$TRACES/$name.ndjson"
    rm -f "$trace"
    echo "--- run $name"
    set +e
    ( cd "$SRC" && OPENRAFT_TLA_TRACE="$trace" timeout 600 \
        cargo test -p tests --test "$target" -- "$path" --exact --test-threads=1 ) \
        > "$LOGS/$name.log" 2>&1
    rc=$?
    set -e
    lines=$(wc -l < "$trace" 2>/dev/null || echo 0)
    echo "$(date -u +%FT%TZ) $name: exit=$rc lines=$lines" | tee -a "$LOGS/summary.txt"
  done
done
