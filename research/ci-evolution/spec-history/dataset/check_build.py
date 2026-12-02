#!/usr/bin/env python3
"""Dataset acceptance: every step builds, and fix steps pass their upstream regression test.

A step that does not build would make the CI agent spend its budget on the
build, so its detection and cost numbers would not be usable.

Writes build-check/<chain>.json next to this script.

    python3 check_build.py --chain openraft-election
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if not os.environ.get("SPEC_HISTORY_WORK"):
    raise SystemExit("set $SPEC_HISTORY_WORK (see the README)")
WORK = Path(os.environ["SPEC_HISTORY_WORK"])

# Upstream regression tests run at the step that fixes the bug (gold/<chain>.json).
OPENRAFT_TESTS = {
    "V3": [("tests", "t14_transfer_leader")],          # B3
    "V5": [("tests", "t13_elect_while_leader")],       # B4
    "V6": [("openraft", "elect_test")],                # B2
}


def run(cmd: list[str], cwd: Path, env: dict, log: Path) -> dict:
    start = time.time()
    with log.open("w") as fh:
        rc = subprocess.run(cmd, cwd=cwd, env=env, stdout=fh, stderr=subprocess.STDOUT).returncode
    return {"cmd": " ".join(cmd), "rc": rc, "seconds": round(time.time() - start, 1),
            "log": str(log.relative_to(WORK))}


def check_openraft(chain: str) -> list[dict]:
    root = WORK / chain
    results = []
    for k in range(9):
        step = f"V{k}"
        # One target dir per step: git-archive mtimes are commit times, so a
        # shared target lets cargo reuse an earlier step's artifacts.
        env = dict(os.environ, CARGO_TARGET_DIR=str(root / f"target-{step}"))
        tree = root / step / "source"
        logs = root / step / "build-logs"
        logs.mkdir(exist_ok=True)
        row = {"step": step, "checks": []}
        row["checks"].append(run(["cargo", "test", "-p", "openraft", "--lib", "--no-run"], tree, env, logs / "lib.log"))
        row["checks"].append(run(["cargo", "test", "-p", "tests", "--no-run"], tree, env, logs / "tests.log"))
        for package, name in OPENRAFT_TESTS.get(step, []):
            cmd = ["cargo", "test", "-p", package]
            cmd += ["--lib", name] if package == "openraft" else ["--test", "elect" if name.startswith("t13") else "client_api", "--", name]
            check = run(cmd, tree, env, logs / f"regression-{name}.log")
            # A filter that matches nothing also exits 0; require tests that ran.
            passed = sum(int(m) for m in re.findall(r"test result: ok\. (\d+) passed", (WORK / check["log"]).read_text()))
            check["passed"] = passed
            if check["rc"] == 0 and passed == 0:
                check["rc"] = -1
            row["checks"].append(check)
        row["ok"] = all(c["rc"] == 0 for c in row["checks"])
        print(step, row["ok"], [c["rc"] for c in row["checks"]], flush=True)
        results.append(row)
    return results


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain", required=True)
    args = ap.parse_args()
    if args.chain != "openraft-election":
        raise SystemExit("only openraft-election is wired up; etcd needs the go.mod overlay first")
    results = check_openraft(args.chain)
    out = HERE / "build-check" / f"{args.chain}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"chain": args.chain, "steps": results}, indent=2) + "\n")


if __name__ == "__main__":
    main()
