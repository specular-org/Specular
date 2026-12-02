# CI History

`/work/history` is a read-only git repository of the earlier CI runs on this repository, one commit per run, oldest first, tagged `step/<step>`:

- `output/`: that run's complete output directory;
- `records/<step>.md`: the step records of the runs so far;
- `source-changes/<step>.json`: the source files that run's update changed;
- `status.json`: whether each run completed. An incomplete run is kept for reference; the previous output directory is the last completed run.

Commit messages give each run's status, disposition and findings.

## Step Record

Before final reporting, write `spec/step-record.md`: a short note for later runs with this run's key decisions and their reasons (model, properties, abstractions that differ from the code), findings, coverage limits and open risks, and any history lookup that changed a decision. Point to the files that hold the evidence.
