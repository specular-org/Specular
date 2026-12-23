"""Regression tests for optional finding diagrams. All agent and TLC runs are simulated."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from specular import (
    confirmlib,
    diagram_trace,
    diagramlib,
    output_index,
    pipelinelib,
    prompts,
    quota,
    resource_summary,
    tlc_tasks,
)

TOOLS = Path(__file__).resolve().parents[2] / "tools" / "finding_diagrams"


@pytest.fixture
def work(tmp_path: Path) -> Path:
    root = tmp_path / "demo #1" / ".specular-output"
    spec = root / "spec"
    (spec / "output").mkdir(parents=True)
    (spec / "MC.tla").write_text("EXTENDS base, Naturals\n")
    (spec / "base.tla").write_text("INSTANCE Local\n")
    (spec / "Local.tla").write_text("Value == 1\n")
    (spec / "Unrelated.tla").write_text("Value == 2\n")
    (spec / "MC.cfg").write_text("INVARIANT Safe\n")
    findings = []
    report = ["| Entry | Finding | Status | Counts as final bug? |", "|---|---|---|---|"]
    for i, status in enumerate(("REPRODUCED", "REPRODUCED", "FALSE POSITIVE"), 1):
        trace = f"spec/output/trace {i}.out"
        findings.append(
            {
                "id": f"MC-{i}",
                "source": "model-checking",
                "invariant": "Safe",
                "summary": "First line\r\nSecond line",
                "config": "spec/MC.cfg",
                "counterexample": trace,
            }
        )
        report.append(f"| {i} | MC-{i} | {status} | {'yes' if status == 'REPRODUCED' else 'no'} |")
        if status == "REPRODUCED":
            (root / trace).write_text(f"Trace {i}\n")
    (spec / "findings.json").write_text(json.dumps({"workflow_complete": True, "findings": findings}))
    (root / "confirmed-bugs.md").write_text("\n".join(report) + "\n")
    return root


def script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
    path.chmod(0o700)
    return path


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Supply Graphviz's JSON for a fixed two-node picture. Run the real faithfulness checker.
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    graph = {
        "objects": [{"_gvid": 0, "name": "A"}, {"_gvid": 1, "name": "B"}],
        "edges": [{"tail": 0, "head": 1, "label": "send"}],
    }
    script(tmp_path / "dot", f"echo '{json.dumps(graph)}'")
    (tmp_path / "picture.png").write_bytes(
        base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    )
    monkeypatch.setenv("SPECULAR_RESOURCE_PHASE", "phase4b")
    monkeypatch.setenv("SPECULAR_TLC_BACKEND", "other")
    monkeypatch.setattr(tlc_tasks, "prepare_environment", mock.Mock())
    return script(
        tmp_path / "codex.sh",
        r"""
test -f BUG.md
test "$SPECULAR_TLC_BACKEND" = tlc
test -z "${SPECULAR_RESOURCE_PHASE:-}"
printf '%s\n' "$@" > ../args
echo "$SPECULAR_DIAGRAM_MODE $SPECULAR_DIAGRAM_DEADLINE" > ../mode
echo transcript > ../diagram.log
echo done > ../diagram.last-message.txt
echo '{"agent":"codex","usage":{"total_tokens":42,"cached_input_tokens":12}}' > ../diagram.usage.json
echo 'EXTENDS MC' > Picture.tla
echo 'SPECIFICATION Spec' > Picture.cfg
echo '![diagram](picture.png)' > CAPTION.md
echo 'digraph { A -> B [label="send"] }' > picture.dot
cp "$(dirname "$0")/picture.png" .
echo '{"nodes":["A","B"],"edges":[{"from":"A","label":"send","to":"B"}]}' > graph.json
""",
    )


def test_preview_filters_before_checking_traces_and_leaves_no_workspace(work: Path) -> None:
    tasks = diagramlib.preview_diagrams(work, None)
    assert [task.finding_id for task in tasks] == ["MC-1", "MC-2"]
    with pytest.raises(ValueError, match="not a reproduced"):
        diagramlib.preview_diagrams(work, "MC-3")
    (work / "spec/output/trace 1.out").unlink()
    assert diagramlib.preview_diagrams(work, "MC-2") == [tasks[1]]
    assert not (work / "diagrams").exists()
    _, errors = confirmlib._expected_mc_ids(work / "spec")
    assert any("MC-1 counterexample is missing or empty" in error for error in errors)


def test_duplicate_ids_still_block_dispatch(work: Path) -> None:
    path = work / "spec/findings.json"
    doc = json.loads(path.read_text())
    doc["findings"].append(doc["findings"][0])
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="duplicate id"):
        diagramlib.preview_diagrams(work, "MC-2")


def test_workspace_has_only_required_inputs_and_cannot_be_overwritten(work: Path) -> None:
    (task,) = diagramlib.load_diagram_tasks(work, "MC-2")
    workspace = diagramlib.prepare_workspace(task)
    assert {p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()} == {
        "MC.tla",
        "base.tla",
        "Local.tla",
        "MC.cfg",
        "output/trace 2.out",
        "BUG.md",
    }
    assert "output/trace 2.out" in (workspace / "BUG.md").read_text()
    with pytest.raises(FileExistsError):
        diagramlib.prepare_workspace(task)


@pytest.mark.parametrize("problem", ["missing", "empty", "symlink", "outside", "config"])
def test_bad_input_fails_only_its_finding(work: Path, adapter: Path, problem: str) -> None:
    trace = work / "spec/output/trace 1.out"
    if problem == "missing":
        trace.unlink()
    elif problem == "empty":
        trace.write_bytes(b"")
    elif problem == "symlink":
        trace.unlink()
        trace.symlink_to(work / "spec/output/trace 2.out")
    else:
        index = work / "spec/findings.json"
        doc = json.loads(index.read_text())
        if problem == "outside":
            doc["findings"][0]["counterexample"] = "spec/MC.cfg"
        else:
            doc["findings"][0]["config"] = "missing.cfg"
        index.write_text(json.dumps(doc))
    batch = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work)
    assert batch.error is None
    assert [r.task.finding_id for r in batch.failed] == ["MC-1"]
    assert [r.task.finding_id for r in batch.successful] == ["MC-2"]
    assert not (work / "diagrams/MC-1").exists()


@pytest.mark.parametrize("name,answer", [("codex", "done"), ("claude-code", "transcript")])
def test_adapter_receives_only_the_rendered_brief(work: Path, adapter: Path, name: str, answer: str) -> None:
    if name != adapter.stem:
        adapter = adapter.rename(adapter.with_name(f"{name}.sh"))
    cfg = diagramlib.DiagramConfig(adapter, model="demo", effort="high")
    (result,) = diagramlib.run_parallel_diagrams(cfg, work, "MC-2").successful
    assert result.response.strip() == answer
    output = result.task.output_dir
    args = (output / "args").read_text().splitlines()
    assert "--model=demo" in args and "--effort=high" in args
    prompt = output / "diagram.prompt.md"
    assert [arg for arg in args if arg.startswith("--prompt")] == [f"--prompt-file={prompt}"]
    assert prompt.read_text() == prompts.render(
        "diagrams/BRIEF.trace", tools_dir=str(TOOLS), example_dir=str(TOOLS / "example")
    )
    assert "diagrams/MC-2/trace/workspace/picture.png" in output_index.render_target_index("demo", work)


def test_repeat_skips_validated_modes_and_reuses_trace_for_simulation(
    work: Path, adapter: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (work / "spec/output/trace 1.out").write_text("Running breadth-first search Model-Checking\n")
    (work / "spec/output/trace 2.out").write_text("Running Random Simulation\n")
    trace = diagramlib.DiagramConfig(adapter)
    full = diagramlib.DiagramConfig(adapter, full=True)
    assert len(diagramlib.run_parallel_diagrams(trace, work).successful) == 2
    batch = diagramlib.run_parallel_diagrams(full, work)
    assert [(r.task.variant, r.skipped) for r in batch.successful] == [("full", False), ("trace", True)]
    index = output_index.render_target_index("demo", work)
    for mode in ("trace", "full"):
        assert f"diagrams/MC-1/{mode}/workspace/picture.png" in index
        assert f"diagrams/MC-1/{mode}/workspace/CAPTION.md" in index
    assert not (work / "diagrams/MC-2/full").exists()
    capsys.readouterr()
    with mock.patch.object(diagramlib, "prepare_workspace", side_effect=AssertionError("unexpected launch")):
        for cfg in (trace, full):
            batch = diagramlib.run_parallel_diagrams(cfg, work)
            assert len(batch.successful) == 2
            assert all(r.skipped and r.usage is None for r in batch.successful)
    assert capsys.readouterr().out.count("already validated, skipping") == 4


def test_restart_replaces_only_the_incomplete_mode(work: Path, adapter: Path) -> None:
    (work / "spec/output/trace 1.out").write_text("Running breadth-first search Model-Checking\n")
    trace = diagramlib.DiagramConfig(adapter)
    full = diagramlib.DiagramConfig(adapter, full=True)
    (saved,) = diagramlib.run_parallel_diagrams(trace, work, "MC-1").successful
    original = adapter.read_text()
    with adapter.open("a") as stream:
        stream.write("touch stale ../stale\nexit 1\n")
    (failed,) = diagramlib.run_parallel_diagrams(full, work, "MC-1").failed
    output = failed.task.output_dir
    assert failed.usage and (output / "workspace/stale").exists()
    script(adapter, "test ! -e stale && test ! -e ../stale || exit 2\nexit 7")
    (retry,) = diagramlib.run_parallel_diagrams(full, work, "MC-1").failed
    assert retry.returncode == 7 and retry.usage is None and not retry.response
    adapter.write_text(original)
    (done,) = diagramlib.run_parallel_diagrams(full, work, "MC-1").successful
    assert not done.skipped and done.task.output_dir == output
    assert (saved.task.output_dir / "diagram.validated.json").is_file()
    assert len(list(diagramlib.validated_diagrams(work))) == 2


def test_changed_inputs_or_damaged_output_are_not_reused(work: Path, adapter: Path) -> None:
    cfg = diagramlib.DiagramConfig(adapter)
    (first,) = diagramlib.run_parallel_diagrams(cfg, work, "MC-1").successful
    workspace = first.task.output_dir / "workspace"
    for path in (workspace / "picture.png", work / "spec/MC.cfg"):
        path.write_text("changed")
        (result,) = diagramlib.run_parallel_diagrams(cfg, work, "MC-1").successful
        assert not result.skipped
    assert (workspace / "MC.cfg").read_text() == "changed"


@pytest.mark.parametrize("old_tool", [False, True])
def test_legacy_full_is_reused_only_for_full(work: Path, adapter: Path, old_tool: bool) -> None:
    (work / "spec/output/trace 1.out").write_text("Running breadth-first search Model-Checking\n")
    full = diagramlib.DiagramConfig(adapter, full=True)
    (first,) = diagramlib.run_parallel_diagrams(full, work, "MC-1").successful
    output = first.task.output_dir
    for item in output.iterdir():
        item.rename(output.parent / item.name)
    output.rmdir()
    if old_tool:
        (output.parent / "diagram.prompt.md").write_text("run_pad.py <dir> <Module.tla>")
    (second,) = diagramlib.run_parallel_diagrams(full, work, "MC-1").successful
    assert second.skipped and second.task.output_dir == output.parent
    (trace,) = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work, "MC-1").successful
    assert not trace.skipped and len(list(diagramlib.validated_diagrams(work))) == 2


def test_restart_preserves_unrelated_directory(work: Path, adapter: Path) -> None:
    note = work / "diagrams/MC-1/trace/notes.txt"
    note.parent.mkdir(parents=True)
    note.write_text("keep")
    assert diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work, "MC-1").failed
    assert note.read_text() == "keep"


def test_restart_rejects_a_symlinked_mode_directory(work: Path, adapter: Path) -> None:
    target = work / "diagrams/MC-1/trace"
    target.parent.mkdir(parents=True)
    target.symlink_to(work / "spec", target_is_directory=True)
    (result,) = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work, "MC-1").failed
    assert "unsafe" in str(result.execution_error)
    assert (work / "spec/MC.tla").is_file()


@pytest.mark.parametrize("legacy", [False, True])
def test_index_matches_each_diagram_to_its_current_inputs(work: Path, adapter: Path, legacy: bool) -> None:
    batch = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work)
    assert len(batch.successful) == 2
    if legacy:
        for result in batch.successful:
            manifest = result.task.output_dir / "diagram.validated.json"
            manifest.write_text(json.dumps(json.loads(manifest.read_text())["files"]))

    def visible() -> set[str]:
        return {fid for fid, _, _ in diagramlib.validated_diagrams(work)}

    index = work / "spec/findings.json"
    doc = json.loads(index.read_text())
    first = doc["findings"][0]
    (work / "spec/Unrelated.tla").write_text("Changed")
    assert visible() == {"MC-1", "MC-2"}
    for field in ("title", "invariant", "summary"):
        doc["findings"][0] = {**first, field: "different finding"}
        index.write_text(json.dumps(doc))
        assert visible() == {"MC-2"}
    doc["findings"].pop(0)
    index.write_text(json.dumps(doc))
    assert visible() == {"MC-2"}

    for name in ("output/trace 2.out", "MC.cfg", "Local.tla"):
        path = work / "spec" / name
        original = path.read_bytes()
        path.write_bytes(original + b"changed")
        assert not visible()
        path.write_bytes(original)
        assert visible() == {"MC-2"}


def test_encoded_caption_links_are_decoded_once(work: Path, adapter: Path) -> None:
    with adapter.open("a") as stream:
        stream.write(
            'mv picture.png "Guava B6+%20.png"\n'
            'mv picture.dot "Guava B6+%20.dot"\n'
            'echo "![diagram](Guava%20B6+%2520.png)" > CAPTION.md\n'
        )
    batch = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work, "MC-2")
    assert len(batch.successful) == 1
    assert "diagrams/MC-2/trace/workspace/Guava%20B6%2B%2520.png" in output_index.render_target_index("demo", work)


@pytest.mark.parametrize(
    "change,reason",
    [
        ("> ../diagram.last-message.txt", "final response"),
        ("> CAPTION.md", "CAPTION.md"),
        ("> Picture.tla", "No generated .tla"),
        ("> Picture.cfg", "No generated .cfg"),
        ("> graph.json", "No recorded diagram JSON"),
        ("rm picture.dot", "PNG/DOT pair"),
        ("echo broken > picture.png", "Invalid PNG"),
        ('echo "![diagram](%2E%2E%2Fpicture.png)" > CAPTION.md', "unsafe"),
        ("""echo '{"nodes":["A","B"],"edges":[]}' > graph.json""", "arrow not recorded"),
    ],
)
def test_invalid_delivery_keeps_usage_but_stays_out_of_the_index(
    work: Path, adapter: Path, change: str, reason: str
) -> None:
    with adapter.open("a") as stream:
        stream.write(change + "\n")
    (failed,) = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work, "MC-1").failed
    assert failed.validation_error and reason in failed.validation_error
    assert failed.usage and failed.usage.total_tokens == 42
    assert "## Finding Diagrams" not in output_index.render_target_index("demo", work)


@pytest.mark.parametrize("validated", [False, True])
def test_rate_limit_stops_only_queued_launches(work: Path, adapter: Path, validated: bool) -> None:
    cfg = diagramlib.DiagramConfig(adapter, max_parallel=1)
    if validated:
        assert diagramlib.run_parallel_diagrams(cfg, work, "MC-2").successful
    script(adapter, f"exit {quota.RATE_LIMIT_RC}")
    batch = diagramlib.run_parallel_diagrams(cfg, work)
    assert [r.returncode for r in batch.results] == [quota.RATE_LIMIT_RC, 0 if validated else quota.RATE_LIMIT_RC]
    assert batch.results[1].skipped == validated
    assert (work / "diagrams/MC-2").exists() == validated


def test_run_pad_rejects_a_previous_dot_after_tlc_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script(tmp_path / "bash", "exit 1")
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "old.dot").write_text("digraph { A -> B }")
    result = subprocess.run(
        [sys.executable, "-I", TOOLS / "run_pad.py", tmp_path, "MC.tla", "MC.cfg", "old"],
        capture_output=True,
        text=True,
    )
    assert result.returncode and "did not update old.dot" in result.stderr
    assert not (tmp_path / "old.png").exists()


def test_pipeline_diagrams_are_optional_and_failure_does_not_abort_reporting() -> None:
    pipeline = pipelinelib.Pipeline()
    assert not pipeline.enable_diagrams
    assert pipeline.parse_args(["--enable-diagrams", "demo"]) is None
    assert pipeline.enable_diagrams
    with mock.patch.object(pipeline, "_phase", side_effect=SystemExit(1)) as launch:
        pipeline.run_diagrams()
    launch.assert_called_once()


def test_reclassification_preserves_diagram_usage_without_counting_it_twice(work: Path) -> None:
    root = work.parent.parent
    summary = work / "summary.md"
    resource_summary.publish_findings_summary("demo", work, root)
    before = summary.read_text()
    assert resource_summary.DIAGRAMS.label not in before
    usage = resource_summary.UsageRecord("codex", None, 120, 80, 0.25, True)
    resource_summary.publish_diagram_summary("demo", work, {"MC-2": usage}, 8.0)
    after = summary.read_text()
    row = "| Finding diagrams (optional) | 8s | 120 total (80 cached) | $0.25 |\n"
    assert after.count(row) == 1 and after.replace(row, "") == before
    for _ in range(2):
        resource_summary.publish_findings_summary("demo", work, root)
        assert summary.read_text() == after


@pytest.mark.parametrize(
    "banner, expected",
    [
        ("Running breadth-first search Model-Checking with fp 12", "full"),
        ("Running Random Simulation with seed 23", "trace"),
        ("Running Simulation with seed 23", "trace"),
        ("no banner", "trace"),
        ("Running breadth-first search Model-Checking\nRunning Random Simulation", "trace"),
    ],
)
def test_full_requires_explicit_bfs(work: Path, adapter: Path, banner: str, expected: str) -> None:
    path = work / "spec/output/trace 1.out"
    path.write_text(f"TLC2\n{banner}\nParsing file MC.tla\n")
    cfg = diagramlib.DiagramConfig(adapter, full=True, timeout=30)
    (result,) = diagramlib.run_parallel_diagrams(cfg, work, "MC-1").successful
    mode, deadline = (result.task.output_dir / "mode").read_text().split()
    assert mode == expected
    assert 0 < float(deadline) - time.monotonic() <= 30
    text = (result.task.output_dir / "diagram.prompt.md").read_text()
    assert text == diagramlib.render_diagram_prompt(full=mode == "full")
    assert "replay_trace.py" in text and "--search" not in text
    assert all(ref in text for ref in ("PD_Init", "PD_Next", "PD_Vars", "PD_Fair"))
    assert ("big state spaces" in text) == (mode == "full")
    assert ("--full" in text) == (mode == "full")
    assert ("--from-trace diagram/trace.json" in text) == (mode == "full")


@pytest.mark.parametrize(
    "banner, reason",
    [("Running Random Simulation", "TLC used simulation"), ("no banner", "the TLC search mode is unknown")],
)
def test_full_reports_fallback_per_finding(
    work: Path, adapter: Path, capsys: pytest.CaptureFixture[str], banner: str, reason: str
) -> None:
    (work / "spec/output/trace 1.out").write_text("Running breadth-first search Model-Checking\n")
    (work / "spec/output/trace 2.out").write_text(f"{banner}\n")
    batch = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter, full=True), work)
    assert len(batch.successful) == 2
    output = capsys.readouterr().out
    assert "[MC-1] bfs -> full" in output
    assert f"[MC-2] Full requested, falling back to Trace (replay only) because {reason}" in output
    assert output.count("falling back") == 1


def test_batch_timeout_stops_adapter_and_skips_queue(work: Path, adapter: Path) -> None:
    script(adapter, "echo started > ../started\nsleep 30\necho late > ../late")
    # Allow for the first launch of a new script on a busy macOS runner.
    cfg = diagramlib.DiagramConfig(adapter, max_parallel=1, timeout=5)
    started = time.monotonic()
    batch = diagramlib.run_parallel_diagrams(cfg, work)
    assert time.monotonic() - started < 10
    assert [r.returncode for r in batch.failed] == [124, 124]
    assert (work / "diagrams/MC-1/trace/started").is_file()
    assert not (work / "diagrams/MC-2").exists()
    assert not list(diagramlib.validated_diagrams(work))


def test_partial_diagram_must_disclose_coverage(work: Path, adapter: Path) -> None:
    (result,) = diagramlib.run_parallel_diagrams(diagramlib.DiagramConfig(adapter), work, "MC-1").successful
    folder = result.task.output_dir / "workspace"
    path = folder / "graph.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "timed_out": True}))
    with pytest.raises(ValueError, match="CAPTION"):
        diagramlib.validate_diagram(result.task, "done")
    (folder / "CAPTION.md").write_text("Routes seen only (time limit)")
    with pytest.raises(ValueError, match="partial diagram"):
        diagramlib.validate_diagram(result.task, "done")
    (folder / "picture.dot").write_text('digraph { label="Routes seen only (time limit)" }')
    assert diagramlib.validate_diagram(result.task, "done") == [folder / "picture.png"]


def test_pipeline_forwards_diagram_options_only_to_diagrams() -> None:
    pipeline = pipelinelib.Pipeline()
    assert pipeline.parse_args(["--full-diagrams", "--diagram-timeout=75", "demo"]) is None
    assert pipeline.enable_diagrams
    saved = pipeline._resume_configuration_document()
    resumed = pipelinelib.Pipeline()
    resumed._restore_resume_configuration(saved)
    assert resumed.enable_diagrams and resumed.full_diagrams and resumed.diagram_timeout == "75"
    with mock.patch.object(pipeline, "_phase") as launch:
        pipeline.run_diagrams()
    assert launch.call_args.args[2][-2:] == ["--full", "--diagram-timeout=75"]
    assert pipelinelib.Pipeline().parse_args(["--diagram-timeout=0", "demo"]) == 1
    off = pipelinelib.Pipeline()
    assert off.parse_args(["--diagram-timeout=30", "demo"]) is None
    assert not off.enable_diagrams


def test_trace_only_denies_full_without_starting_tlc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Drawing.tla").write_text("EXTENDS MC")
    (tmp_path / "MC.cfg").write_text("SPECIFICATION MCSpec")
    (tmp_path / "bfs.out").write_text("Running Random Simulation with seed 5\n")
    monkeypatch.setenv("SPECULAR_DIAGRAM_MODE", "full")
    cmd: list[str | Path] = [sys.executable, "-I", TOOLS / "replay_trace.py", "Drawing.tla", "--full", "test.cfg"]
    result = subprocess.run(
        [*cmd, "--trace", "bfs.out", "--config", "MC.cfg"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode and "requires a finding from a BFS run" in result.stderr
    monkeypatch.setenv("SPECULAR_DIAGRAM_MODE", "trace")
    result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode and "requires a Full diagram run" in result.stderr
    assert not (tmp_path / "diagram").exists()


@pytest.mark.parametrize(
    "source, message", [("simulation", "BFS run"), ("unknown", "BFS run"), ("bfs", "mapping changed")]
)
def test_full_rejects_incompatible_replay_before_tlc(tmp_path: Path, source: str, message: str) -> None:
    (tmp_path / "Drawing.tla").write_text("EXTENDS MC")
    trace = {"source": "saved", "search_mode": source, "module": "Drawing.tla", "modules": {"Drawing.tla": "old"}}
    (tmp_path / "trace.json").write_text(json.dumps(trace))
    cmd: list[str | Path] = [
        sys.executable,
        "-I",
        TOOLS / "replay_trace.py",
        "Drawing.tla",
        "--full",
        "graph.cfg",
        "--from-trace",
        "trace.json",
    ]
    result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode and message in result.stderr


@pytest.mark.parametrize("behavior", ["SPECIFICATION Dynamic", "INIT Start\nNEXT Advance"])
def test_replay_binds_states_and_uses_mapping_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, behavior: str
) -> None:
    # Simulate the TLC runner. Inspect the actual wrapper and config sent to it.
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    script(
        tmp_path / "bash",
        r"""
case " $* " in *" -D "*) exit 99 ;; esac
cat > trace.tlc.out <<'EOF'
Error: The behavior up to this point is:
State 1: <Initial predicate>
/\ alpha = "A"
/\ dest = "B"
/\ edgeLabels = {"send"}

State 2: <PADAdvance>
/\ alpha = "B"
/\ dest = "B"
/\ edgeLabels = {}

EOF
exit 12
""",
    )
    (tmp_path / "MC.tla").write_text(
        "VARIABLE x\nCONSTANT Ready\nDynamic ==\n    /\\ Start\n    /\\ [][Advance]_<<x>>\n"
    )
    (tmp_path / "MC.cfg").write_text(f"{behavior}\nCONSTANTS Ready = Ready s1 = s1\nINVARIANT Safe\n")
    (tmp_path / "Drawing.tla").write_text(
        "EXTENDS MC\nPD_Init == Start\nPD_Next == Advance\nPD_Vars == <<x>>\nPD_Fair == TRUE\n"
    )
    (tmp_path / "input.out").write_text(
        "Error: The behavior up to this point is:\nState 1: <Initial predicate>\nx = s1\n\nState 2: <Advance>\nx = Ready\n\n"
    )
    subprocess.run(
        [sys.executable, "-I", TOOLS / "replay_trace.py", "Drawing.tla", "--config", "MC.cfg", "--trace", "input.out"],
        cwd=tmp_path,
        check=True,
        timeout=10,
    )
    body = (tmp_path / "diagram/PADReplay.tla").read_text()
    cfg = (tmp_path / "diagram/trace.cfg").read_text()
    assert "CONSTANTS s1\n" in body and cfg.count("s1 = s1") == 1
    assert "INVARIANT Safe" in cfg
    assert (
        "SPECIFICATION PADSpec" if behavior.startswith("SPECIFICATION") else "INIT PADStart\nNEXT PADAdvance"
    ) in cfg
    assert "[PAD_f_x |-> s1]" in body and "[PAD_f_x |-> Ready]" in body
    assert body.index("x = PADRecorded[1].PAD_f_x") < body.index("PADView!PD_Init")
    assert body.index("x' = PADRecorded[PADIndex'].PAD_f_x") < body.index("PADView!PD_Next")
    assert "<<PADView!PD_Vars, PADIndex>>" in body and "PADView!PD_Fair" in body


@pytest.mark.parametrize("occurrence", [1, 2])
def test_deadlock_check_only_for_selected_deadlock_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occurrence: int
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    script(
        tmp_path / "bash",
        r"""
case " $* " in *" -D "*) check=yes ;; *) check=no ;; esac
if test -f full.cfg; then
    test "$check" = no
    echo 'Model checking completed. No error has been found.' > full.tlc.out
    echo '"A" [shape=box];' > graph.dot
    exit 0
fi
if test "$check" = yes; then
    echo 'Error: Deadlock reached.' > trace.tlc.out
    echo 'Error: The behavior up to this point is:' >> trace.tlc.out
else
    echo 'Error: The following behavior constitutes a counter-example:' > trace.tlc.out
fi
cat >> trace.tlc.out <<'EOF'
State 1: <Initial predicate>
/\ alpha = "A"
/\ dest = "A"
/\ edgeLabels = {}

EOF
if test "$check" = yes; then exit 11; fi
echo 'State 2: Stuttering' >> trace.tlc.out
exit 13
""",
    )
    (tmp_path / "MC.tla").write_text("VARIABLE x\n")
    (tmp_path / "MC.cfg").write_text("SPECIFICATION Spec\n")
    (tmp_path / "Drawing.tla").write_text("EXTENDS MC\n")
    (tmp_path / "input.out").write_text(
        "Running breadth-first search Model-Checking\n"
        "Error: Deadlock reached.\nError: The behavior up to this point is:\nState 1: <Init>\nx = 0\n\n"
        "Error: The following behavior constitutes a counter-example:\nState 1: <Init>\nx = 0\n\nState 2: Stuttering\n"
    )
    subprocess.run(
        [
            sys.executable,
            "-I",
            TOOLS / "replay_trace.py",
            "Drawing.tla",
            "--config",
            "MC.cfg",
            "--trace",
            "input.out",
            "--occurrence",
            str(occurrence),
            "--full",
            "MC.cfg",
        ],
        cwd=tmp_path,
        check=True,
        timeout=10,
    )
    data = json.loads((tmp_path / "diagram/full.json").read_text())
    assert data["loop"] == (None if occurrence == 1 else 1)


def test_trace_parser_reads_integer_intervals() -> None:
    text = r"""Error: The behavior up to this point is:
State 1: <Initial predicate>
/\ q = [accepted |-> 2..3, dirtyBytes |-> 0..15]
/\ plannedOps = 1..1
/\ more = <<4..5, -2 .. -1, 1..0, "2..3">>
"""
    (state,) = diagram_trace.parse_states(diagram_trace.select(text))
    assert state["q"] == {"accepted": range(2, 4), "dirtyBytes": range(16)}
    assert state["plannedOps"] == range(1, 2)
    assert state["more"] == (range(4, 6), range(-2, 0), range(0), "2..3")


@pytest.mark.parametrize("value", ["1..", "1..x", "1..2..3"])
def test_trace_parser_rejects_invalid_intervals(value: str) -> None:
    text = f"Error: The behavior up to this point is:\nState 1: <Initial predicate>\nx = {value}\n"
    with pytest.raises(ValueError, match="State 1, variable x"):
        diagram_trace.parse_states(diagram_trace.select(text))


def test_trace_parser_keeps_loop_and_rejects_incomplete_states() -> None:
    text = """Error: The following behavior constitutes a counter-example:
State 1: <Initial predicate>
x = 0

State 2: <Next>
x = 1

Back to state 1: <Next>
"""
    trace = diagram_trace.select(text)
    assert trace.back == 1
    assert diagram_trace.parse_states(trace) == [{"x": 0}, {"x": 1}]
    with pytest.raises(ValueError, match="inconsistent"):
        diagram_trace.parse_states(diagram_trace.select(text.replace("x = 1", "y = 1")))
    with pytest.raises(ValueError, match="Incomplete"):
        diagram_trace.select(text.split("Back to state")[0])
