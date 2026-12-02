# Specular V0 prior — openraft exact-old (case-011)

Neutral, code-derived prior for the election / vote / membership / restart subsystem of the
exact-old openraft tree (`/work/source`, baseline commit `b41ce98`). Scope: `/work/scope.md`.
No history, issues, network material or other revisions were consulted.

## Artifacts

| Artifact | Path |
|---|---|
| Modeling brief (+ empty defect ledger) | `modeling-brief.md`, `defect-ledger.json` |
| Analysis report (code-only) | `analysis-report.md` |
| Base spec / smoke cfg | `spec/base.tla`, `spec/base.cfg` |
| Model-checking wrapper and configs | `spec/MC.tla`, `spec/MC.cfg` (terminating reference), `spec/MC_crash.cfg`, `spec/MC_crash2.cfg`, `spec/MC_membership.cfg`, `spec/MC_rich.cfg` (release semantics), `spec/MC_rich_dbg.cfg`, `spec/MC_std.cfg`, `spec/MC_norestore.cfg` |
| Trace spec | `spec/Trace.tla`, `spec/Trace.cfg` |
| Instrumentation mapping | `spec/instrumentation-spec.md` |
| Brief coverage audit | `spec/brief-coverage.md` |
| Changelog (all fixes, in order) | `spec/changelog.md` |
| Model-checking report (run outcomes, probes) | `spec/model-checking-report.md` |
| Harness | `harness/run.sh` (apply patch, build, run tests, collect traces), `harness/apply.sh`, `harness/clean.sh`, `harness/validate_traces.sh`, `harness/run_mc.sh`, `harness/run_probes.sh`, `harness/INSTRUMENTATION.md`, `harness/src/tla_trace.rs`, `harness/patches/instrumentation.patch` (vs. baseline commit) |
| Fresh traces (24, NDJSON) | `traces/*.ndjson` |
| Logs | `harness/logs/` (build + test runs), `spec/output/trace_validation/` (24 validation logs + SUMMARY), `spec/output/mutation/` (non-vacuity), `spec/output/*_bfs.log`, `*_sim.log` (TLC), `spec/output/probes/`, `spec/output/round1_prefix/`, `spec/output/superseded_round2/` (runs on superseded spec versions), `spec/output/sizing_*.log` |

## Reproduce

```bash
cd /work/prior/.specular-output
bash harness/run.sh                      # REPEAT=3 bash harness/run.sh for the 3-run set
bash harness/validate_traces.sh          # trace validation (TLC state in /dev/shm/specular-init-case-011)
bash harness/run_mc.sh MC bfs            # terminating reference model check
```

## V0 notes

- Per the scope's V0 completion rule the suite contains no defect claims, reproductions or
  targeted campaigns; `bug-report.md` / `findings.json` of the validation workflow are therefore
  not part of the frozen prior. Model-checking run outcomes (including one release-semantics
  counterexample) are recorded factually in `spec/model-checking-report.md` with their logs.
- Coverage limits are listed in `spec/brief-coverage.md` and `spec/model-checking-report.md`.
