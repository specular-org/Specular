#!/usr/bin/env python3
"""Materialize the source of every chain step.

For each chain in chains.json and each step Vk it writes

  WORK/<chain>/Vk/source/        git repository checked out at the step commit,
                                 with the full upstream history up to it and no
                                 later commit; branch main, tag ci-previous at
                                 V(k-1), no remote
  WORK/<chain>/Vk/changes.json   name-status and diff size against V(k-1)
  WORK/<chain>/Vk/step.patch     full diff V(k-1)..Vk
  WORK/<chain>/manifest.json     step ids, commits, tree hashes
  WORK/repos/<chain>.git         bare mirror of the upstream repository (cloned once)

Upstream commit messages up to Vk are visible, as in a real CI run (decision
2026-11-30); later revisions are not. The manifest stays outside any sandbox.

WORK is $SPEC_HISTORY_WORK.

    python3 materialize.py [--chain openraft-election] [--force]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
if not os.environ.get("SPEC_HISTORY_WORK"):
    raise SystemExit("set $SPEC_HISTORY_WORK (see the README)")
WORK = Path(os.environ["SPEC_HISTORY_WORK"])


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def source_repo(repo: str, commit: str, previous: str | None, dest: Path) -> None:
    """Clone only `commit` and its ancestors; leave no trace of the origin."""
    dest.mkdir(parents=True)
    git(str(dest), "init", "-q", "-b", "main")
    git(str(dest), "fetch", "-q", "--no-tags", str(Path(repo).resolve()), commit)
    git(str(dest), "update-ref", "refs/heads/main", commit)
    git(str(dest), "checkout", "-q", "main")
    if previous:
        git(str(dest), "tag", "ci-previous", previous)
    (dest / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
    if git(str(dest), "rev-list", "--all", "--count") != git(str(dest), "rev-list", "--count", commit):
        raise RuntimeError(f"{dest}: objects beyond {commit}")


def changes(repo: str, old: str, new: str) -> dict:
    rows = []
    for line in git(repo, "diff", "--no-renames", "--name-status", old, new).splitlines():
        status, path = line.split("\t", 1)
        rows.append({"status": status, "path": path})
    stat = git(repo, "diff", "--shortstat", old, new).strip()
    return {"files": rows, "shortstat": stat}


def mirror(chain: dict) -> str:
    """Bare clone of the upstream repository, made once and reused."""
    repo = WORK / "repos" / f"{chain['chain_id']}.git"
    if not repo.exists():
        repo.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", chain["repository"], str(repo)], check=True)
    return str(repo)


def materialize(chain: dict, force: bool) -> None:
    repo = mirror(chain)
    root = WORK / chain["chain_id"]
    manifest = {"chain_id": chain["chain_id"], "steps": []}
    prev = None
    for step in chain["steps"]:
        commit = step["commit"]
        git(repo, "cat-file", "-e", f"{commit}^{{commit}}")
        if prev:
            subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", prev, commit], check=True)
        out = root / step["step"]
        if out.exists() and force:
            shutil.rmtree(out)
        if not (out / "source").exists():
            source_repo(repo, commit, prev, out / "source")
        if prev:
            (out / "changes.json").write_text(json.dumps(changes(repo, prev, commit), indent=2) + "\n")
            (out / "step.patch").write_text(git(repo, "diff", prev, commit))
        manifest["steps"].append({
            "step": step["step"],
            "commit": commit,
            "tree": git(repo, "rev-parse", f"{commit}^{{tree}}").strip(),
            "parent_step_commit": prev,
        })
        print(f"{chain['chain_id']} {step['step']} {commit[:10]} ok", flush=True)
        prev = commit
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain", action="append")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    chains = json.loads((HERE / "chains.json").read_text())["chains"]
    for chain in chains:
        if args.chain and chain["chain_id"] not in args.chain:
            continue
        materialize(chain, args.force)


if __name__ == "__main__":
    main()
