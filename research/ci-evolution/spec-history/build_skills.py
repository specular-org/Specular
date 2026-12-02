#!/usr/bin/env python3
"""Assemble the skill tree of each arm (H0, H1) from one base commit.

    python3 build_skills.py [--base-ref REF] [--arm h0 --arm h1] [--force] [--show-diff]

Base: Specula's skills at --base-ref (default 7590b155, the upstream main commit that produced the OpenRaft V0 prior), exported with
`git archive`, so uncommitted edits never leak into an arm. h0 is the base
unchanged; h1 adds the h1 layer of skill-overlays/hooks.json (the CI history and
the step record). Every hook anchor must match exactly one whole line, or the
build fails.

Output: WORK/skills/<arm>/<skill>/... and WORK/skills/<arm>/manifest.json.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
OVERLAYS = HERE / "skill-overlays"
if not os.environ.get("SPEC_HISTORY_WORK"):
    raise SystemExit("set $SPEC_HISTORY_WORK (see the README)")
WORK = Path(os.environ["SPEC_HISTORY_WORK"])
ARM_LAYERS = {"h0": [], "h1": ["h1"]}
SKILL_SOURCES = {
    "code-analysis": "code_analysis",
    "spec-generation": "spec_generation",
    "harness-generation": "harness-generation",
    "tla-trace-workflow": "tla-trace-workflow",
    "validation-workflow": "validation-workflow",
    "tla-checking-workflow": "tla-checking-workflow",
    "incremental-modeling": "incremental-modeling",
    "bug-confirmation": "bug-confirmation",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True).stdout


def export_base(ref: str, dest: Path) -> str:
    commit = git("rev-parse", f"{ref}^{{commit}}").strip()
    with tempfile.TemporaryDirectory() as tmp:
        tar_path = Path(tmp) / "skills.tar"
        git("archive", "--format=tar", "-o", tar_path.as_posix(), commit,
            *[f"skills/{src}" for src in SKILL_SOURCES.values()])
        with tarfile.open(tar_path) as tar:
            tar.extractall(tmp, filter="tar")
        for public, src in SKILL_SOURCES.items():
            source = Path(tmp) / "skills" / src
            if not (source / "SKILL.md").is_file():
                raise RuntimeError(f"skills/{src}/SKILL.md missing at {commit}")
            shutil.copytree(source, dest / public)
    return commit


def apply_layer(layer: str, root: Path, spec: dict) -> list[dict]:
    target = root / "incremental-modeling"
    applied = []
    for rel in spec["files"]:
        source = OVERLAYS / rel
        dest = target / Path(rel).relative_to(layer)
        if dest.exists():
            raise RuntimeError(f"overlay {rel} would overwrite an existing base file")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        applied.append({"file": rel, "sha256": sha256(source)})
    for hook in spec["hooks"]:
        path = target / hook["file"]
        lines = path.read_text().split("\n")
        hits = [i for i, line in enumerate(lines) if line.startswith(hook["after_prefix"])]
        if len(hits) != 1:
            raise RuntimeError(f"hook anchor in {hook['file']} matched {len(hits)} lines: {hook['after_prefix']!r}")
        lines[hits[0] + 1:hits[0] + 1] = hook["insert"].split("\n")
        path.write_text("\n".join(lines))
        applied.append({"hook": hook["file"], "after_prefix": hook["after_prefix"]})
    return applied


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and p.name != "manifest.json"):
        h.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes())
    return h.hexdigest()


def build(arm: str, ref: str, force: bool) -> Path:
    out = WORK / "skills" / arm
    if out.exists():
        if not force:
            print(f"{arm}: exists, keep (use --force to rebuild)")
            return out
        shutil.rmtree(out)
    out.mkdir(parents=True)
    commit = export_base(ref, out)
    spec = json.loads((OVERLAYS / "hooks.json").read_text())["layers"]
    applied = []
    for layer in ARM_LAYERS[arm]:
        applied += apply_layer(layer, out, spec[layer])
    manifest = {"arm": arm, "base_commit": commit, "layers": ARM_LAYERS[arm], "applied": applied, "tree_sha256": tree_hash(out)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"{arm}: built from {commit[:10]} tree {manifest['tree_sha256'][:12]}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-ref", default="7590b155d7b5414ec2760c962a1a463e889df674")
    ap.add_argument("--arm", action="append", choices=sorted(ARM_LAYERS))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--show-diff", action="store_true")
    args = ap.parse_args()
    arms = args.arm or sorted(ARM_LAYERS)
    for arm in arms:
        build(arm, args.base_ref, args.force)
    if args.show_diff and set(arms) >= {"h0", "h1"}:
        a, b = WORK / "skills/h0/incremental-modeling", WORK / "skills/h1/incremental-modeling"
        for path in sorted(p.relative_to(b) for p in b.rglob("*.md")):
            old = (a / path).read_text().splitlines() if (a / path).exists() else []
            new = (b / path).read_text().splitlines()
            print("\n".join(difflib.unified_diff(old, new, f"h0/{path}", f"h1/{path}", lineterm="", n=1)))


if __name__ == "__main__":
    main()
