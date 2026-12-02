#!/usr/bin/env python3
"""Run one arm over one chain, step by step, as a sequence of CI runs.

    python3 run_chain.py --chain openraft-election --arm h1 --label r1 \\
        --model claude-opus-5-5 --effort xhigh --timeout 14400 --budget 100 [--steps V1-V3] [--plan]

State lives in WORK/runs/<chain>/<arm>/<label>/:

  state.json                    per-step status, last completed step
  history/                      CI history repository, every step with its status (kept for both
                                arms; mounted only for h1)
  steps/<Vk>/attempt-<n>/       attempt.json, ws -> WORK/neutral/<hex>, log/, log-resume/
  steps/<Vk>/output/.specular-output   frozen output of the step (read-only, no artifact/)
  steps/<Vk>/instrumentation.diff      source edits the agent made in artifact/
  steps/<Vk>/step.json                 status, cost, wall time, verdict summary

Small results are copied to research/ci-evolution/spec-history/results/<chain>/<arm>/<label>/<Vk>/.

Step outcomes (decided 2026-11-30):
  COMPLETED       a valid final result: spec/final-result.json and the generated ci-verdict.json
  INCOMPLETE      no valid final result after one resume session; reported as a failure. The
                  next step starts from the last completed output and its source diff is taken
                  from that step's revision.
  BLOCKED_INFRA   the runner or sandbox failed; the run stops until the cause is fixed.
A usage-limit or authentication stop is an infrastructure failure whose fix is to wait: the
interrupted session is kept as void (its cost still counts), and after the wait a new session
continues the same workspace with the resume prompt. If the runner itself was stopped during such
a wait, `--continue` resumes the interrupted attempt the same way instead of preparing a new one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from paths import EXPERIMENT, HERE, MAIN_TOOLS, OUTPUT_DIR, chain, read_json, run_root, write_json

sys.path.insert(0, str(EXPERIMENT))
import history as history_store  # noqa: E402
from prepare_step import AGENT, H, git, prepare_step  # noqa: E402

RO = [".agents", "lib", "tools", "old-source", "new-source", "previous", "model-scope.md", "case.json",
      "input-manifest.json", "task.md", "final-schema.json", "ci-run"]
RW = ["current", ".cache"]
RESULTS = EXPERIMENT / "results"
MAX_VOID = 6
IDLE_AFTER_RESULT = 600  # seconds of silence after a result event before the sandbox is ended


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def step_ids(c: dict, spec: str | None) -> list[str]:
    ids = [s["step"] for s in c["steps"]][1:]
    if not spec:
        return ids
    a, _, b = spec.partition("-")
    return ids[ids.index(a): ids.index(b or a) + 1]


def valid_output(ws: Path) -> tuple[bool, str]:
    out = ws / "current" / OUTPUT_DIR
    if not (out / "spec/final-result.json").is_file():
        return False, "no spec/final-result.json"
    if not (out / "ci-verdict.json").is_file():
        return False, "no ci-verdict.json (specular ci-result did not succeed)"
    try:
        json.loads((out / "ci-verdict.json").read_text())
    except json.JSONDecodeError:
        return False, "ci-verdict.json does not parse"
    return True, "ok"


def resume_prompt(reason: str, task: str) -> str:
    return (HERE / "prompts/resume.md").read_text().replace("REASON", reason) + task


def final_text(log_dir: Path) -> str | None:
    """claude -p gives its final answer as the text of its last result event."""
    text = None
    activity = log_dir / "activity.jsonl"
    if not activity.is_file():
        return None
    for line in activity.read_text(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "result" and isinstance(ev.get("result"), str):
            text = ev["result"]
    return text


def parse_final(text: str | None) -> dict | None:
    if not text:
        return None
    for candidate in (text.strip(), *re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)):
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    return None


def sandbox_pids(ws: Path) -> list[int]:
    """bwrap processes whose command line binds this workspace's current/ directory."""
    pids = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            argv = (d / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if argv and argv[0].endswith(b"bwrap") and str(ws / "current").encode() in argv:
            pids.append(int(d.name))
    return pids


def idle_guard(ws: Path, log_dir: Path, stop: threading.Event, fired: list) -> None:
    """claude -p does not exit while a background shell of the agent is still running (e.g. a wait
    loop that never ends). Once a result event has been written and the log has been silent for
    IDLE_AFTER_RESULT seconds, the agent is done: end the sandbox so the step can be frozen."""
    activity = log_dir / "activity.jsonl"
    while not stop.wait(30):
        try:
            data = activity.read_bytes()
        except OSError:
            continue
        last = data.rstrip().rsplit(b"\n", 1)[-1]
        if b'"type":"result"' not in last:
            continue
        if time.time() - activity.stat().st_mtime < IDLE_AFTER_RESULT:
            continue
        for pid in sandbox_pids(ws):
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        fired.append(time.time())
        print(f"  idle {IDLE_AFTER_RESULT}s after the result event; sandbox ended", flush=True)
        return


def session(args, ws: Path, log_dir: Path, prompt: str, meta: dict, task: str) -> dict:
    """One agent session. A usage-limit or auth stop is waited out; the void session is kept and
    the next session continues the same workspace with the resume prompt."""
    void_cost = 0.0
    for n in range(1, MAX_VOID + 1):
        if args.backend == "claude":
            AGENT.wait_for_credentials(args.timeout / 3600 + 0.5)
        target = log_dir if n == 1 else log_dir.with_name(f"{log_dir.name}-retry{n}")
        stop, fired = threading.Event(), []
        guard = threading.Thread(target=idle_guard, args=(ws, target, stop, fired), daemon=True)
        guard.start()
        try:
            manifest = AGENT.run_agent(
            backend=args.backend, workspace=ws, ro=RO + (["history"] if meta["arm"] == "h1" else []), rw=RW,
            prompt=prompt, log_dir=target, timeout_s=args.timeout, model=args.model, effort=args.effort,
            budget_usd=args.budget, schema="/work/final-schema.json",
            final_path="/work/current/final-response.json",
            extra_binds=[(str(ws / ".agents/skills"), "/work/.claude/skills")],
            meta=meta, main_tools=args.main_tools, specular_env=True)
        finally:
            stop.set()
        if fired:
            manifest["ended_idle_after_result"] = True
            if manifest["status"] == "FAILED":
                manifest["status"] = "EXITED_IDLE_AFTER_RESULT"
        text = final_text(target)
        if text is not None:
            (ws / "current" / "final-response.json").write_text(text)
        if manifest["status"] not in ("USAGE_LIMIT", "AUTH_ERROR"):
            manifest["void_sessions"] = n - 1
            manifest["void_cost_usd"] = round(void_cost, 4)
            return manifest
        void_cost += cost(manifest)
        prompt = resume_prompt(f"the session was interrupted by {manifest['status']}", task)
        wait = 60 if manifest["status"] == "AUTH_ERROR" else (
            AGENT.limit_wait_seconds(manifest["behavior"], target / "stderr.log") or 1800)
        print(f"  {manifest['status']}: void session kept in {target.name}; waiting {wait}s", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"{MAX_VOID} void sessions in a row")


def cost(manifest: dict) -> float:
    return float((manifest.get("behavior") or {}).get("cost_usd") or 0.0)


def total_cost(manifest: dict) -> float:
    return cost(manifest) + float(manifest.get("void_cost_usd") or 0.0)


def freeze(ws: Path, dest: Path) -> None:
    out = dest / "output" / OUTPUT_DIR
    if out.exists():
        raise RuntimeError(f"refusing to overwrite {out}")
    shutil.copytree(ws / "current" / OUTPUT_DIR, out, symlinks=True,
                    ignore=lambda d, names: ["artifact"] if Path(d) == ws / "current" / OUTPUT_DIR else [])
    artifact = ws / "current" / OUTPUT_DIR / "artifact"
    diff = git(artifact, "diff", "HEAD")
    untracked = git(artifact, "ls-files", "--others", "--exclude-standard")
    (dest / "instrumentation.diff").write_text(diff + ("\n# untracked\n" + untracked if untracked else ""))
    H.make_tree_read_only(dest / "output")


def export_results(state_dir: Path, c: dict, arm: str, label: str, step: str, ws: Path) -> None:
    dest = RESULTS / c["chain_id"] / arm / label / step
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(state_dir / "steps" / step / "step.json", dest / "step.json")
    out = ws / "current" / OUTPUT_DIR
    for rel, name in (("../final-response.json", "final-response.json"), ("spec/step-record.md", "step-record.md"),
                      ("ci-verdict.json", "ci-verdict.json"), ("spec/final-result.json", "final-result.json")):
        src = (out / rel).resolve()
        if src.is_file():
            shutil.copy2(src, dest / name)


def run_step(args, state: dict, root: Path, c: dict, step: str) -> str:
    arm = args.arm
    previous = state["last_completed"]
    prior = Path(state["v0_prior"]) if previous == "V0" else root / "steps" / previous / "output" / OUTPUT_DIR
    steps_dir = root / "steps" / step
    n = sum(1 for p in steps_dir.glob("attempt-*")) if steps_dir.exists() else 0
    resumed = args.continue_attempt and n > 0 and not (steps_dir / "step.json").exists()
    history_repo = root / "history" if arm == "h1" else None
    if resumed:
        logical = steps_dir / f"attempt-{n}"
        k = 1 + sum(1 for p in logical.glob("log-continue*"))
        log_name = f"log-continue{k}"
        print(f"{c['chain_id']} {arm} {args.label} {step}: continue {logical.name} in {log_name}", flush=True)
    else:
        logical = steps_dir / f"attempt-{n + 1}"
        log_name = "log"
        print(f"{c['chain_id']} {arm} {args.label} {step}: prepare (previous CI revision {previous})", flush=True)
        prepare_step(chain_id=c["chain_id"], arm=arm, step=step, previous_step=previous, prior=prior,
                     history_repo=history_repo, main_tools=args.main_tools, logical=logical)
    attempt = read_json(logical / "attempt.json")
    ws = Path(attempt["physical"])
    attempt["agent_started"] = True
    write_json(logical / "attempt.json", attempt)
    meta = {"arm": arm, "chain": c["chain_id"], "step": step, "label": args.label,
            "skills_tree_sha256": attempt["skills_tree_sha256"], "prior_tree_sha256": attempt["prior_tree_sha256"]}
    task = (ws / "task.md").read_text()

    sessions = []
    if resumed:
        # Earlier sessions of this attempt that the stopped runner never recorded (void ones).
        for log in sorted(logical.glob("log*")):
            m = log / "run-manifest.json"
            if m.is_file() and log.name != log_name:
                old = read_json(m)
                old["void_sessions"] = 1 if old["status"] in ("USAGE_LIMIT", "AUTH_ERROR") else 0
                sessions.append(old)
        prompt = resume_prompt("the session was interrupted by a usage limit", task)
    else:
        prompt = task
    sessions.append(session(args, ws, logical / log_name, prompt, meta, task))
    ok, why = valid_output(ws)
    if not ok:
        reason = f"{sessions[-1]['status']}; {why}"
        print(f"  first session ended without a valid result ({reason}); resuming once", flush=True)
        sessions.append(session(args, ws, logical / "log-resume", resume_prompt(reason, task),
                                {**meta, "resume": True}, task))
        ok, why = valid_output(ws)
    status = "COMPLETED" if ok else "INCOMPLETE"

    freeze(ws, steps_dir)
    verdict = None
    if ok:
        verdict = read_json(ws / "current" / OUTPUT_DIR / "ci-verdict.json")
    final = ws / "current" / "final-response.json"
    record = {
        "chain": c["chain_id"], "arm": arm, "label": args.label, "step": step,
        "previous_ci_step": previous, "status": status, "reason": why,
        "attempt": logical.name, "finished_at_utc": now(),
        "sessions": [{"status": m["status"], "wall_seconds": m.get("wall_seconds"), "cost_usd": cost(m),
                      "void_sessions": m.get("void_sessions", 0), "void_cost_usd": m.get("void_cost_usd", 0.0),
                      "resume": i > 0} for i, m in enumerate(sessions)],
        "cost_usd": round(sum(total_cost(m) for m in sessions), 4),
        "wall_seconds": round(sum(m.get("wall_seconds") or 0 for m in sessions), 1),
        "final_response": parse_final(final.read_text()) if final.is_file() else None,
        "findings": [{"id": f.get("id"), "status": f.get("status"), "source": f.get("source")}
                     for f in (verdict or {}).get("findings", [])],
        "changed_files": attempt["changed_files"],
        "history_head": attempt["history_head"],
    }
    write_json(steps_dir / "step.json", record)
    # Every step enters the history with its status; only a completed step becomes the next prior.
    changes = read_json(ws / "case.json")["changed_files"]
    decision = (record["final_response"] or {}).get("decision")
    history_store.append(root / "history", step, steps_dir / "output" / OUTPUT_DIR, changes, status, decision)
    if ok:
        state["last_completed"] = step
    state["steps"][step] = {"status": status, "attempt": logical.name, "cost_usd": record["cost_usd"]}
    write_json(root / "state.json", state)
    export_results(root, c, arm, args.label, step, ws)
    print(f"  {step}: {status} ({why}); cost ${record['cost_usd']}, findings "
          f"{[f['id'] + ':' + str(f['status']) for f in record['findings']]}", flush=True)
    return status


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chain", required=True)
    ap.add_argument("--arm", required=True, choices=["h0", "h1"])
    ap.add_argument("--label", required=True, help="run label, e.g. r1")
    ap.add_argument("--steps", help="Vi or Vi-Vj (default: every step not yet run)")
    ap.add_argument("--backend", default="claude", choices=["claude", "codex"])
    ap.add_argument("--model", required=True)
    ap.add_argument("--effort", required=True)
    ap.add_argument("--timeout", type=int, required=True, help="seconds per session")
    ap.add_argument("--budget", type=float, required=True, help="USD per session (claude --max-budget-usd)")
    ap.add_argument("--main-tools", type=Path, default=MAIN_TOOLS,
                    help="main-tools build (default $SPEC_HISTORY_MAIN_TOOLS)")
    ap.add_argument("--continue", dest="continue_attempt", action="store_true",
                    help="continue the last unfinished attempt of a step instead of preparing a new one")
    ap.add_argument("--plan", action="store_true")
    args = ap.parse_args()

    if args.main_tools is None:
        raise SystemExit("set $SPEC_HISTORY_MAIN_TOOLS or pass --main-tools")
    c = chain(args.chain)
    root = run_root(args.chain, args.arm, args.label)
    v0 = c["v0_prior"].get("path")
    if v0:
        v0 = str(EXPERIMENT / v0)  # relative to this directory
    if not v0 or not Path(v0, "spec").is_dir():
        raise SystemExit(f"{args.chain}: no V0 prior ({v0})")
    state_path = root / "state.json"
    if state_path.exists():
        state = read_json(state_path)
        if state.get("blocked"):
            raise SystemExit(f"run is blocked: {state['blocked']}; fix the cause, then clear 'blocked' in {state_path}")
    else:
        state = {"chain": args.chain, "arm": args.arm, "label": args.label, "v0_prior": v0,
                 "last_completed": "V0", "steps": {}, "created_at_utc": now()}
    todo = [s for s in step_ids(c, args.steps) if s not in state["steps"]]
    print(f"{args.chain} {args.arm} {args.label}: steps {todo}; last completed {state['last_completed']}")
    if args.plan:
        return 0
    root.mkdir(parents=True, exist_ok=True)
    if not (root / "history").exists():
        history_store.init(root / "history", "V0", Path(v0))
    write_json(state_path, state)
    for step in todo:
        try:
            run_step(args, state, root, c, step)
        except BaseException as exc:
            state["blocked"] = {"step": step, "at_utc": now(), "error": repr(exc)}
            write_json(state_path, state)
            traceback.print_exc()
            print(f"BLOCKED_INFRA at {step}: {exc!r}", flush=True)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
