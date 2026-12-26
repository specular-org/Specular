"""Check one CI update with the update workflow in research/ci-evolution/workflow."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from specular import jars, layout
from specular.adapters.utils.run_lock import inherited_run_lock_fds
from specular.ci_store import CIError, git, read_json

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "research/ci-evolution/workflow"
# Tests point this at a fixture workflow.
RUN_ENV = "SPECULAR_WORKFLOW_RUN"


def script() -> Path:
    return Path(os.environ.get(RUN_ENV) or WORKFLOW / "run.py")


def digest() -> str:
    """Hash the workflow files and the skills of its default configuration, for result reuse."""
    # Every file can change a result (the TLC watch is a script and Java
    # sources); the workflow's own tests cannot.
    paths = [path for path in WORKFLOW.rglob("*") if path.is_file() and not path.name.startswith("test_")]
    config = WORKFLOW / "default.json"
    if config.is_file():
        for skills in json.loads(config.read_text()).values():
            if isinstance(skills, list):
                paths.extend(WORKFLOW / skill for skill in skills)
    if os.environ.get(RUN_ENV):
        paths.append(script())
    result = hashlib.sha256()
    for path in sorted({path.resolve() for path in paths if "__pycache__" not in path.parts}):
        # A relative name, so moving the checkout keeps the reuse key.
        name = os.path.relpath(path, ROOT)
        result.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    return result.hexdigest()


def build_case(case: Path, source: Path, old: str, new: str, work: Path, patch: Path) -> None:
    """Lay out the workflow input: both source trees, the current model, its scope and the diff."""
    case.mkdir()
    for name, commit in (("old-source", old), ("new-source", new)):
        archive = case / f"{name}.tar"
        git(source, "archive", "--format=tar", commit, output=archive)
        (case / name).mkdir()
        unpacked = subprocess.run(["tar", "-xf", str(archive), "-C", str(case / name)], capture_output=True, text=True)
        archive.unlink()
        if unpacked.returncode:
            raise CIError(f"cannot unpack {name}: {unpacked.stderr.strip()[:500]}")
    shutil.copytree(work / "spec", case / "spec")
    shutil.copyfile(work / "modeling-brief.md", case / "model-scope.md")
    shutil.copyfile(patch, case / "update.patch")


def run(
    case: Path, output: Path, *, agent: str, model: str | None, effort: str | None, claude_alias: str | None
) -> dict[str, Any]:
    """Start the workflow; return its run.json, or fail when it did not complete."""
    if not script().is_file():
        raise CIError(f"--workflow needs a Specular source checkout; {script()} is missing")
    command = [sys.executable, str(script()), "start", str(case), str(output)]
    if model:
        command.append(f"--model={model}")
    # The workflow calls Codex itself, without an effort setting; other agents
    # go through their Specular adapter.
    if agent != "codex":
        command.append(f"--agent={agent}")
        if effort:
            command.append(f"--effort={effort}")
        if agent == "claude-code" and claude_alias:
            command.append(f"--claude-alias={claude_alias}")
    environment = dict(os.environ)
    environment.setdefault("TLA2TOOLS", str(layout.runtime_root(ROOT) / "lib" / jars.TLC))
    # The workflow's agents hold the CI lease, as the Agent conversation does.
    code = subprocess.run(
        command, env=environment, stdin=subprocess.DEVNULL, pass_fds=inherited_run_lock_fds(environment)
    ).returncode
    state = read_json(output / "run.json") if (output / "run.json").is_file() else {}
    status = state.get("status")
    if status not in ("completed", "needs_review"):
        raise CIError(f"update workflow did not complete (exit {code}, status {status}); see {output}")
    failed = sorted(name for name, result in state.get("checks", {}).items() if result == "failed")
    if failed:
        raise CIError(f"update workflow checks failed: {', '.join(failed)}; see {output}")
    return state


def hand_back(output: Path, state: dict[str, Any], work: Path) -> None:
    """Make the workflow's suite the new model and its bug list the CI report."""
    shutil.rmtree(work / "spec")
    shutil.copytree(output / "properties/spec", work / "spec")
    report = ["# Update workflow result", "", (output / "bugs.md").read_text().strip(), ""]
    reasons = state.get("round3", {}).get("review", [])
    if reasons:
        report += ["## Review notes from the workflow", "", *(f"- {reason}" for reason in reasons), ""]
    (work / "ci-report.md").write_text("\n".join(report))


def verdict(output: Path) -> str:
    """Any listed bug fails the check until the workflow says which bugs the update introduced."""
    lines = (output / "bugs.md").read_text().splitlines()
    return "PASS" if lines and lines[0].strip("#* ") == "NO BUGS" else "FAIL"
