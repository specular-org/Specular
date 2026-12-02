# Resume an unfinished CI run

The previous session on this workspace ended before the CI task below was accepted (reason: REASON). Continue the same task from the current state of `/work/current/.specular-output/`.

- Inspect the workspace first: `.context-control/ci-context.md` if present, the spec changelog, `spec/output/` logs and any partial `spec/final-result.json`.
- Preserve completed work. Do not restart completed analysis, validation or model checking; recheck only evidence that is incomplete or was invalidated.
- Finish every remaining deliverable, run `specular ci-result`, and give the required final JSON response.

The original task follows.

---

