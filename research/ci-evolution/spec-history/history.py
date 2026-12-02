#!/usr/bin/env python3
"""Maintain the CI spec-history repository of one chain run (arm H1).

One git commit per completed CI step, oldest first, tagged `step/<Vk>`:

  output/                  that step's complete output directory
  records/<Vk>.md          step records of all steps so far
  status.json              COMPLETED or INCOMPLETE per step
  source-changes/<Vk>.json files changed by that step's source update
  README.md                layout (see skill overlay consult-history.md)

The repository holds only what earlier CI steps produced: no upstream source
history, commit messages or later revisions. Commit identities are neutral
(fixed author/date) so they leak nothing about upstream timing.

    python3 history.py init   --repo DIR --step V0 --output PRIOR_DIR [--record FILE]
    python3 history.py append --repo DIR --step Vk --output OUT_DIR --changes CHANGES_JSON
    python3 history.py export --repo DIR --dest DIR       # read-only copy for a sandbox
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from pathlib import Path

NEUTRAL = {
    "GIT_AUTHOR_NAME": "ci", "GIT_AUTHOR_EMAIL": "ci@localhost",
    "GIT_COMMITTER_NAME": "ci", "GIT_COMMITTER_EMAIL": "ci@localhost",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}
# Build products and scratch state that are not CI results.
SKIP = {"artifact", "target", "states", ".context-control", "__pycache__", "node_modules"}
README = """# CI history

One commit per completed CI step, oldest first; tags `step/<step>`.

- `output/`: that step's complete output directory.
- `records/<step>.md`: step records of all steps so far.
- `source-changes/<step>.json`: source files changed by that step's update.
- `status.json`: whether each step completed. An incomplete step is kept for
  reference; the next step starts from the last completed output.
"""


def git(repo: Path, *args: str) -> str:
    import os
    env = dict(os.environ, **NEUTRAL)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


def copy_output(src: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, symlinks=False, ignore=lambda d, names: [n for n in names if n in SKIP])
    # Inputs are often read-only; the next step must be able to replace them.
    for path in [dest, *dest.rglob("*")]:
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | 0o200)


def summary(output: Path) -> str:
    result = output / "spec" / "final-result.json"
    if not result.exists():
        return "no final result"
    findings = json.loads(result.read_text()).get("findings", [])
    parts = [f"{f.get('id')}:{f.get('status', 'reuse')}" for f in findings]
    return f"{len(findings)} findings" + (f" ({', '.join(parts)})" if parts else "")


def commit_step(repo: Path, step: str, output: Path, record: Path | None, changes: list | None, message: str,
                status: str = "COMPLETED") -> None:
    copy_output(output, repo / "output")
    (repo / "records").mkdir(exist_ok=True)
    record = record or output / "spec" / "step-record.md"
    if record.exists():
        shutil.copy2(record, repo / "records" / f"{step}.md")
    else:
        (repo / "records" / f"{step}.md").write_text(f"# Step record: {step}\n\nNo step record was written for this step.\n")
    if changes is not None:
        (repo / "source-changes").mkdir(exist_ok=True)
        (repo / "source-changes" / f"{step}.json").write_text(json.dumps(changes, indent=2) + "\n")
    status_file = repo / "status.json"
    statuses = json.loads(status_file.read_text()) if status_file.exists() else {}
    statuses[step] = status
    status_file.write_text(json.dumps(statuses, indent=2) + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    git(repo, "tag", f"step/{step}")


def init(repo: Path, step: str, output: Path, record: Path | None = None) -> None:
    if repo.exists():
        raise SystemExit(f"{repo} exists")
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text(README)
    # The baseline has no source update; an empty list keeps the layout uniform.
    commit_step(repo, step, output, record, [], f"{step}: COMPLETED; initial baseline; {summary(output)}")


def append(repo: Path, step: str, output: Path, changes: list | None, status: str = "COMPLETED",
           decision: str | None = None, record: Path | None = None) -> None:
    if git(repo, "tag", "-l", f"step/{step}").strip():
        raise SystemExit(f"step {step} already recorded")
    message = f"{step}: {status}; {decision or 'no decision reported'}; {summary(output)}"
    commit_step(repo, step, output, record, changes, message, status)


def export(repo: Path, dest: Path) -> None:
    """A standalone copy with no remote (the caller removes reflogs if it must hide paths)."""
    if dest.exists():
        raise SystemExit(f"{dest} exists")
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(repo), str(dest)], check=True)
    subprocess.run(["git", "-C", str(dest), "remote", "remove", "origin"], check=True)
    for tag in git(repo, "tag", "-l").split():  # clone copies tags; keep them explicit
        git(dest, "tag", "-f", tag, git(repo, "rev-parse", tag).strip())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["init", "append", "export"])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--step")
    ap.add_argument("--output", type=Path)
    ap.add_argument("--record", type=Path)
    ap.add_argument("--changes", type=Path, help="JSON file: a list of {status, path}, or {files: [...]}")
    ap.add_argument("--dest", type=Path)
    ap.add_argument("--status", default="COMPLETED", choices=["COMPLETED", "INCOMPLETE"])
    ap.add_argument("--decision")
    args = ap.parse_args()
    if args.action == "init":
        init(args.repo, args.step, args.output, args.record)
    elif args.action == "append":
        changes = json.loads(args.changes.read_text()) if args.changes else None
        if isinstance(changes, dict):
            changes = changes["files"]
        append(args.repo, args.step, args.output, changes, args.status, args.decision, args.record)
    else:
        export(args.repo, args.dest)
    print(git(args.repo, "log", "--oneline", "-3").strip())


if __name__ == "__main__":
    main()
