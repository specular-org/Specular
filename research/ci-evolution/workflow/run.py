"""Update a TLA+ model and its properties for a code change, then look for bugs. The config names the steps."""

import argparse
import difflib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import bug_records
import checking

HERE = Path(__file__).resolve().parent
ROLES = ("model", "properties")
STEPS = ("model", "actions", "properties", "checking", "bugs")
INPUTS = ("old-spec", "model-scope.md", "update.patch")


def save(run, state):
    tmp = run / "run.json.tmp"
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(run / "run.json")


def copy_input(src, dst):
    if src.is_symlink() or any(p.is_symlink() for p in src.rglob("*")):
        raise ValueError(f"Expected self-contained files under {src}")
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copyfile(src, dst)


def prepare(case, run, config, model, review=False, ci=None):
    for path in ("old-source", "new-source", "spec/base.tla", "model-scope.md"):
        if not (case / path).exists():
            raise ValueError(f"Missing input: {case / path}")
    if run.is_relative_to(case):
        raise ValueError("Choose a fresh output directory outside the input case")
    cfg = json.loads(config.read_text())
    if (
        not isinstance(cfg, dict)
        or not {"model", "checks"} <= set(cfg) <= {*STEPS, "checks", "prompts"}
        or not isinstance(cfg["checks"], dict)
        or not isinstance(cfg.setdefault("prompts", {}), dict)
    ):
        raise ValueError(
            "Expected model and checks in the config, optionally actions, properties, checking, bugs and prompts"
        )
    state = {"model": model, "config": cfg, "sessions": {}, "turns": [], "reports": {}, "checks": {}}
    if ci:
        if "bugs" not in cfg or "bugs" in cfg["prompts"]:
            raise ValueError("CI needs the standard final bugs step")
        if any(Path(ci["directory"]).is_relative_to(root) for root in (case, run)):
            raise ValueError("Keep --ci-dir outside the case and run directories")
        state["ci"] = ci
    state["round3_enabled"] = review or "checking" in cfg
    if state["round3_enabled"] and not Path(os.getenv("TLA2TOOLS", "")).is_file():
        raise ValueError("The TLC review requires TLA2TOOLS pointing to a local jar")
    cfg.setdefault("checking", [])
    prompts = [role for role in STEPS if role in cfg]
    for role in prompts:
        if not isinstance(cfg[role], list) or not all(isinstance(s, str) for s in cfg[role]):
            raise ValueError(f"Expected a list of skill paths for {role}")
    for name, command in cfg["checks"].items():
        if (
            not name.isidentifier()
            or not isinstance(command, list)
            or not command
            or not all(isinstance(s, str) for s in command)
        ):
            raise ValueError(f"Expected a named command argument list for {name}")
    # A busy journal must not consume the caller's fresh output path.
    with bug_records.starting(ci) as db:
        run.mkdir(mode=0o700, parents=True, exist_ok=False)
        if ci:
            bug_records.begin(run, ci, db=db)
    for role in prompts:
        skills = [(config.parent / path).read_text() for path in cfg[role]]
        text = (HERE / cfg["prompts"].get(role, f"{role}.md")).read_text()
        marker = "<!-- markdown-format -->\n"
        if ci and role == "bugs":
            origin = (HERE / "skills/bug-origin.md").read_text()
            if marker not in text or marker not in origin:
                raise ValueError("Missing final report instructions")
            skills = [s for s in skills if s != origin]
            text = text.partition(marker)[0].rstrip()
            skills.extend([origin.partition(marker)[0].rstrip(), (HERE / "ci-bugs.md").read_text()])
        (run / f"{role}.prompt.md").write_text("\n\n".join([text, *skills]).replace(marker, ""))
    inputs = run / "inputs"
    inputs.mkdir()
    for name in ("old-source", "new-source", "model-scope.md"):
        copy_input(case / name, inputs / name)
    copy_input(case / "spec", inputs / "old-spec")
    if (case / "update.patch").exists():
        copy_input(case / "update.patch", inputs / "update.patch")
    fill(run, run / "model", inputs / "old-spec")
    fill(run, run / "properties")
    return state


def fill(run, work, spec=None):
    """Give a step untouched sources and a suite without the state files of earlier TLC runs."""
    shutil.copytree(run / "inputs", work)
    (work / "work").mkdir()
    if spec:
        copy_suite(spec, work / "spec")


def copy_suite(src, dst):
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("states", "*_TTrace_*"))


def protected(work):
    """Fingerprint the inputs that a step must leave alone. Everything else is free to use."""
    names = [*INPUTS, "known.md"]
    if work.name.startswith("bugs-") and (work / "prior.json").exists():
        names.append("prior.json")
    if work.name.startswith("checking-"):
        names += ["tools", "tlc", "observer.py", "history.py"]
    roots = [work / name for name in names]
    result = {}
    for root in roots:
        for p in [root, *root.rglob("*")] if root.is_dir() else [root]:
            if p.is_symlink():
                raise ValueError(f"Unexpected symlink {p}")
            if p.is_file():
                result[p.relative_to(work)] = hashlib.sha256(p.read_bytes()).digest()
    return result


def snapshot(work):
    return {
        p.name: p.read_bytes()
        for p in (work / "spec").iterdir()
        if p.suffix in {".tla", ".cfg"} and "_TTrace_" not in p.name and p.is_file() and not p.is_symlink()
    }


def record_changes(run, turn, before, after):
    """Keep the diff of a turn outside the workspace, including on a failed turn."""
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    if not changed:
        return
    with (run / f"{turn}.diff").open("x") as diff:
        for name in changed:
            lines = difflib.unified_diff(
                before.get(name, b"").decode().splitlines(keepends=True),
                after.get(name, b"").decode().splitlines(keepends=True),
                fromfile=f"a/spec/{name}" if name in before else "/dev/null",
                tofile=f"b/spec/{name}" if name in after else "/dev/null",
            )
            for line in lines:
                diff.write(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")


def edit(run, state, role, feedback="", workspace=None):
    work = workspace or (run / role)
    before = protected(work)
    prior = state["sessions"].get(role) if workspace is None else None
    turn = f"{len(state['turns']) + 1:02}-{role}"
    state["turns"].append(turn)
    state["status"] = f"running {turn}"
    save(run, state)
    prompt = (run / f"{role}.prompt.md").read_text()
    command = [
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--sandbox",
        "workspace-write",
        "-c",
        'approval_policy="never"',
        "-c",
        "sandbox_workspace_write.network_access=true",
    ]
    if state["model"]:
        command += ["--model", state["model"]]
    if prior:
        command += ["resume", prior]
        prompt += "\n\nResume this role. Reread the current files before editing.\n" + feedback
    print(f"{turn} {'resume' if prior else 'start'}", flush=True)
    log = run / f"{turn}.jsonl"
    original = snapshot(work)
    try:
        with log.open("x") as stream:
            subprocess.run(
                [*command, "-"],
                input=prompt,
                text=True,
                cwd=work,
                stdout=stream,
                check=True,
            )
    finally:
        record_changes(run, turn, original, snapshot(work))
    sid, report, completed = None, "", False
    with log.open() as stream:
        for line in stream:
            event = json.loads(line)
            if event["type"] == "thread.started":
                sid = event["thread_id"]
            elif event["type"] == "item.completed" and event["item"]["type"] == "agent_message":
                report = event["item"]["text"].strip()
            elif event["type"] == "turn.completed":
                completed = True
    if not sid or not report or not completed:
        raise ValueError(f"Incomplete turn, see {log}")
    if (prior and sid != prior) or (not prior and sid in state["sessions"].values()):
        raise ValueError(f"Unexpected session for {turn}")
    if protected(work) != before:
        raise ValueError(f"{turn} changed its inputs")
    base = work / "spec/base.tla"
    if base.is_symlink():
        raise ValueError(f"{turn} left a symlink at spec/base.tla")
    if not base.read_text().strip():
        raise ValueError(f"{turn} left an empty model")
    state["sessions"][role] = sid
    output = work / "report.md" if workspace else run / f"{role}.md"
    output.write_text(report + "\n")
    state.setdefault("reports", {})[role] = str(output.relative_to(run))
    save(run, state)


def test_actions(run, state):
    """Compare the model with the real code in a fresh workspace and hand back the repaired suite."""
    work = run / f"actions-{len(state['turns']) + 1:02}"
    fill(run, work, run / "model/spec")
    edit(run, state, "actions", workspace=work)
    hand_back(run, work)


def validate(run, state):
    spec = run / "properties/spec"
    folder = run / f"checks-{len(state['turns']):02}"
    folder.mkdir()
    checks = {}
    if jar := state.get("tla2tools"):
        for name in ("base", "Update"):
            if (spec / f"{name}.tla").exists():
                checks[f"sany-{name}"] = ["java", "-cp", jar, "tla2sany.SANY", f"{name}.tla"]
    checks.update(state["config"]["checks"])
    env = os.environ.copy()
    if jar:
        env["TLA2TOOLS"] = jar
    for name, args in checks.items():
        cmd = [
            s.replace("{spec}", str(spec)).replace("{out}", str(folder / name)).replace("{research}", str(HERE.parent))
            for s in args
        ]
        log = folder / f"{name}.log"
        with log.open("w") as stream:
            try:
                result = subprocess.run(cmd, cwd=spec, stdout=stream, stderr=subprocess.STDOUT, env=env)
                failed = result.returncode != 0
            except OSError as error:
                if not state.get("ci") or name not in state["config"]["checks"]:
                    raise
                print(error, file=stream)
                failed = True
        if name.startswith("sany-"):
            output = log.read_text(errors="replace")
            failed |= (
                f"Semantic processing of module {args[-1][:-4]}" not in output
                or "*** Errors:" in output
                or "Semantic errors" in output
            )
        state["checks"][name] = "failed" if failed else "completed"
        save(run, state)
        print(name, state["checks"][name], log, flush=True)


def check_candidate(run, state):
    """Review the suite in a fresh workspace. Its fixes become part of the candidate."""
    name = f"checking-{len(state['turns']) + 1:02}"
    work = run / name
    fill(run, work, run / "properties/spec")
    info = {"workspace": name, "report": f"{name}/report.md"}
    state["round3"] = info
    info["tlc_sha256"] = checking.install(work, state.get("tla2tools"))
    edit(run, state, "checking", workspace=work)
    checking.inventory(work)
    info.update(checking.finalize(work, (work / "report.md").read_text()))
    hand_back(run, work)
    print("TLC review:", work / "report.md", work / ".runs/report.json")
    return bool(info["review"])


def hand_back(run, work):
    """Make the suite of a finished step the candidate."""
    before = snapshot(run / "properties")
    after = snapshot(work)
    if "base.tla" not in after:
        raise ValueError(f"{work.name} must include a regular file named spec/base.tla")
    removed = before.keys() - after.keys()
    for name in removed:
        if (work / "spec" / name).is_symlink():
            raise ValueError(f"{work.name} replaced spec/{name} with a symlink")
    # Remove old names first so case-only renames work on case-insensitive filesystems.
    for name in removed:
        (run / "properties/spec" / name).unlink()
    for name, content in after.items():
        (run / "properties/spec" / name).write_bytes(content)


def find_bugs(run, state):
    """Look for bugs in a fresh workspace and collect those of all steps in one list."""
    work = run / f"bugs-{len(state['turns']) + 1:02}"
    fill(run, work, run / "properties/spec")
    known = [f"# {role}\n\n{(run / path).read_text()}" for role, path in state["reports"].items() if role != "bugs"]
    ci = state.get("ci")
    if ci:
        known.append(bug_records.hints(ci, "\n".join(known), work))
    (work / "known.md").write_text("\n".join(known))
    edit(run, state, "bugs", workspace=work)
    report = bug_records.parse((work / "report.md").read_text()) if ci else None
    hand_back(run, work)
    if ci:
        return report
    shutil.copyfile(work / "report.md", run / "bugs.md")
    print("Bugs:", run / "bugs.md")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("start")
    start.add_argument("case", type=Path)
    start.add_argument("run", type=Path)
    start.add_argument("--config", type=Path, default=HERE / "default.json")
    start.add_argument("--model")
    start.add_argument("--ci-dir", type=Path, help="Persistent bug history for one target branch")
    start.add_argument("--base", help="Revision in old-source/")
    start.add_argument("--revision", help="Revision in new-source/")
    start.add_argument("--pr", type=int, help="PR number (omit for a target branch update)")
    start.add_argument("--pr-base", help="Actual target branch revision of the PR")
    start.add_argument("--round3", action="store_true", help="Add the TLC review if the config does not list it")
    check = commands.add_parser("check", help="Check a finished run again in a fresh workspace")
    check.add_argument("run", type=Path)
    repair = commands.add_parser("repair")
    repair.add_argument("run", type=Path)
    repair.add_argument("role", choices=ROLES)
    repair.add_argument("feedback")
    args = parser.parse_args(argv)
    run = args.run.resolve()
    if args.action == "start":
        try:
            ci = bug_records.context(args.ci_dir, args.base, args.revision, args.pr, args.pr_base)
            state = prepare(args.case.resolve(), run, args.config.resolve(), args.model, args.round3, ci)
        except (OSError, ValueError, sqlite3.Error) as error:
            parser.error(str(error))
        role, feedback = "model", ""
    else:
        try:
            state = json.loads((run / "run.json").read_text())
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if state["status"] not in ("completed", "needs_review"):
            parser.error("Check or repair requires a finished pair of sessions")
        if args.action == "check":
            state["round3_enabled"] = True
        else:
            role, feedback = args.role, args.feedback
            if role not in state["sessions"]:
                parser.error(f"No {role} session to resume")
        ci = state.get("ci")
        if ci:
            try:
                bug_records.begin(run, ci, recheck=True)
                state["checks"] = {}
                save(run, state)
            except (OSError, ValueError, sqlite3.Error) as error:
                parser.error(str(error))
    if jar := os.getenv("TLA2TOOLS"):
        state["tla2tools"] = str(Path(jar).resolve())
    if state.get("round3_enabled") and not Path(state.get("tla2tools") or "").is_file():
        parser.error("The TLC review requires TLA2TOOLS pointing to a local jar")
    try:
        if args.action != "check":
            state["checks"] = {}
            state.pop("round3", None)
            if role == "model":
                edit(run, state, "model", feedback)
                target = run / "properties/spec"
                if target.exists():
                    target.rename(run / f"previous-spec-{len(state['turns']):02}")
                copy_suite(run / "model/spec", target)
                if "actions" in state["config"]:
                    test_actions(run, state)
                feedback = (
                    "The behavior model was revised. Review the fresh copy and reapply all justified property edits."
                )
            if "properties" in state["config"]:
                edit(run, state, "properties", feedback)
        review = check_candidate(run, state) if state.get("round3_enabled") else False
        if "bugs" in state["config"]:
            report = find_bugs(run, state)
            if not ci:
                review |= (run / "bugs.md").read_text().splitlines()[0].strip("#* ") != "NO BUGS"
        state["status"] = "validating"
        save(run, state)
        validate(run, state)
        if ci:
            failed = {name for name, status in state["checks"].items() if status == "failed"}
            optional = failed.intersection(state["config"]["checks"])
            result = bug_records.publish(
                run,
                ci,
                report,
                review=review,
                incomplete=bool(failed - optional),
                tlc_incomplete=state.get("round3", {}).get("incomplete", False),
                failed_checks=sorted(optional),
            )
            state["reports"]["bugs"] = "bugs.md"
            review |= result["verdict"] != "PASS"
        review |= "failed" in state["checks"].values()
        state["status"] = "needs_review" if review else "completed"
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        state["status"] = "failed"
        raise SystemExit(f"{error} (see {run})") from error
    finally:
        save(run, state)
    if not state["checks"] and not state.get("round3_enabled"):
        print("No validation checks configured")
    for reason in state.get("round3", {}).get("review", []):
        print("Review required:", reason)
    print(state["status"], run / "properties/spec")
    return 2 if state["status"] == "needs_review" else 0


if __name__ == "__main__":
    raise SystemExit(main())
