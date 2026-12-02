# Incremental Specular CI task

A new revision of the repository has arrived. Use the installed `incremental-modeling` skill and execute every currently implemented part in order: Generation, Validation, Model Checking and Reproduction. If model checking or code review produces a candidate defect, follow the skill's confirmation route and preserve the standard findings and counterexample artifacts. A separate grader evaluates your frozen output later.

Inputs:

- `/work/old-source/`: immutable snapshot of the changed files at the previous CI revision;
- `/work/new-source/`: immutable snapshot of the changed files at the current revision;
- `/work/previous/.specular-output/`: immutable output of the previous completed CI run on this repository;
- `/work/current/.specular-output/`: writable current run, seeded from the previous output;
- `/work/current/.specular-output/artifact/`: complete writable source tree at the current revision. It is a git repository with the upstream history up to the current revision; the tag `ci-previous` marks the revision of the previous CI run, so `git log ci-previous..HEAD` lists the commits of this update;
HISTORY_INPUT
- `/work/model-scope.md` and `/work/case.json`: modeling scope and update metadata;
- `/work/input-manifest.json`: input map and isolation contract;
- `/work/lib/`: TLA+ jars;
- `/work/tools/`: blocking process helpers and trace-debugger source.

Read the incremental skill and all underlying skills and references it selects. Keep all edits and outputs under `/work/current/.specular-output/`.

Isolation rules:

- Analyze the supplied sources, the local git history and the CI outputs yourself.
- Do not search the internet, issue trackers, pull requests, advisories, release pages, papers or paths outside `/work`. Network is reserved for ordinary build dependencies. No revision after the current one is available, and none may be fetched.
- Do not assume the update is buggy or correct. Report `NO_MODEL_CHANGE`, a sound update, a limited result or findings strictly from your own evidence.

Validation requirements:

- Rebase and reuse the previous harness where compatible; record incompatibility honestly rather than silently substituting weaker evidence.
- Run previous scenarios on the updated implementation and collect fresh, nonempty traces. Add update-focused scenarios derived from the update.
- Show that trace fields are actually consumed by `Trace.tla` and run real TLC trace validation before ordinary model checking. Parse-only checks do not count.
- Preserve exact commands, logs, trace inventories and coverage evidence.

Model-checking requirements:

- Execute standard convergence and every applicable update-focused, open, full and discharge campaign specified by the incremental and validation/checking skills.
- Keep TLC states below `/dev/shm/specular-chain-RUN_TOKEN/` and logs in `spec/output/`; remove state directories after every run.
- Use a bounded outer `timeout` for builds, tests and TLC. Do not leave background processes running.
- Record resource bounds as `LIMITED_COVERAGE`, never as proof or pass. Require reachability and non-vacuity evidence before crediting properties.
- Do not weaken a faithful model or property merely to obtain green output.

## Specular final result

This run uses Specular's incremental output contract. Write `/work/current/.specular-output/spec/final-result.json` using the final-result reference in the skill. Use run ID `RUN_ID`. Run `specular ci-result --work=/work/current/.specular-output` before finishing and fix reported errors in that file. This generates the reports, verdict and persistent records; do not maintain those generated outputs separately. Missing reuse metadata only disables automatic reuse; missing core confirmation evidence prevents completion. Persistent findings from earlier runs can be inspected with `specular findings --work=/work/current/.specular-output lookup` (other subcommands: `specular findings --help`).

Your final response must be only the JSON object required by `/work/final-schema.json`. Map `MODEL_CHANGE_REQUIRED` to `MODEL_UPDATED`.
