"""The reuse key of the update workflow."""

from __future__ import annotations

from pathlib import Path

import pytest

from specular import update_workflow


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
