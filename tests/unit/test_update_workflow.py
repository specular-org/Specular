"""The reuse key and the input of the update workflow."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from specular import update_workflow
from specular.ci_store import CIError
from specular.ci_workflow import CIPipeline
from specular.pipelinelib import PHASE_TIME_LIMIT_RC


@pytest.fixture
def workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "checkout"
    directory = root / "research/ci-evolution/workflow"
    (directory / "watch").mkdir(parents=True)
    (directory / "run.py").write_text("print('run')\n")
    (directory / "watch/tlc").write_text("#!/bin/sh\n")
    (directory / "test_run.py").write_text("def test(): pass\n")
    monkeypatch.setattr(update_workflow, "ROOT", root)
    monkeypatch.setattr(update_workflow, "WORKFLOW", directory)
    monkeypatch.delenv(update_workflow.RUN_ENV, raising=False)
    return directory


@pytest.mark.parametrize(
    ("agent", "requested", "expected"),
    [
        ("codex", None, []),
        ("codex", "default", []),
        ("codex", "", []),
        ("codex", "low", ["--effort=low"]),
        ("claude-code", None, ["--agent=claude-code", "--effort=max"]),
        ("claude-code", "default", ["--agent=claude-code", "--effort=default"]),
        ("claude-code", "", ["--agent=claude-code", "--effort=default"]),
        ("claude-code", "low", ["--agent=claude-code", "--effort=low"]),
        ("claude-code", "max", ["--agent=claude-code", "--effort=max"]),
    ],
)
def test_pipeline_effort_reaches_the_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, requested: str | None, expected: list[str]
) -> None:
    monkeypatch.delenv("SPECULAR_EFFORT", raising=False)
    monkeypatch.delenv("CODEX_EFFORT", raising=False)
    pipeline = CIPipeline()
    pipeline.agent, pipeline.effort = agent, requested
    _, effort = pipeline._resolved_run_tuning()
    args = update_workflow.start_arguments(
        tmp_path / "case", tmp_path / "out", agent=agent, model=None, effort=effort, claude_alias=None
    )
    assert args[3:] == expected


def test_any_workflow_file_changes_the_key(workflow: Path) -> None:
    before = update_workflow.digest()
    (workflow / "watch/tlc").write_text("#!/bin/sh\nexit 1\n")
    assert update_workflow.digest() != before


def test_the_workflow_tests_do_not_change_the_key(workflow: Path) -> None:
    before = update_workflow.digest()
    (workflow / "test_run.py").write_text("def test(): assert True\n")
    assert update_workflow.digest() == before


def test_moving_the_checkout_keeps_the_key(workflow: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = update_workflow.digest()
    moved = tmp_path / "moved"
    update_workflow.ROOT.rename(moved)
    monkeypatch.setattr(update_workflow, "ROOT", moved)
    monkeypatch.setattr(update_workflow, "WORKFLOW", moved / "research/ci-evolution/workflow")
    assert update_workflow.digest() == before


def test_the_case_holds_every_tracked_file_as_committed(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "tests/test_lock.py").write_text("def test(): pass\n")
    (source / "version.txt").write_text("$Format:%H$\n")
    (source / ".gitattributes").write_text("tests/ export-ignore\nversion.txt export-subst\n")

    def git(*args: str) -> str:
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(source), *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "source")
    commit = git("rev-parse", "HEAD")
    work = tmp_path / "work"
    (work / "spec").mkdir(parents=True)
    (work / "modeling-brief.md").write_text("scope\n")
    (tmp_path / "source.diff").write_text("")
    case = tmp_path / "case"
    update_workflow.build_case(case, source, commit, commit, work, tmp_path / "source.diff")
    for name in ("old-source", "new-source"):
        assert (case / name / "tests/test_lock.py").read_text() == "def test(): pass\n"
        assert (case / name / "version.txt").read_text() == "$Format:%H$\n"
    assert git("status", "--porcelain") == ""


@pytest.mark.parametrize("text", ["none", "0.01", "20", "2.5"])
def test_cost_limits_of_the_workflow_are_accepted(text: str) -> None:
    assert update_workflow.check_cost_limit(text) == text


@pytest.mark.parametrize("text", ["", "0", "-1", "0.001", "nan", "inf", "$5", "None", "USD"])
def test_other_cost_limits_are_refused(text: str) -> None:
    with pytest.raises(ValueError, match="--cost-limit must be a number of at least 0.01, or none"):
        update_workflow.check_cost_limit(text)


@pytest.mark.parametrize(
    ("state", "verdict", "resumable"),
    [
        ({"status": "incomplete", "todo": ["bugs"]}, "INCOMPLETE", True),
        ({"status": "running 02-bugs", "todo": ["bugs"]}, "INCOMPLETE", True),
        ({"status": "failed", "todo": []}, "INCOMPLETE", True),
        ({"status": "completed", "todo": []}, "PASS", True),
        ({"status": "needs_review", "todo": []}, "WARNING", True),
        ({"status": "needs_review", "todo": []}, "INCOMPLETE", False),
        ({"status": "needs_review", "todo": []}, None, False),
        ({"status": "running"}, None, False),
        (None, None, False),
        ("broken", None, False),
    ],
)
def test_which_runs_can_resume(tmp_path: Path, state: Any, verdict: str | None, resumable: bool) -> None:
    if state is not None:
        (tmp_path / "run.json").write_text(state if state == "broken" else json.dumps(state))
    if verdict is not None:
        (tmp_path / "ci-bugs.json").write_text(json.dumps({"verdict": verdict}))
    assert update_workflow.can_resume(tmp_path) is resumable


def test_a_check_is_recorded_under_its_revisions(tmp_path: Path) -> None:
    branch = update_workflow.Revisions(base="t0", revision="t1")
    assert branch.arguments(tmp_path) == [
        f"--ci-dir={tmp_path / update_workflow.BUG_HISTORY}",
        "--base=t0",
        "--revision=t1",
    ]
    pr = update_workflow.Revisions(base="t0", revision="m1", pr=7, pr_base="t0")
    assert pr.arguments(tmp_path)[-2:] == ["--pr=7", "--pr-base=t0"]


@pytest.mark.parametrize(
    ("status", "verdict", "error"),
    [
        ("needs_review", "FAIL", None),
        ("completed", "PASS", None),
        # A failed check of the project is a warning in the verdict, not an error.
        ("needs_review", "WARNING", None),
        ("needs_review", "INCOMPLETE", "update workflow result is INCOMPLETE"),
        ("needs_review", "UNKNOWN", "no valid verdict"),
        ("failed", "INCOMPLETE", "did not complete"),
    ],
)
def test_the_result_is_the_verdict_of_the_bug_history(
    tmp_path: Path, status: str, verdict: str, error: str | None
) -> None:
    (tmp_path / "run.json").write_text(json.dumps({"status": status, "checks": {"lint": "failed"}}))
    (tmp_path / "ci-bugs.json").write_text(json.dumps({"verdict": verdict}))
    if error is None:
        update_workflow.result(tmp_path, 0)
        assert update_workflow.verdict(tmp_path) == verdict
    else:
        with pytest.raises(CIError, match=error):
            update_workflow.result(tmp_path, 0)


def test_usage_adds_up_all_turns(tmp_path: Path) -> None:
    assert update_workflow.usage(tmp_path) is None
    turn = {"seconds": 60.5, "cost_usd": 0.5, "complete": True}
    tokens = {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10}
    state: dict[str, Any] = {"turns": ["01-model", "02-bugs"], "usage": {"01-model": {**turn, **tokens}}}

    def usage(second: dict[str, Any]) -> dict[str, Any] | None:
        state["usage"]["02-bugs"] = second
        (tmp_path / "run.json").write_text(json.dumps(state))
        return update_workflow.usage(tmp_path)

    assert usage({**turn, **tokens}) == {
        "complete": True,
        "runtime_seconds": 121.0,
        "total_tokens": 220,
        "cached_input_tokens": 80,
        "cost_usd": 1.0,
        "phases": {},
    }
    for killed, cost in (({"started": 1.0, "saved": None}, 0.5), ({**turn, "seconds": None}, 1.0)):
        result = usage(killed)
        assert result is not None
        assert (result["complete"], result["runtime_seconds"], result["cost_usd"]) == (False, 60.5, cost)


@pytest.mark.parametrize(
    ("body", "limits", "code"),
    [
        ("time.sleep(30)", {"incremental": 0.01}, PHASE_TIME_LIMIT_RC),
        ("os.kill(os.getpid(), signal.SIGTERM)", {}, 143),
    ],
)
def test_time_limits_and_interrupts_keep_their_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, limits: Any, code: int
) -> None:
    script = tmp_path / "run.py"
    script.write_text(f"import os, signal, time\n{body}\n")
    monkeypatch.setenv(update_workflow.RUN_ENV, str(script))
    monkeypatch.setenv("TLA2TOOLS", "unused")
    (tmp_path / "workflow").mkdir()
    (tmp_path / "workflow/run.json").write_text('{"status": "running 01-model", "todo": ["model"]}')
    pipeline = CIPipeline()
    pipeline.run_dir, pipeline.ci_dir, pipeline.run_id = tmp_path, tmp_path, "my-run"
    pipeline.inputs, pipeline.store, pipeline._attached_existing_run = {}, Mock(root=tmp_path), True
    pipeline.phase_time_limits = limits
    with pytest.raises(SystemExit) as stopped:
        pipeline._run_update_workflow(tmp_path)
    assert stopped.value.code == code


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("print('null')", None),
        (
            'print(\'{"path": "/ci/runs/r/workflow", "revision": "abc"}\')',
            {"path": "/ci/runs/r/workflow", "revision": "abc"},
        ),
        ("print('reusable')", CIError),
        ("print('{\"path\": 1}')", CIError),
        ("import sys; sys.exit('no history')", CIError),
    ],
)
def test_last_complete_check_returns_the_printed_check_and_rejects_invalid_output(
    workflow: Path, tmp_path: Path, script: str, expected: Any
) -> None:
    (workflow / "run.py").write_text(script + "\n")
    if expected is CIError:
        with pytest.raises(CIError, match="PR 7"):
            update_workflow.last_complete_check(tmp_path, 7)
    else:
        assert update_workflow.last_complete_check(tmp_path, 7) == expected
