"""Check one CI update with the update workflow in research/ci-evolution/workflow."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specular import jars, layout, workflow_jdk
from specular.ci_store import CIError, git, read_json

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "research/ci-evolution/workflow"
NEEDS_CHECKOUT = "the update workflow needs an editable install of a Specular checkout (uv tool install -e ./Specular)"
# The agents that the workflow's run.py can start.
AGENTS = ("codex", "claude-code")
# Tests point this at a fixture workflow.
RUN_ENV = "SPECULAR_WORKFLOW_RUN"
COST_LIMIT_EXIT_CODE = 3
# The workflow's bug history of the CI directory's branch and its PRs.
BUG_HISTORY = "update-workflow/bug-history"
VERDICTS = ("PASS", "WARNING", "FAIL", "INCOMPLETE")


def script() -> Path:
    path = Path(os.environ.get(RUN_ENV) or WORKFLOW / "run.py")
    if not path.is_file():
        raise CIError(f"{NEEDS_CHECKOUT}; {path} is missing")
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


def check_agent(agent: str) -> None:
    """Reject an agent that the workflow cannot run, before GitHub CI records a new workflow attempt."""
    if agent not in AGENTS and not os.environ.get(RUN_ENV):
        raise CIError(
            f"The update workflow runs with {' or '.join(AGENTS)}, not {agent}. Set the repository variable "
            "SPECULAR_AGENT to one of them, or SPECULAR_CI_WORKFLOW to 0 to use the earlier pipeline."
        )


def preflight() -> None:
    """Reject setup errors before GitHub CI records a new workflow attempt."""
    script()
    if not os.environ.get(RUN_ENV) and not (WORKFLOW / "default.json").is_file():
        raise CIError(f"{NEEDS_CHECKOUT}; {WORKFLOW / 'default.json'} is missing")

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


@dataclass(frozen=True)
class Revisions:
    """The source revisions that a check compares, as Git tree IDs; the bug history records the check under them.

    base is the source of the current model and revision the checked source. A PR is checked as a local merge
    into its target, pr_base, and lands as another commit, a merge or a squash; the files and so the tree ID are
    the same, so the merge matches the checked PR.
    """

    base: str
    revision: str
    pr: int | None = None
    pr_base: str | None = None

    def arguments(self, ci_dir: Path) -> list[str]:
        arguments = [f"--ci-dir={ci_dir / BUG_HISTORY}", f"--base={self.base}", f"--revision={self.revision}"]
        if self.pr is not None:
            arguments += [f"--pr={self.pr}", f"--pr-base={self.pr_base}"]
        return arguments


def prepare() -> None:
    script()
    os.environ.setdefault("TLA2TOOLS", str(layout.runtime_root(ROOT) / "lib" / jars.TLC))


def start_arguments(
    case: Path, output: Path, *, agent: str, model: str | None, effort: str | None, claude_alias: str | None
) -> list[str]:
    arguments = ["start", str(case), str(output)]
    if model:
        arguments.append(f"--model={model}")
    # The workflow calls Codex directly; --agent selects a Specular adapter.
    if agent != "codex":
        arguments.append(f"--agent={agent}")
    if effort:
        arguments.append(f"--effort={effort}")
    elif agent == "claude-code":
        # Omitted Claude effort already resolved to max. Preserve a reset over the workflow's high default.
        arguments.append("--effort=default")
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


def finished(state: dict[str, Any]) -> bool:
    return state.get("status") in ("completed", "needs_review")


def can_resume(output: Path) -> bool:
    """True if the run can go on, or finished with a result that was not used yet."""
    try:
        state = load(output)
        return verdict(output) != "INCOMPLETE" if finished(state) else "todo" in state
    except (OSError, ValueError, CIError):
        return False


def limit_reason(state: dict[str, Any]) -> str:
    unpriced = any(turn.get("unpriced") for turn in state.get("usage", {}).values())
    return "unknown_price" if unpriced else "reached"


def result(output: Path, code: int) -> dict[str, Any]:
    """Return the finished run.json, or fail when the workflow did not complete.

    The verdict accounts for failed checks: a failed check of the project's configuration is a warning, any other
    failed check, such as SANY on the model, makes the result INCOMPLETE.
    """
    state = load(output)
    if not finished(state):
        raise CIError(f"update workflow did not complete (exit {code}, status {state.get('status')}); see {output}")
    if verdict(output) == "INCOMPLETE":
        raise CIError(f"update workflow result is INCOMPLETE; see {output / 'ci-bugs.json'}")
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
    write_report(output, state, work)


def write_report(output: Path, state: dict[str, Any], work: Path) -> None:
    """Refresh only the human-readable report, leaving the checked model alone."""
    report = ["# Update workflow result", "", (output / "bugs.md").read_text().strip(), ""]
    reasons = state.get("round3", {}).get("review", [])
    if reasons:
        report += ["## Review notes from the workflow", "", *(f"- {reason}" for reason in reasons), ""]
    temporary = work / "ci-report.md.tmp"
    temporary.write_text("\n".join(report))
    temporary.replace(work / "ci-report.md")


def ignore(output: Path, attempt: str, bug: str, actor: str, reason: str) -> str:
    """Use the workflow's journal and its run lock, without starting a check."""
    command = [
        sys.executable,
        str(script()),
        "ignore",
        str(output),
        bug,
        f"--actor={actor}",
        f"--reason={reason}",
        f"--attempt={attempt}",
    ]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    # A dismissal can expose an unfinished TLC check. Like other non-PASS
    # results it exits with 2, so verify the receipt as well as the exit code.
    value = verdict(output)
    expected = f"{value} {output / 'ci-bugs.json'}"
    if result.returncode != (0 if value == "PASS" else 2) or result.stdout.strip() != expected:
        raise CIError(
            result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "could not ignore the finding"
        )
    return value


def verdict(output: Path) -> str:
    """The verdict of the bug history: FAIL only for a reproduced bug that was not reported before."""
    try:
        result = read_json(output / "ci-bugs.json")
    except (OSError, ValueError, CIError) as error:
        raise CIError(f"update workflow left no valid ci-bugs.json; see {output}") from error
    if result.get("verdict") not in VERDICTS:
        raise CIError(f"ci-bugs.json has no valid verdict; see {output}")
    return str(result["verdict"])


def last_complete_check(ci_dir: Path, pr: int) -> dict[str, str] | None:
    """The run path and revision of the PR's latest complete check in the bug history, the one a merge records."""
    command = [sys.executable, str(script()), "last-complete-check", f"--ci-dir={ci_dir / BUG_HISTORY}", f"--pr={pr}"]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode:
        raise CIError(f"the update workflow did not find the checks of PR {pr}: {result.stderr.strip()}")
    # The line that research/ci-evolution/workflow/run.py last-complete-check prints.
    try:
        check = json.loads(result.stdout)
    except ValueError:
        raise CIError(f"the update workflow printed an invalid check of PR {pr}: {result.stdout.strip()}") from None
    if check is None:
        return None
    if not isinstance(check, dict) or not all(isinstance(check.get(key), str) for key in ("path", "revision")):
        raise CIError(f"the update workflow printed an invalid check of PR {pr}: {result.stdout.strip()}")
    return check


def record_merge(ci_dir: Path, checked: Revisions, merged_tree: str, *, pr_revision: str | None = None) -> bool:
    """Tell the bug history that the checked PR was merged; return whether the branch can reuse the PR result.

    The workflow refuses when the merge does not match the PR's latest complete check. It records the merge but
    asks for a check of the merged code when the branch was checked again after the PR, or its latest check did
    not finish and the PR check did not cover that revision. pr_revision is the checked PR tree when the merged
    tree differs: the target moved before the merge, and the branch gets the PR's findings, not its result.
    """
    command = [
        sys.executable,
        str(script()),
        "record-merge",
        f"--ci-dir={ci_dir / BUG_HISTORY}",
        f"--pr={checked.pr}",
        f"--base={checked.base}",
        f"--revision={merged_tree}",
        *([f"--pr-revision={pr_revision}"] if pr_revision is not None else []),
    ]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode:
        raise CIError(f"the update workflow did not record the merge of PR {checked.pr}: {result.stderr.strip()}")
    # The line that research/ci-evolution/workflow/run.py record-merge prints.
    return result.stdout.strip() == "reusable"
