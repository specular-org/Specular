"""Prepare and run independent diagram tasks for reproduced model-checking findings."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import unquote

from specular import jars, layout, quota, resumelib, runtime, tlc_tasks
from specular.confirmlib import ID_CHARS, _digest, _expected_mc_ids
from specular.diagram_trace import search_mode
from specular.finding_reports import CONFIRMATION, confirmation_entries, record_path
from specular.phaselib import (
    SPECULAR_ROOT,
    Phase,
    _last_message_path,
    _model_effort_argv,
    _pin_sandbox_config,
    _resource_note_agent,
)
from specular.prompts import render
from specular.resource_summary import (
    RESOURCE_INVOCATION_ENV,
    RESOURCE_PHASE_ENV,
    RESOURCE_ROOT_ENV,
    UsageRecord,
    _atomic_write,
    _parse_usage_file,
    _prepare_work_dir,
    _read_safe_file,
    _safe_regular_file,
)
from specular.snapshotlib import SNAPSHOT_MODE_ENV, sanitize_snapshot_git_environment

_VALIDATED_FILES = "diagram.validated.json"


def render_diagram_prompt(full: bool = False) -> str:
    """Render the diagram brief with shared paths for both checkout and installed runs."""
    tools_dir = SPECULAR_ROOT / "tools" / "finding_diagrams"
    return render(
        "diagrams/BRIEF" if full else "diagrams/BRIEF.trace",
        tools_dir=str(tools_dir),
        example_dir=str(tools_dir / "example"),
    )


def format_diagram_mode(source: str, mode: str, *, requested_full: bool) -> str:
    if requested_full and mode == "trace":
        reason = "TLC used simulation" if source == "simulation" else "the TLC search mode is unknown"
        return f"Full requested, falling back to Trace (replay only) because {reason}"
    return f"{source} -> {mode}"


@dataclass(frozen=True)
class DiagramTask:
    """One finding. Config is relative to spec/ and the trace source to the work directory."""

    work_dir: Path
    finding_id: str
    config: Path
    trace_source: Path
    bug_description: str
    variant: str = "trace"

    @property
    def counterexample(self) -> Path:
        """Path inside the workspace, checked only for the finding being prepared."""
        if not self.trace_source.is_relative_to("spec/output"):
            raise ValueError(f"{self.finding_id} requires a counterexample under spec/output/")
        return self.trace_source.relative_to("spec")

    def mode(self, full: bool) -> tuple[str, str]:
        """Only an explicit BFS banner qualifies this finding for exploration."""
        path = self.work_dir / "spec" / self.counterexample
        with path.open("r", errors="replace") as stream:
            source = search_mode(stream.read(65536))
        return source, "full" if full and source == "bfs" else "trace"

    @property
    def output_dir(self) -> Path:
        return self.work_dir / "diagrams" / self.finding_id / self.variant


@dataclass(frozen=True)
class DiagramConfig:
    adapter: Path
    model: str | None = None
    effort: str | None = None
    codex_profile: str | None = None
    claude_alias: str = "claude"
    max_turns: str = "0"
    agy_project: str | None = None
    max_parallel: int = 4
    full: bool = False
    timeout: int = 1200
    deadline: float | None = None


@dataclass(frozen=True)
class DiagramResult:
    task: DiagramTask
    returncode: int
    response: str
    usage: UsageRecord | None
    validation_error: str | None = None
    execution_error: str | None = None
    skipped: bool = False


@dataclass(frozen=True)
class DiagramBatchResult:
    """Results in finding order, or a shared input error before dispatch."""

    results: tuple[DiagramResult, ...] = ()
    error: str | None = None

    @property
    def successful(self) -> tuple[DiagramResult, ...]:
        return tuple(result for result in self.results if result.returncode == 0)

    @property
    def failed(self) -> tuple[DiagramResult, ...]:
        return tuple(result for result in self.results if result.returncode != 0)


def _diagram_tasks(work_dir: Path, finding_id: str | None) -> list[DiagramTask]:
    """Join current validation results to the final confirmation table."""
    spec = work_dir / "spec"
    if not _safe_regular_file(work_dir, spec / "findings.json"):
        raise ValueError("Missing or unsafe spec/findings.json")
    # Check the shared structure here and each selected trace in _check_diagram_inputs.
    findings, errors = _expected_mc_ids(spec, require_complete=True, check_counterexamples=False)
    if errors or findings is None:
        raise ValueError("\n".join(errors))

    record = record_path(work_dir, CONFIRMATION)
    entries = confirmation_entries(_read_safe_file(work_dir, record))
    if entries is None:
        raise ValueError(f"Invalid finding disposition table in {record.name}")

    tasks = []
    for fid, finding in findings.items():
        entry = entries.get(fid)
        if entry is None or entry.status != "REPRODUCED" or (finding_id is not None and fid != finding_id):
            continue

        # Config names are usually spec-relative. Counterexamples are work-dir-relative.
        config = Path(finding["config"])
        if config.parts[:1] == ("spec",):
            config = config.relative_to("spec")
        trace = Path(finding["counterexample"])

        title = finding.get("title") or finding["invariant"]
        summary = finding.get("summary") or ""
        description = (
            f"# {fid} — {title}\n\n{summary}\n\n"
            f"- Property `{finding['invariant']}`\n"
            f"- Config `{config}`\n"
            f"- Counterexample `{trace.as_posix().removeprefix('spec/')}`\n"
        )
        tasks.append(DiagramTask(work_dir, fid, config, trace, description))

    if finding_id is not None and not tasks:
        raise ValueError(f"{finding_id} is not a reproduced model-checking finding")
    return tasks


def _check_diagram_inputs(task: DiagramTask, root: Path | None = None) -> None:
    if task.config.is_absolute() or task.config.suffix != ".cfg":
        raise ValueError(f"{task.finding_id} requires a relative .cfg")
    for path in (task.config, task.counterexample):
        source = (root or task.work_dir / "spec") / path
        if not _safe_regular_file(task.work_dir, source) or not source.stat().st_size:
            raise ValueError(f"{task.finding_id} has a missing, empty or unsafe input: {path}")


def load_diagram_tasks(work_dir: Path, finding_id: str | None = None) -> list[DiagramTask]:
    """Check all selected inputs without creating any workspaces."""
    tasks = _diagram_tasks(work_dir, finding_id)
    for task in tasks:
        _check_diagram_inputs(task)
    return tasks


def _model_sources(work_dir: Path, spec: Path | None = None) -> list[Path]:
    """Follow local EXTENDS and INSTANCE references, leaving unrelated TLC runs behind."""
    spec = spec or work_dir / "spec"
    pending = {"MC", "base"}
    sources: dict[str, Path] = {}
    while pending:
        name = pending.pop()
        source = spec / f"{name}.tla"
        text = _read_safe_file(work_dir, source)
        if not text.strip():
            raise ValueError(f"Empty model: {source}")
        sources[name] = source

        text = re.sub(r'"(?:\\.|[^"\\])*"|\\\*[^\n]*|\(\*.*?\*\)', " ", text, flags=re.DOTALL)
        for extends, instance in re.findall(r"\bEXTENDS\s+(\w+(?:\s*,\s*\w+)*)|\bINSTANCE\s+(\w+)", text):
            for module in re.findall(r"\w+", extends or instance):
                # Standard and community modules come from TLC's classpath.
                local = spec / f"{module}.tla"
                if module not in sources and (local.exists() or local.is_symlink()):
                    pending.add(module)
    return list(sources.values())


def preview_diagrams(work_dir: Path, finding_id: str | None) -> list[DiagramTask]:
    """Inspect the input set used by prepare_workspace without creating any files."""
    tasks = load_diagram_tasks(work_dir, finding_id)
    if tasks:
        _model_sources(work_dir)
    return tasks


def prepare_workspace(task: DiagramTask, *, restart: bool = False) -> Path:
    """Stage fresh inputs before replacing an incomplete run of this mode."""
    if task.variant not in ("trace", "full"):
        raise ValueError(f"Unsafe diagram mode: {task.variant!r}")
    if not task.finding_id.startswith("MC-") or set(task.finding_id) - ID_CHARS:
        raise ValueError(f"Unsafe finding id: {task.finding_id!r}")
    _check_diagram_inputs(task)
    destination = task.output_dir / "workspace"
    _prepare_work_dir(task.work_dir, task.output_dir)
    existing = any(task.output_dir.iterdir())
    if existing:
        # Only replace a previous Specular run, never an unrelated directory.
        known = ("diagram.log", "diagram.prompt.md", "diagram.usage.json", _VALIDATED_FILES)
        if not restart or not (destination.is_dir() or any((task.output_dir / name).is_file() for name in known)):
            raise FileExistsError(f"Diagram output already exists: {task.output_dir}")

    with tempfile.TemporaryDirectory(dir=task.output_dir.parent) as tmp:
        workspace = Path(tmp) / "workspace"
        workspace.mkdir()
        for source in _model_sources(task.work_dir):
            shutil.copyfile(source, workspace / source.name)
        for path in (task.config, task.counterexample):
            (workspace / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(task.work_dir / "spec" / path, workspace / path)

        (workspace / "BUG.md").write_text(task.bug_description, encoding="utf-8")
        if existing:
            # Discard all stale outputs, including the log and usage from the last attempt.
            task.output_dir.rename(Path(tmp) / "previous")
            task.output_dir.mkdir()
        workspace.rename(destination)
    return destination


def _tla_tools() -> Path:
    return layout.runtime_root(SPECULAR_ROOT) / "lib"


def check_diagram_tools() -> None:
    """Check the local tools used by replay_trace.py without installing anything."""
    for name in ("java", "dot", "gvpr"):
        if not shutil.which(name):
            raise ValueError(f"Cannot find '{name}' on PATH")
    if not shutil.which("neato"):
        print("WARNING: Graphviz neato is needed to verify diagrams using a fixed layout.", file=sys.stderr)
    tools = _tla_tools()
    for name in (jars.TLC, jars.COMMUNITY):
        if not jars.valid(tools / name):
            raise ValueError(f"Missing or invalid {tools / name}. Run specular setup.")


def _diagram_environment(workspace: Path) -> dict[str, str]:
    """Keep phase accounting, logs and prompt settings local to this invocation."""
    env = os.environ.copy()
    for key in (
        RESOURCE_INVOCATION_ENV,
        RESOURCE_PHASE_ENV,
        RESOURCE_ROOT_ENV,
        "SPECULAR_ACTIVITY_LOG",
        "SPECULAR_CI_BORROW_LEASE",
        "SPECULAR_TLC_BINARY",
    ):
        env.pop(key, None)
    env.update(
        PWD=str(workspace),
        TLA_TOOLS=str(_tla_tools()),
        SPECULAR_TLC_BACKEND="tlc",
        SPECULAR_PHASE="diagrams_turn",
        SPECULAR_WORK_DIR=str(workspace.parent),
        SPECULAR_STOP_GATE_WORK_DIR=str(workspace.parent),
        SPECULAR_STOP_GATE="off",
        SPECULAR_RULES="off",
    )
    if env.get(SNAPSHOT_MODE_ENV):
        ceiling = str(workspace.parent.parent.resolve())
        if os.pathsep in ceiling:
            raise RuntimeError("private target path cannot be represented in GIT_CEILING_DIRECTORIES")
        sanitize_snapshot_git_environment(env, ceiling=ceiling)
    _pin_sandbox_config(env, Path.cwd())
    return env


def validate_diagram(task: DiagramTask, response: str, deadline: float | None = None) -> list[Path]:
    """Return the delivered pictures only after every pair passes validation."""
    work = (task.output_dir / "workspace").absolute()
    caption = _read_safe_file(task.work_dir.absolute(), work / "CAPTION.md")
    if not response.strip() or not caption.strip():
        raise ValueError("Expected a final response and a nonempty CAPTION.md")

    inputs = {work / task.config, work / task.counterexample, work / "PADSynth.tla"}
    inputs.update(work / p.name for p in (task.work_dir / "spec").glob("*.tla"))
    for suffix in (".tla", ".cfg"):
        if not any(
            p not in inputs and _safe_regular_file(work, p) and p.read_bytes().strip() for p in work.rglob(f"*{suffix}")
        ):
            raise ValueError(f"No generated {suffix} file")

    sources = []
    partial = False
    for path in sorted(work.rglob("*.json")):
        if path in inputs or not _safe_regular_file(work, path):
            continue
        try:
            data = json.loads(_read_safe_file(work, path))
        except ValueError:
            continue
        if isinstance(data, dict) and all(isinstance(data.get(key), list) for key in ("nodes", "edges")):
            sources.append(path)
            partial |= data.get("timed_out") is True
    if not sources:
        raise ValueError("No recorded diagram JSON")

    # A caption can select the delivered pictures from a directory of intermediate renders.
    linked = re.findall(r"\]\(<?([^\n)]+\.png)>?\)", caption)
    paths = {Path(unquote(name, errors="strict")) for name in linked}
    if any(path.is_absolute() or ".." in path.parts for path in paths):
        raise ValueError("Missing or unsafe PNG/DOT pair in CAPTION.md")
    pictures = sorted({work / path for path in paths} or work.rglob("*.png"))
    if not pictures:
        raise ValueError("No diagram PNG")
    checker = SPECULAR_ROOT / "tools" / "finding_diagrams" / "check_faithful.py"
    if partial and "routes seen" not in caption.lower():
        raise ValueError("CAPTION.md must identify partial exploration as routes seen only")
    labelled = False
    for png in pictures:
        dot = png.with_suffix(".dot")
        if not _safe_regular_file(work, png) or not _safe_regular_file(work, dot):
            raise ValueError(f"Missing or unsafe PNG/DOT pair for {png.name}")
        if partial and "routes seen" in _read_safe_file(work, dot).lower():
            labelled = True
        image = png.read_bytes()
        if not image.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or not image.endswith(
            b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
        ):
            raise ValueError(f"Invalid PNG: {png.name}")
        check = subprocess.run(
            [sys.executable, "-I", checker, dot, *sources],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=60 if deadline is None else min(60, max(0, deadline - time.monotonic())),
        )
        if check.returncode or not re.search(
            r"drawn from them: [1-9]\d* boxes / \d+ arrows; problems: 0\b", check.stdout
        ):
            raise ValueError(f"{dot.name} failed validation: {(check.stdout or check.stderr).strip()}")
    if partial and not labelled:
        raise ValueError("Mark the partial diagram as routes seen only")
    return pictures


def _diagram_manifest(workspace: Path, pictures: list[Path]) -> dict[str, list[int]]:
    """Detect changed deliverables on index refresh without rerunning the checker."""
    files = [workspace / "CAPTION.md", *pictures, *(png.with_suffix(".dot") for png in pictures)]
    manifest = {}
    for path in files:
        if not _safe_regular_file(workspace, path):
            raise ValueError(f"Missing or unsafe diagram file: {path}")
        info = path.stat()
        manifest[path.relative_to(workspace).as_posix()] = [info.st_size, info.st_mtime_ns]
    return manifest


def _input_fingerprint(task: DiagramTask, *, current_models: dict[str, str] | None = None) -> str:
    """Hash the workspace snapshot, or the current inputs using the shared model hashes."""
    if current_models is None:
        root = task.output_dir / "workspace"
        description = _read_safe_file(task.work_dir, root / "BUG.md")
        models = {p.name: runtime.digest(p) for p in _model_sources(task.work_dir, root)}
    else:
        root = task.work_dir / "spec"
        # Match universal newline handling when BUG.md is read from the workspace.
        description = task.bug_description.replace("\r\n", "\n").replace("\r", "\n")
        models = current_models
    _check_diagram_inputs(task, root)
    return _digest(
        [description, models, runtime.digest(root / task.config), runtime.digest(root / task.counterexample)]
    )


def validate_and_record_diagram(
    task: DiagramTask, response: str, fingerprint: str | None = None, deadline: float | None = None
) -> None:
    """Publish the accepted file list outside the agent workspace for later index refreshes."""
    pictures = validate_diagram(task, response, deadline)
    files = _diagram_manifest(task.output_dir.absolute() / "workspace", pictures)
    manifest = {"inputs": fingerprint or _input_fingerprint(task), "files": files}
    _atomic_write(task.work_dir, task.output_dir / _VALIDATED_FILES, json.dumps(manifest, indent=2) + "\n")


def validated_diagrams(work_dir: Path) -> Iterator[tuple[str, list[Path], Path]]:
    """Yield current, reproduced findings with intact, validated deliverables."""
    try:
        tasks = _diagram_tasks(work_dir, None)
        models = {p.name: runtime.digest(p) for p in _model_sources(work_dir)}
    except (OSError, ValueError, RecursionError):
        return

    for task in tasks:
        for mode in ("trace", "full"):
            if delivery := _validated_diagram(replace(task, variant=mode), models):
                saved, pictures = delivery
                yield task.finding_id, pictures, saved.output_dir / "workspace" / "CAPTION.md"


def _validated_diagram(
    task: DiagramTask, models: dict[str, str] | None = None
) -> tuple[DiagramTask, list[Path]] | None:
    """Use the same input and deliverable checks for the index and repeat runs."""
    work_dir = task.work_dir
    output = task.output_dir
    try:
        # Older runs shared one directory. The original run_pad.py brief always explored the state space.
        if not output.exists() and _safe_regular_file(work_dir, output.parent / _VALIDATED_FILES):
            prompt = _read_safe_file(work_dir, output.parent / "diagram.prompt.md")
            full = "--from-trace" in prompt or "run_pad.py" in prompt
            if full != (task.variant == "full") or (not full and "replay_trace.py" not in prompt):
                return None
            task = replace(task, variant="")
            output = task.output_dir
        workspace = output / "workspace"
        manifest = json.loads(_read_safe_file(work_dir, output / _VALIDATED_FILES))
        if not isinstance(manifest, dict):
            return None
        if models is None:
            models = {p.name: runtime.digest(p) for p in _model_sources(work_dir)}
        # Older manifests listed only deliverables. Compare their original workspace inputs.
        files = manifest.get("files", manifest)
        fingerprint = manifest.get("inputs") if "files" in manifest else _input_fingerprint(task)
        if not isinstance(files, dict) or fingerprint != _input_fingerprint(task, current_models=models):
            return None
        pictures = [workspace / name for name in files if name.endswith(".png")]
        if not pictures or _diagram_manifest(workspace, pictures) != files:
            return None
    except (OSError, ValueError, RecursionError):
        return None
    return task, pictures


def plan_diagram(task: DiagramTask, full: bool) -> tuple[DiagramTask, str, bool]:
    """Resolve fallback before looking for a reusable diagram."""
    _check_diagram_inputs(task)
    source, mode = task.mode(full)
    task = replace(task, variant=mode)
    message = format_diagram_mode(source, mode, requested_full=full)
    if delivery := _validated_diagram(task):
        saved, _ = delivery
        return saved, f"{message} (already validated, skipping)", True
    if task.output_dir.exists():
        message += " (starting over)"
    return task, message, False


def run_diagram(cfg: DiagramConfig, task: DiagramTask, *, rate_limited: bool = False) -> DiagramResult:
    """Invoke the adapter once with the rendered brief and account for this finding only."""
    deadline = cfg.deadline if cfg.deadline is not None else time.monotonic() + cfg.timeout
    task, message, skip = plan_diagram(task, cfg.full)
    if rate_limited and not skip:
        return DiagramResult(task, quota.RATE_LIMIT_RC, "", None, execution_error="Not started after rate limit")
    print(f"    [{task.finding_id}] {message}")
    if skip:
        return DiagramResult(task, 0, "", None, skipped=True)
    if time.monotonic() >= deadline:
        return DiagramResult(task, 124, "", None, execution_error="Diagram deadline reached before launch")
    adapter = cfg.adapter.absolute()
    if not adapter.is_file():
        raise FileNotFoundError(f"Diagram adapter not found: {adapter}")
    if not os.access(adapter, os.X_OK):
        raise PermissionError(f"Diagram adapter is not executable: {adapter}")

    workspace = prepare_workspace(task, restart=True).absolute()
    prompt = render_diagram_prompt(full=task.variant == "full")
    # Capture the copied inputs before the agent adds its own modules.
    fingerprint = _input_fingerprint(task)
    output = workspace.parent
    prompt_file = output / "diagram.prompt.md"
    log = output / "diagram.log"
    prompt_file.write_text(prompt, encoding="utf-8")
    command = [
        str(adapter),
        f"--prompt-file={prompt_file}",
        f"--max-turns={cfg.max_turns}",
        f"--claude-alias={cfg.claude_alias}",
        *_model_effort_argv(adapter, cfg.model, cfg.effort, cfg.codex_profile, cfg.agy_project),
        f"--log={log}",
    ]
    env = _diagram_environment(workspace)
    env.update(SPECULAR_DIAGRAM_MODE=task.variant, SPECULAR_DIAGRAM_DEADLINE=str(deadline))
    try:
        tlc_tasks.prepare_environment(env, log, SPECULAR_ROOT)
        _resource_note_agent(task.work_dir, log)
        if time.monotonic() >= deadline:
            return DiagramResult(task, 124, "", None, execution_error="Diagram deadline reached before launch")
        proc = subprocess.Popen(
            command,
            cwd=workspace,
            env=env,
            pass_fds=resumelib.inherited_run_lock_fds(),
            start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            Phase._terminate_processes([proc], announce=False)
            rc = 124
        except BaseException:
            Phase._terminate_processes([proc], announce=False)
            raise
    finally:
        tlc_tasks.stop_owned_tasks(output, log)

    # Codex logs the transcript and saves its final answer separately.
    answer = _last_message_path(log) if adapter.stem == "codex" else log
    root = task.work_dir.absolute()
    response = answer.read_text(errors="replace") if _safe_regular_file(root, answer) else ""
    # Failed calls can still incur cost. An unknown cost stays unknown.
    usage = _parse_usage_file(root, log.with_suffix(".usage.json"))
    if rc == 124:
        return DiagramResult(task, rc, response, usage, execution_error=f"Diagram time limit reached ({cfg.timeout}s)")
    if rc:
        return DiagramResult(task, rc, response, usage, execution_error=f"Adapter exited {rc}")
    try:
        validate_and_record_diagram(task, response, fingerprint, deadline)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return DiagramResult(task, 1, response, usage, validation_error=str(exc))
    return DiagramResult(task, 0, response, usage)


def run_parallel_diagrams(cfg: DiagramConfig, work_dir: Path, finding_id: str | None = None) -> DiagramBatchResult:
    """Run each selected finding once. Only validated diagrams are eligible for reporting."""
    if cfg.timeout < 1:
        raise ValueError("diagram timeout must be positive")
    if cfg.deadline is None:
        cfg = replace(cfg, deadline=time.monotonic() + cfg.timeout)
    if cfg.max_parallel < 1:
        raise ValueError("max_parallel must be at least 1")
    try:
        # Check individual inputs per task so one bad config only fails its finding.
        tasks = _diagram_tasks(work_dir, finding_id)
    except (OSError, ValueError) as exc:
        print(f"WARNING: cannot load diagram tasks: {exc}", file=sys.stderr)
        return DiagramBatchResult(error=str(exc))
    if not tasks:
        print("No reproduced model-checking findings to diagram.")
        return DiagramBatchResult()

    rate_limited = threading.Event()

    def run_one(task: DiagramTask) -> DiagramResult:
        try:
            result = run_diagram(cfg, task, rate_limited=rate_limited.is_set())
        except Exception as exc:
            return DiagramResult(task, 1, "", None, execution_error=str(exc) or type(exc).__name__)
        if result.returncode == quota.RATE_LIMIT_RC:
            # Signal before releasing the slot to the next queued finding.
            rate_limited.set()
        return result

    with ThreadPoolExecutor(max_workers=cfg.max_parallel) as pool:
        batch = DiagramBatchResult(tuple(pool.map(run_one, tasks)))

    for result in batch.failed:
        reason = result.validation_error or result.execution_error
        print(f"WARNING: diagram [{result.task.finding_id}] INCOMPLETE ({reason})", file=sys.stderr)
    skipped = sum(result.skipped for result in batch.results)
    print(f"Diagrams: {len(batch.successful) - skipped} completed, {skipped} skipped, {len(batch.failed)} incomplete")
    return batch
