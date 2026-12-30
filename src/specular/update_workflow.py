"""Check one CI update with the update workflow in research/ci-evolution/workflow."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
from pathlib import Path
from typing import Any

from specular import jars, layout, workflow_jdk
from specular.ci_store import CIError, git, read_json

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "research/ci-evolution/workflow"
# Tests point this at a fixture workflow.
RUN_ENV = "SPECULAR_WORKFLOW_RUN"
COST_LIMIT_EXIT_CODE = 3


def script() -> Path:
    path = Path(os.environ.get(RUN_ENV) or WORKFLOW / "run.py")
    if not path.is_file():
        raise CIError(f"--workflow needs a Specular source checkout; {path} is missing")
    return path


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
        # Every tracked file as committed, through a separate index so the
        # source stays untouched; git archive would leave out export-ignore
        # files and rewrite export-subst ones.
        index = case / f".{name}.index"
        git(source, "read-tree", commit, index=index)
        git(source, "checkout-index", "--all", f"--prefix={case / name}/", index=index)
        index.unlink()
    shutil.copytree(work / "spec", case / "spec")
    shutil.copyfile(work / "modeling-brief.md", case / "model-scope.md")
    shutil.copyfile(patch, case / "update.patch")


def preflight() -> None:
    """Reject setup errors before GitHub CI records a new workflow attempt."""
    script()
    if not os.environ.get(RUN_ENV) and not (WORKFLOW / "default.json").is_file():
        raise CIError(f"--workflow needs a Specular source checkout; {WORKFLOW / 'default.json'} is missing")

    # Runtime preflight already checks the installed JARs.
    for key, name in (("TLA2TOOLS", jars.TLC), ("TLC_COMMUNITY_MODULES", jars.COMMUNITY)):
        path = os.environ.get(key)
        if path is None or (key == "TLC_COMMUNITY_MODULES" and not path):
            continue
        if not os.path.isfile(path) or not jars.valid(Path(path), name=name):
            raise CIError(f"For --workflow, set {key} to a valid {name} file or unset it.")
    try:
        workflow_jdk.require_jdk()
    except ValueError as exc:
        raise CIError(str(exc)) from exc


def prepare() -> None:
    script()
    os.environ.setdefault("TLA2TOOLS", str(layout.runtime_root(ROOT) / "lib" / jars.TLC))


def start_arguments(
    case: Path, output: Path, *, agent: str, model: str | None, effort: str | None, claude_alias: str | None
) -> list[str]:
    arguments = ["start", str(case), str(output)]
    if model:
        arguments.append(f"--model={model}")
    # The workflow calls Codex itself, without an effort setting; other agents
    # go through their Specular adapter.
    if agent != "codex":
        arguments.append(f"--agent={agent}")
        if effort:
            arguments.append(f"--effort={effort}")
        if agent == "claude-code" and claude_alias:
            arguments.append(f"--claude-alias={claude_alias}")
    return arguments


def check_cost_limit(text: str) -> str:
    """Accept what the workflow accepts: USD, or none to remove the limit."""
    with contextlib.suppress(ValueError):
        if text == "none" or 0.01 <= float(text) < math.inf:
            return text
    raise ValueError("--cost-limit must be a number of at least 0.01, or none")


def load(output: Path) -> dict[str, Any]:
    """The workflow's run.json, empty if there is none."""
    path = output / "run.json"
    return read_json(path) if path.is_file() else {}


def failed_checks(state: dict[str, Any]) -> list[str]:
    return sorted(name for name, result in state.get("checks", {}).items() if result == "failed")


def finished(state: dict[str, Any]) -> bool:
    return state.get("status") in ("completed", "needs_review")


def can_resume(output: Path) -> bool:
    """True if the run can go on, or finished but its result was not used yet."""
    try:
        state = load(output)
    except (OSError, ValueError, CIError):
        return False
    return not failed_checks(state) if finished(state) else "todo" in state


def limit_reason(state: dict[str, Any]) -> str:
    unpriced = any(turn.get("unpriced") for turn in state.get("usage", {}).values())
    return "unknown_price" if unpriced else "reached"


def result(output: Path, code: int) -> dict[str, Any]:
    """Return the finished run.json, or fail when the workflow did not complete."""
    state = load(output)
    if not finished(state):
        raise CIError(f"update workflow did not complete (exit {code}, status {state.get('status')}); see {output}")
    if failed := failed_checks(state):
        raise CIError(f"update workflow checks failed: {', '.join(failed)}; see {output}")
    return state


def turns(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [state.get("usage", {}).get(turn) or {} for turn in state.get("turns", [])]


def usage(output: Path) -> dict[str, Any] | None:
    """The time, tokens and cost of all turns so far, in the form of RunUsage.to_object()."""
    used = turns(load(output))
    if not used:
        return None

    def total(*keys: str) -> float | None:
        values = [turn[key] for turn in used for key in keys if turn.get(key) is not None]
        return sum(values) if values else None

    return {
        "complete": all(turn.get("complete") and turn.get("seconds") is not None for turn in used),
        "runtime_seconds": total("seconds"),
        "total_tokens": total("input_tokens", "output_tokens"),
        "cached_input_tokens": total("cached_input_tokens"),
        "cost_usd": total("cost_usd"),
        "phases": {},
    }


def hand_back(output: Path, state: dict[str, Any], work: Path) -> None:
    """Make the workflow's suite the new model and its bug list the CI report."""
    shutil.rmtree(work / "spec", ignore_errors=True)  # It is missing if an earlier attempt stopped here.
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
