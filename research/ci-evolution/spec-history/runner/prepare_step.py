"""Prepare the sandbox workspace of one chain step for one arm.

Layout (the sandbox's /work), as inv-e2e's Specular layout with real history:

  old-source/, new-source/          changed files at the previous CI revision / the step revision (ro)
  previous/.specular-output/        output of the last completed step of this run (ro)
  current/.specular-output/         writable copy of it
  current/.specular-output/artifact git clone of the step revision: upstream history up to it, tag
                                    ci-previous at the previous CI revision, no remote, no reflog
  history/                          H1 only: export of the run's CI history repository (ro)
  model-scope.md, case.json, input-manifest.json, task.md, final-schema.json
  .agents/skills (= .claude/skills) the arm's skill tree (ro)
  lib/, tools/, ci-run/             jars, helpers, ci-result inputs (ro)
  .cache/                           per-step build caches (fresh cargo/go target every step)

The physical directory is WORK/neutral/<random hex>; chain, arm and step are recorded only
outside it, in the attempt directory (attempt.json next to a `ws` symlink).
"""

from __future__ import annotations

import importlib
import os
import secrets
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from paths import EXPERIMENT, HERE, INV_E2E, OUTPUT_DIR, REPO, WORK, chain, read_json, sha256, write_json

sys.path.insert(0, str(EXPERIMENT))
import history as history_store  # noqa: E402

# inv-e2e reads INV_E2E_WORK at import; this runner keeps its own WORK, so point it at a subdirectory.
os.environ.setdefault("INV_E2E_WORK", str(WORK / "inv-e2e-unused"))
sys.path.insert(0, str(INV_E2E))
AGENT = importlib.import_module("agent")
COMMON = importlib.import_module("common")
PREPARE = importlib.import_module("prepare")
H = COMMON.blind_helpers()
SANDBOX_SCRIPTS = ("start_background.sh", "wait_for_pid.sh", "clean_states.sh", "run_model_check.sh", "wait_for_tlc.sh")
CACHE_DIRS = ("cargo", "cargo-target", "go-build", "go-mod", "gopath", "m2", "rebar3", "tmp")
SKIP_FROM_PRIOR = {"artifact"}  # the previous source tree is not part of a CI output


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def scrub_clone(repo: Path) -> None:
    """Drop what a local clone remembers about where it came from."""
    if "origin" in git(repo, "remote").split():
        git(repo, "remote", "remove", "origin")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    shutil.rmtree(repo / ".git" / "logs", ignore_errors=True)
    (repo / ".git" / "FETCH_HEAD").unlink(missing_ok=True)


def clone_source(source: Path, dest: Path, previous_commit: str) -> None:
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(source), str(dest)], check=True)
    scrub_clone(dest)
    for tag in git(dest, "tag", "-l").split():
        git(dest, "tag", "-d", tag)
    git(dest, "tag", "ci-previous", previous_commit)


def changed_files(repo: Path, old: str) -> list[dict[str, str]]:
    rows = []
    for line in git(repo, "diff", "--no-renames", "--name-status", old, "HEAD").splitlines():
        status, path = line.split("\t", 1)
        rows.append({"status": status, "path": path})
    return rows


def snapshot_changed(repo: Path, commit: str, files: list[dict[str, str]], dest: Path, side: str) -> None:
    dest.mkdir()
    for f in files:
        if (side == "old" and f["status"] == "A") or (side == "new" and f["status"] == "D"):
            continue
        target = dest / f["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{f['path']}"],
                                          check=True, capture_output=True).stdout)


def tools_dir(dest: Path, main_tools: Path) -> None:
    """/work/tools as inv-e2e's Specular layout, but the scripts and the trace debugger come from
    the main-tools build, so they match the MCP runtime and the specular CLI the agent uses."""
    dest.mkdir()
    for name in SANDBOX_SCRIPTS:
        shutil.copy2(main_tools / "scripts/infra" / name, dest / name)
    td = main_tools / "tools/trace_debugger"
    shutil.copytree(td / "src", dest / "trace_debugger/src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(td / "requirements.txt", dest / "trace_debugger/requirements.txt")
    shutil.copytree(COMMON.BLIND_TOOLS / "network-guard", dest / "network-guard")
    for f in [*dest.glob("*.sh"), *(dest / "network-guard").iterdir()]:
        f.chmod(0o755)


def runner_commit() -> str | None:
    try:
        commit = git(EXPERIMENT, "rev-parse", "HEAD").strip()
        dirty = bool(git(EXPERIMENT, "status", "--porcelain", "--", str(EXPERIMENT), str(INV_E2E)).strip())
        return commit + ("-dirty" if dirty else "")
    except subprocess.CalledProcessError:
        return None


def task_text(arm: str, run_id: str, token: str) -> str:
    text = (HERE / "prompts/task.md").read_text()
    history_line = (HERE / "prompts/history-input.md").read_text().rstrip("\n") if arm == "h1" else None
    text = text.replace("HISTORY_INPUT\n", history_line + "\n" if history_line else "")
    text = text.replace("RUN_ID", run_id).replace("RUN_TOKEN", token)
    for marker in ("HISTORY_INPUT", "RUN_ID", "RUN_TOKEN"):
        if marker in text:
            raise RuntimeError(f"unfilled {marker} in task text")
    return text


def prepare_step(*, chain_id: str, arm: str, step: str, previous_step: str, prior: Path,
                 history_repo: Path | None, main_tools: Path, logical: Path) -> Path:
    if logical.exists():
        raise SystemExit(f"refusing to overwrite {logical}")
    c = chain(chain_id)
    commits = {s["step"]: s["commit"] for s in c["steps"]}
    source = WORK / chain_id / step / "source"
    skills = WORK / "skills" / arm
    for need in (source / ".git", skills / "manifest.json", prior / "spec", main_tools / "manifest.json"):
        if not need.exists():
            raise SystemExit(f"missing {need}: run materialize.py / build_skills.py / the previous step first")
    if (arm == "h1") != (history_repo is not None):
        raise SystemExit("history is mounted for h1 and only for h1")

    physical = WORK / "neutral" / secrets.token_hex(16)
    token = physical.name[:12]
    run_id = f"incr-{token}"
    stage = physical.with_name(f".{physical.name}.tmp")
    stage.mkdir(parents=True)
    try:
        ignore = lambda d, names: [n for n in names if Path(d) == prior and n in SKIP_FROM_PRIOR]
        (stage / "previous").mkdir()
        (stage / "current").mkdir()
        shutil.copytree(prior, stage / "previous" / OUTPUT_DIR, symlinks=True, ignore=ignore)
        shutil.copytree(prior, stage / "current" / OUTPUT_DIR, symlinks=True, ignore=ignore)
        H.make_tree_owner_writable(stage / "previous")
        H.make_tree_owner_writable(stage / "current")
        artifact = stage / "current" / OUTPUT_DIR / "artifact"
        clone_source(source, artifact, commits[previous_step])
        if git(artifact, "rev-parse", "HEAD").strip() != commits[step]:
            raise RuntimeError(f"{source} is not at {step}")
        files = changed_files(artifact, commits[previous_step])
        snapshot_changed(artifact, commits[previous_step], files, stage / "old-source", "old")
        snapshot_changed(artifact, commits[step], files, stage / "new-source", "new")

        if history_repo is not None:
            history_store.export(history_repo, stage / "history")
            scrub_clone(stage / "history")

        scope = REPO / c["scope"] if c.get("scope") else None
        if scope is None or not scope.is_file():
            raise SystemExit(f"{chain_id}: no modeling scope file")
        shutil.copy2(scope, stage / "model-scope.md")
        write_json(stage / "case.json", {
            "schema_version": 1,
            "changed_files": files,
            "source_history": {"kind": "upstream_history_up_to_current_revision",
                               "previous_ci_revision_tag": "ci-previous",
                               "later_revisions_included": False},
        })
        shutil.copytree(skills, stage / ".agents/skills", ignore=shutil.ignore_patterns("manifest.json"))
        (stage / "lib").mkdir()
        for jar in ("tla2tools.jar", "CommunityModules-deps.jar"):
            shutil.copy2(Path(COMMON.LIB) / jar, stage / "lib" / jar)
        tools_dir(stage / "tools", main_tools)
        (stage / "task.md").write_text(task_text(arm, run_id, token))
        shutil.copy2(INV_E2E / "prompts/final-schema.json", stage / "final-schema.json")
        for name in CACHE_DIRS:
            (stage / ".cache" / name).mkdir(parents=True)
        inputs = {
            "old_source": "/work/old-source", "new_source": "/work/new-source",
            "previous": f"/work/previous/{OUTPUT_DIR}", "current": f"/work/current/{OUTPUT_DIR}",
            "artifact": f"/work/current/{OUTPUT_DIR}/artifact", "model_scope": "/work/model-scope.md",
            "case_metadata": "/work/case.json", "skills": "/work/.agents/skills",
            "libraries": "/work/lib", "tools": "/work/tools",
        }
        if history_repo is not None:
            inputs["history"] = "/work/history"
        write_json(stage / "input-manifest.json", {
            "schema_version": 1,
            "purpose": "incremental_ci_verification",
            "inputs": inputs,
            "forbidden_inputs": [
                "revisions after the current one", "remotes and network git operations",
                "issues, pull requests, advisories, papers, release pages and incident history online",
                "user memory and paths outside /work", "general internet research",
            ],
            "network_policy": "model API and ordinary build dependencies only; research commands are prohibited and audited",
        })
        ci_run = PREPARE.bind_ci_run(stage, main_tools, run_id, {"update_commit": commits[step]})
        for name in ("previous", "ci-run", "old-source", "new-source", ".agents", "lib", "tools"):
            H.make_tree_read_only(stage / name)
        if history_repo is not None:
            H.make_tree_read_only(stage / "history")
        stage.rename(physical)
    except BaseException:
        H.remove_tree(stage)
        raise

    logical.mkdir(parents=True)
    (logical / "ws").symlink_to(physical)
    write_json(logical / "attempt.json", {
        "schema_version": 1,
        "chain": chain_id, "arm": arm, "step": step, "previous_step": previous_step,
        "step_commit": commits[step], "previous_commit": commits[previous_step],
        "physical": str(physical), "run_id": run_id,
        "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
        "prior": str(prior), "prior_tree_sha256": COMMON.tree_hash(prior),
        "history_head": git(history_repo, "rev-parse", "HEAD").strip() if history_repo else None,
        "skills_manifest": read_json(skills / "manifest.json"),
        "skills_tree_sha256": COMMON.tree_hash(physical / ".agents/skills"),
        "task_sha256": sha256(physical / "task.md"),
        "changed_files": len(files),
        "runner_commit": runner_commit(),
        "main_tools": str(main_tools),
        "ci_run": ci_run,
        "agent_started": False,
    })
    return logical
