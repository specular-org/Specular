"""Keep a TLA+ model true for changing code and find the bugs that a change brings in. See README.md."""

import argparse
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from pathlib import Path

import bug_records
import cost  # Also makes the specular package importable.
import evidence
import known_bugs

from specular.ci_cleanup import clean_step

HERE = Path(__file__).resolve().parent
ADAPTER = HERE.parents[2] / "scripts/launch/adapters/claude-code.sh"
KINDS = {"steps": "S", "promises": "P", "components": "C", "outside": "O", "risks": "R"}
READERS = {
    "model": {"steps": ["kind", "what", "settle"]},
    "guarantees": {
        "promises": ["what", "checked_by", "settle"],
        "components": ["what", "settle"],
    },
    "risks": {"outside": ["code", "sees", "settle"], "risks": ["what", "settle"]},
}
ASKED = ("behavior", "promise", "risk", "component")
VERDICTS = ("true", "false", "sometimes", "open")
AGENTS = ("claude-code", "codex")
SETTINGS = ("agent", "model", "effort", "claude_alias")
POLL_SECONDS = 5
BUILD = ("target", "states", ".git", ".gradle", "node_modules")  # not worth a copy
LOCK = threading.Lock()


class Stopped(Exception):
    """The run ends while another session works."""


def load(path):
    return json.loads(path.read_text()) if path.exists() else {}


def save(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def say(*words):
    with LOCK:
        print(*words, flush=True)


@contextmanager
def locked(path):
    """Hold a file of the run. An agent that has it as input holds it too, also after this runner is killed."""
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"The run or its agent is still working, see {path}") from None
        stream.seek(0)
        yield stream


def prompt(name, **parts):
    text = (HERE / "prompts" / f"{name}.md").read_text().strip()
    text = text.replace("{RATIONALE}", (HERE / "prompts" / "rationale.md").read_text().strip())
    for key, value in parts.items():
        text = text.replace("{" + key + "}", value)
    return text


def last_json(text, keys):
    """The last JSON object of an answer that has all KEYS."""
    for match in reversed(list(re.finditer(r"\{", text))):
        try:
            value = json.JSONDecoder().raw_decode(text[match.start() :])[0]
        except ValueError:
            continue
        if isinstance(value, dict) and set(keys) <= set(value):
            return value
    raise ValueError(f"The answer has no JSON object with {', '.join(keys)}")


# ---- one session


class Agent:
    """Runs the turns of all sessions, and keeps what they cost in the state of the run."""

    def __init__(self, run, state, tools):
        self.run, self.state, self.tools = run, state, tools
        self.lock = threading.Lock()
        self.working = {}  # the processes of the turns that are under way
        self.spending = {}  # what these turns cost so far, if the agent tells
        self.stopped = False

    def save(self, **changes):
        with self.lock:
            self.state.update(changes)
            self.state["cost"] = cost.total(self.state)
            save(self.run / "run.json", self.state)

    def turn(self, folder, text, reading):
        """Send TEXT to the session of FOLDER. An interrupted turn goes on in the same session."""
        kept = load(folder / "session.json")
        session = kept.get("id")
        message = "Continue the task from where you stopped." if session and kept.get("sent") == text else text
        with self.lock:
            if self.stopped:
                raise Stopped
            cost.enforce(self.state, self.spending.values())
            turn = f"{len(self.state['turns']) + 1:02}-{folder.name}"
            self.state["turns"].append(turn)
            cost.begin(self.state, turn, session)
        self.save()
        save(folder / "session.json", {"id": session, "sent": text, "turn": turn})
        (folder / f"{turn}.prompt.md").write_text(message + "\n")
        send = self.claude if self.state["agent"] == "claude-code" else self.codex
        try:
            with cost.record(folder, self.state, turn, session):
                answer = send(folder, turn, session, reading)
        finally:
            with self.lock:
                self.spending.pop(turn, None)
            self.save()
        session = session or self.started(folder, turn)
        if not session or not answer:
            raise RuntimeError(f"{turn} ended without an answer, see {folder}")
        save(folder / "session.json", {"id": session, "sent": None})
        return answer

    def claude(self, folder, turn, session, reading):
        """A turn through the adapter that all of Specular uses."""
        # A shell also for reading: it needs half as many calls, and the prompt says what not to do.
        tools = ["Read", "Grep", "Glob", "Bash"] + ([] if reading else ["Edit", "Write"])
        command = [
            str(ADAPTER),
            f"--prompt-file={folder / f'{turn}.prompt.md'}",
            f"--log={folder / f'{turn}.log'}",
            f"--resume-state={folder / f'{folder.name}.resume.json'}",
            f"--tools={','.join(tools)}",
            f"--effort={self.state['effort']}",
            # Pass this even when it is empty: without the flag, the adapter reads CLAUDE_MODEL.
            f"--model={self.state['model'] or ''}",
            f"--claude-alias={self.state['claude_alias']}",
        ]
        # No --max-budget: Claude Code tells the LLM what is left, and the LLM then skips checks.
        # Builds and TLC can take longer than the limit for a command in the foreground.
        env = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0", **os.environ}
        self.work(command, folder, turn, session, env={**env, "SPECULAR_ACTIVITY_LOG": str(folder / f"{turn}.jsonl")})
        answer = folder / f"{turn}.last-message.txt"
        return answer.read_text().strip() if answer.is_file() else ""

    def codex(self, folder, turn, session, reading):
        command = ["codex", "exec", "--json", "--skip-git-repo-check", "--ignore-user-config"]
        command += ["--sandbox", "read-only" if reading else "workspace-write", "-c", 'approval_policy="never"']
        command += ["-c", "sandbox_workspace_write.network_access=true"]
        command += ["--model", self.state["model"]] if self.state["model"] else []
        if self.state["effort"] != "default":
            command += ["-c", "model_reasoning_effort=" + json.dumps(self.state["effort"])]
        command += ["resume", session] if session else []
        log, answer, done = folder / f"{turn}.jsonl", "", False
        with log.open("w") as stream:
            self.work([*command, "-"], folder, turn, session, stdout=stream)
        for event in cost.events(log):
            if event.get("type") == "item.completed" and event["item"]["type"] == "agent_message":
                answer = event["item"]["text"].strip()
            done = done or event.get("type") == "turn.completed"
        return answer if done else ""

    def work(self, command, folder, turn, session, **options):
        """Run the agent until its turn is over. Stop it at the cost limit, if the agent tells what it has spent."""
        with locked(folder / f"{turn}.prompt.md") as prompt:
            # Specular CI passes its lock down. The adapter checks it.
            process = subprocess.Popen(command, cwd=folder / "work", stdin=prompt, close_fds=False, **options)
            self.working[turn] = process
            try:
                while process.poll() is None:
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=POLL_SECONDS)
                        break
                    self.watch(folder, turn, session)
            finally:
                end(process)
                del self.working[turn]
        if self.stopped:
            raise Stopped
        if process.returncode:
            raise RuntimeError(f"{turn} failed: {failure(folder, turn) or f'see {folder}'}")

    def watch(self, folder, turn, session):
        if self.state["agent"] != "codex" or cost.left(self.state) is None:
            return
        started = self.state["usage"][turn]["started"]
        try:
            usage = cost.codex_usage(folder / f"{turn}.jsonl", self.state["model"], session, started)
        except Exception:  # The turn goes on. Its cost is read again later.
            return
        with self.lock:
            self.spending[turn] = usage
            cost.enforce(self.state, self.spending.values())

    def stop(self):
        """End all turns that are under way, and begin no other."""
        self.stopped = True
        for process in [*self.working.values()]:
            process.terminate()

    def started(self, folder, turn):
        """The id of the session that TURN began."""
        if self.state["agent"] == "claude-code":
            return cost.load(folder / f"{folder.name}.resume.json").get("session_id")
        log = folder / f"{turn}.jsonl"
        events = cost.events(log) if log.is_file() else ()
        return next((event["thread_id"] for event in events if event.get("type") == "thread.started"), None)

    def goes_on(self, folder):
        """Whether the session of FOLDER can go on. Finds its id and its cost if the runner was killed."""
        kept = load(folder / "session.json")
        if turn := kept.get("turn"):
            with locked(folder / f"{turn}.prompt.md"):
                pass
            cost.recover(folder, self.state, turn, kept["id"])
            self.save()
            kept = {"id": kept["id"] or self.started(folder, turn), "sent": kept["sent"]}
            save(folder / "session.json", kept)
        return bool(kept.get("id")) and cost.session_saved(self.state, kept["id"])


def end(process):
    """Give a process that still runs time to save what it has."""
    if process.poll() is None:
        process.terminate()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)
        process.kill()
        process.wait()


def failure(folder, turn):
    """The reason that Codex gave for a failed turn."""
    log = folder / f"{turn}.jsonl"
    for event in cost.events(log) if log.is_file() else ():
        if event.get("type") == "turn.failed":
            return (event.get("error") or {}).get("message")
    return None


def session(agent, folder, text, setup, want, reading=False):
    """Run one session in FOLDER/work, once. WANT(work, answer) returns its result or raises what is missing."""
    result = folder / "result.json"
    if result.exists():
        return load(result)
    work = folder / "work"
    if not agent.goes_on(folder):
        for name in ("session.json", f"{folder.name}.resume.json"):
            (folder / name).unlink(missing_ok=True)
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        setup(work)
    say("start", folder.name)
    report = answer = agent.turn(folder, text, reading)
    for more in (True, True, False):
        try:
            value = want(work, answer)
            break
        except (OSError, ValueError, KeyError, TypeError) as error:
            if not more:
                raise RuntimeError(f"No usable result in {folder}: {error}") from error
            say("again", folder.name)
            answer = agent.turn(folder, f"Not finished: {error}", reading)
    (folder / "report.md").write_text((answer if reading else report).strip() + "\n")
    save(result, value)
    if agent.state["action"] == "update" and "ci" in agent.state:
        try:
            clean_step(work, Path(agent.state["case"]), keep_copies=True)
        except OSError as error:
            say(f"Could not remove large files of {folder.name}: {error}")
    say("done", folder.name)
    return value


# ---- workspaces


def copy_suite(source, target):
    ignored = shutil.ignore_patterns("states", "*_TTrace_*", ".*")
    shutil.copytree(source, target, ignore=ignored)


def workspace(case, spec, change=True, promises=False):
    """PROMISES: also show what the properties promise, if that was written down."""

    def setup(work):
        if change:
            shutil.copytree(case / "old-source", work / "old-source", symlinks=True)
            shutil.copyfile(case / "update.patch", work / "update.patch")
        shutil.copytree(case / "new-source", work / "new-source", symlinks=True)
        shutil.copyfile(case / "model-scope.md", work / "model-scope.md")
        copy_suite(spec, work / "spec")
        (work / "work").mkdir()
        if promises and (case / "evidence/index.json").exists():
            (work / "promises.md").write_text(evidence.overview(case / "evidence"))

    return setup


def parsed(agent, spec):
    """Raise the SANY errors of the modules in SPEC."""
    path = os.pathsep.join(str(jar) for jar in agent.tools)
    errors = []
    for module in sorted(spec.glob("*.tla")):
        command = ["java", "-cp", path, "tla2sany.SANY", module.name]
        out = subprocess.run(command, cwd=spec, capture_output=True, text=True)
        if out.returncode or "*** Errors:" in out.stdout or "Semantic errors" in out.stdout:
            errors.append(f"{module.name} does not parse:\n{out.stdout[-2000:]}")
    if errors:
        raise ValueError("\n\n".join(errors))


def tools_text(agent):
    path = os.pathsep.join(str(jar) for jar in agent.tools)
    return prompt("tools", TLC=f"java -XX:+UseParallelGC -Xmx4G -cp {path} tlc2.TLC")


def answered(work, name, key, ids, field, allowed):
    """The entries of work/work/NAME, with one of ALLOWED under FIELD for each of IDS."""
    entries = json.loads((work / "work" / name).read_text())[key]
    bad = [e.get("id") for e in entries if e.get(field) not in allowed]
    missing = sorted(set(ids) - {e.get("id") for e in entries})
    if bad or missing:
        raise ValueError(f"work/{name}: entries without a usable {field}: {bad}, missing ids: {missing}")
    return entries


def reporting(ci):
    """How the last session of a run reports bugs: as text, or for the bug record that the PR workflow uses as well."""
    origin = prompt("origin")
    if not ci:
        return "\n\n".join([origin, prompt("report")])
    return "\n\n".join([origin, prompt("records"), prompt("ci-bugs")])


def reported(ci):
    """Read the bugs from the latest answer that has them. Later turns can be about something else."""
    found = {}

    def read(answer):
        if not ci:
            return {}
        try:
            found["bugs"] = bug_records.parse(answer)
        except ValueError as error:
            if not found:
                problem = bug_records.explain(answer, error)
                raise ValueError(f"The answer is not the JSON object of the final report: {problem}") from error
        return found

    return read


def together(agent, jobs):
    """Run the jobs at the same time. All of them finish before the first error is raised."""
    with ThreadPoolExecutor(len(jobs)) as pool:
        running = [pool.submit(job) for job in jobs]
        try:
            wait(running)
        except KeyboardInterrupt:
            agent.stop()
            raise
    return [job.result() for job in running]


# ---- the evidence


def take_target(case, work):
    """The target branch without this change, if it has changes that were not checked."""
    if (case / "main-source").exists():
        shutil.copytree(case / "main-source", work / "main-source", symlinks=True)


def take_evidence(case, work):
    """Put the evidence into WORK, or an empty one."""
    if (case / "evidence").exists():
        shutil.copytree(case / "evidence", work / "evidence")
    else:
        (work / "evidence").mkdir()
        save(work / "evidence/index.json", {"evidence": []})


def kept(work, entries, asked):
    """Raise the promises of the list, ASKED, that no promise of the store stands for. A run shows them for today only."""
    known = {entry["id"] for entry in evidence.promises(work / "evidence")}
    if lost := [e["id"] for e in entries if e["id"] in asked and not set(e.get("kept_as") or ()) & known]:
        raise ValueError(
            f"work/entries.json: {', '.join(lost)}: `kept_as` names no promise of evidence/promises.json. "
            "Add the promise with its property, or with the reason why it is out of scope."
        )


def usable(agent, work, check=True):
    """Raise what is missing in the evidence, and with CHECK also the properties that TLC does not confirm."""
    store, spec = work / "evidence", work / "spec"
    if wrong := evidence.problems(store, spec):
        raise ValueError("evidence/: " + "; ".join(wrong))
    result = evidence.check(store, spec, agent.tools) if check else {}
    if wrong := [f"{name}: {why}" for name, why in result.items() if why]:
        text = "\n".join(wrong)
        raise ValueError(f"a script cannot confirm this evidence. Repair or remove the entries:\n{text}")
    return result


# ---- a change


def needs_attention(agent, case, run):
    def want(work, answer):
        value = last_json(answer, ASKED)
        if not all(value[name] in ("yes", "no") for name in ASKED):
            raise ValueError("Answer every question with yes or no")
        return value

    value = session(agent, run / "screen", prompt("screen"), workspace(case, case / "spec"), want, reading=True)
    return any(value[name] == "yes" for name in ASKED)


def make_list(agent, case, run):
    """Three readers, one for each party that relies on the changed code. Returns the entries with ids."""

    def read(name, kinds):
        form = json.dumps({kind: [{field: "..." for field in fields}] for kind, fields in kinds.items()})
        text = prompt("list", PART=prompt(f"list-{name}"), FORMAT=form)
        want = lambda work, answer: last_json(answer, kinds)  # noqa: E731
        place = workspace(case, case / "spec", promises=True)
        return session(agent, run / f"list-{name}", text, place, want, reading=True)

    found = {}
    for value in together(agent, [lambda n=n, k=k: read(n, k) for n, k in READERS.items()]):
        found.update(value)
    entries = []
    for kind, letter in KINDS.items():
        for i, entry in enumerate(found.get(kind, []), 1):
            step = {"step": entry["kind"]} if "kind" in entry else {}
            rest = {k: v for k, v in entry.items() if k != "kind"}
            entries.append({"id": f"{letter}{i}", "kind": kind, **step, **rest})
    save(run / "list.json", {"entries": entries})
    return entries


def update(agent, case, run, ci=None):
    if not needs_attention(agent, case, run):
        short_update(agent, case, run, ci)
        return
    entries, bugs = make_list(agent, case, run), reported(ci)

    def setup(work):
        workspace(case, case / "spec", promises=True)(work)
        take_target(case, work)
        copy_suite(case / "spec", work / "old-spec")
        save(work / "list.json", {"entries": entries})
        take_evidence(case, work)
        if ci:
            (work / "known.md").write_text(known_bugs.listed(ci))

    def want(work, answer):
        found = bugs(answer)
        parsed(agent, work / "spec")
        ids = [entry["id"] for entry in entries]
        settled = answered(work, "entries.json", "entries", ids, "status", ("settled", "open"))
        kept(work, settled, [entry["id"] for entry in entries if entry["kind"] == "promises"])
        return {**found, "entries": settled, "evidence": usable(agent, work)}

    text = [prompt("update", STORE=prompt("store")), prompt("place-update"), tools_text(agent), reporting(ci)]
    result = session(agent, run / "update", "\n\n".join(text), setup, want)
    left = [entry for entry in result["entries"] if entry["status"] == "open"]
    finish(agent, run, run / "update", left, ci, result)


def short_update(agent, case, run, ci):
    """The change needs no list. One session looks at it and keeps the model up to date."""
    bugs = reported(ci)

    def setup(work):
        workspace(case, case / "spec", promises=True)(work)
        take_target(case, work)
        copy_suite(case / "spec", work / "old-spec")
        take_evidence(case, work)
        if ci:
            (work / "known.md").write_text(known_bugs.listed(ci))

    def want(work, answer):
        found = bugs(answer)
        parsed(agent, work / "spec")
        # there may be no evidence yet, and a small change is no reason to begin with it
        began = (case / "evidence/promises.json").exists()
        return {**found, "evidence": usable(agent, work, check=False) if began else {}}

    text = "\n\n".join([prompt("update-simple"), prompt("place-update"), tools_text(agent), reporting(ci)])
    finish(agent, run, run / "update", [], ci, session(agent, run / "update", text, setup, want))


# ---- the audit


def actions(spec):
    """The actions that Next reaches, in its order: names of operators, or the names that one operator gets as text."""
    text = re.sub(r"(?s)\(\*.*?\*\)|\\\*[^\n]*", "", (spec / "base.tla").read_text())
    pattern = r"(?ms)^(\w+)(?:\([^\n]*?\))? *==(.*?)(?=^\w+(?:\([^\n]*?\))? *==|^====|\Z)"
    bodies = {name: body for name, body in re.findall(pattern, text)}
    words = {name: [w for w in re.findall(r"\w+", body) if w in bodies] for name, body in bodies.items()}
    steps = {name for name, body in bodies.items() if re.search(r"\w'|\bUNCHANGED\b", body)}
    while more := {name for name, used in words.items() if name not in steps and steps & set(used)}:
        steps |= more

    def reached(name, above):
        found = []
        for part in bodies[name].split("\\/"):
            called = [word for word in re.findall(r"\w+", part) if word in steps and word not in above]
            for word in dict.fromkeys(called):
                title = re.search(rf'\b{word}\(\s*"(\w+)"', part)
                direct = re.search(r"\w'|\bUNCHANGED\b", bodies[word])
                nested = not title and not direct and "\\/" in bodies[word]
                found += reached(word, {*above, word}) if nested else [title[1] if title else word]
        return found

    return list(dict.fromkeys(reached("Next", {"Next"}))) if "Next" in steps else []


def shares(spec, parts=None):
    """What each session of an audit takes: some actions of the model, about 500 lines of it if PARTS is not given."""
    names = actions(spec)
    parts = parts or max(1, round(len((spec / "base.tla").read_text().splitlines()) / 500))
    if len(names) < parts:
        return [f"part {i} of {parts} of the actions that Next reaches, in its order" for i in range(1, parts + 1)]
    ends = [round(i * len(names) / parts) for i in range(parts + 1)]
    return [", ".join(names[start:end]) for start, end in zip(ends[:-1], ends[1:], strict=True)]


def audit(agent, case, run, parts, ci=None):
    spec, groups, bugs = case / "spec", shares(case / "spec", parts), reported(ci)

    def part(number, group):
        def notes(work, answer):
            fields = {"id", "operators", "what", "because", "held_by", "differs"}
            found = last_json(answer, ["notes"])["notes"]
            bad = [note.get("id") for note in found if not fields <= set(note)]
            if bad or not found:
                raise ValueError(f"Notes with missing fields: {bad}")
            return {"claims": [{**note, "id": f"{number}.{note['id']}"} for note in found]}

        text = prompt("audit-read", ACTIONS=group)
        place = workspace(case, spec, change=False)
        claims = session(agent, run / f"read-{number}", text, place, notes, reading=True)["claims"]

        def setup(work):
            workspace(case, spec, change=False)(work)
            save(work / "claims.json", {"claims": claims})

        def verdicts(work, answer):
            ids = [claim["id"] for claim in claims]
            return {"claims": answered(work, "claims.json", "claims", ids, "verdict", VERDICTS)}

        text = "\n\n".join([prompt("audit-settle"), prompt("place-settle"), tools_text(agent)])
        settled = session(agent, run / f"settle-{number}", text, setup, verdicts)["claims"]
        said = {claim["id"]: claim for claim in claims}
        for verdict in settled:
            claim = said.get(verdict["id"])
            if claim:
                verdict["operators"], verdict["claim"] = claim["operators"], claim["what"]
            else:
                verdict["id"] = f"{number}.{verdict['id']}"
        return settled

    settled = sum(together(agent, [lambda i=i, g=g: part(i, g) for i, g in enumerate(groups, 1)]), [])
    save(run / "verdicts.json", {"claims": settled})

    def setup(work):
        workspace(case, spec, change=False)(work)
        save(work / "verdicts.json", {"claims": settled})
        for number in range(1, len(groups) + 1):
            done = run / f"settle-{number}"
            skip = shutil.ignore_patterns(*BUILD)
            shutil.copytree(done / "work/work", work / f"evidence/{number}", ignore=skip, symlinks=True)
            shutil.copyfile(done / "report.md", work / f"evidence/{number}/report.md")
        if ci:
            (work / "known.md").write_text(known_bugs.listed(ci))

    def want(work, answer):
        found = bugs(answer)
        parsed(agent, work / "spec")
        ids = [claim["id"] for claim in settled if claim.get("matters")]
        allowed = ("repaired", "note", "refuted", "open")
        return {"claims": answered(work, "verdicts.json", "claims", ids, "status", allowed), **found}

    task = [prompt("audit-repair"), prompt("place-repair"), tools_text(agent)]
    task += [prompt("audit-records"), reporting(ci)] if ci else []
    result = session(agent, run / "repair", "\n\n".join(task), setup, want)
    keep_evidence(agent, case, run)
    left = [claim for claim in result["claims"] if claim["status"] == "open"]
    finish(agent, run, run / "repair", left, ci, result)


def keep_evidence(agent, case, run):
    """Write down what an audited model promises, for a script to check at every later change. Adds missing properties."""

    def setup(work):
        workspace(case, run / "repair/work/spec", change=False)(work)
        shutil.copyfile(run / "verdicts.json", work / "verdicts.json")
        skip = shutil.ignore_patterns(*BUILD)
        for folder in sorted(run.glob("settle-*")):
            shutil.copytree(folder / "work/work", work / "files" / folder.name, ignore=skip, symlinks=True)
        take_evidence(case, work)

    def want(work, answer):
        parsed(agent, work / "spec")
        return {"evidence": usable(agent, work)}

    text = [prompt("audit-keep", STORE=prompt("store")), prompt("place-settle"), tools_text(agent)]
    session(agent, run / "keep", "\n\n".join(text), setup, want)


def finish(agent, run, last, left, ci, result):
    """Put the results of a run where the next one and a reader look for them."""
    if (run / "spec").exists():
        shutil.rmtree(run / "spec")
    kept_spec = run / "keep/work/spec"  # an audit adds properties after its repair
    copy_suite(kept_spec if kept_spec.exists() else last / "work/spec", run / "spec")
    store = next((p for p in (last / "work/evidence", run / "keep/work/evidence") if (p / "index.json").exists()), None)
    if store:
        shutil.rmtree(run / "evidence", ignore_errors=True)
        shutil.copytree(store, run / "evidence")
    save(run / "open.json", {"entries": left})
    if ci:
        close(agent, bug_records.publish(run, ci, result["bugs"], review=bool(left)))
    else:
        shutil.copyfile(last / "report.md", run / "report.md")
        agent.save(status="completed")


# ---- the bug record


def close(agent, result):
    """End a run whose bugs are on record."""
    known_bugs.mark(agent.run)
    started = agent.state["usage"][agent.state["turns"][-1]]["started"]
    noted = agent.state.setdefault("bugs", {})  # Later checks replace ci-bugs.json. stats.py reads this.
    for bug in result["bugs"]:
        entry = noted.setdefault(bug["id"], {"reported": started, "reported_before": bug["reported_before"]})
        if "test" in bug:
            entry.setdefault("reproduced", started)
    agent.save(status="completed" if result["verdict"] == "PASS" else "needs_review")


def open_record(case, run, ci):
    """Begin the check in the bug record, with the findings of the starting model if the record is empty."""
    if known_bugs.is_empty(ci):
        count = known_bugs.start(Path(ci["directory"]), ci["pr_base"] or ci["base"], case / "spec")
        say(f"Put {count} findings of the starting model on record")
    bug_records.begin(run, ci)


def ignore(run, state, args):
    """Dismiss a finding of a finished run, without an agent."""
    if "ci" not in state or state["status"] not in ("completed", "needs_review"):
        raise ValueError("Expected a finished run with a bug record")
    if args.attempt is not None and state["ci"].get("attempt") != args.attempt:
        raise ValueError("The check has changed. Review the latest result before ignoring a finding.")
    retry = bool(args.attempt)
    result = bug_records.ignore(run, state["ci"], args.bug_id, args.actor, args.reason, retry=retry)
    known_bugs.mark(run)
    if result["verdict"] == "PASS":
        state["status"] = "completed"
    if noted := state.get("bugs", {}).get(args.bug_id):
        noted.setdefault("ignored", time.time())
    save(run / "run.json", state)
    print(result["verdict"], run / "ci-bugs.json")
    return 0 if result["verdict"] == "PASS" else 2


# ---- the commands


def dollars(text):
    if text == "none":
        return None
    value = float(text)
    if not 0.01 <= value < math.inf:
        raise ValueError
    return value


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name, words in (("audit", "check a model against its code once"), ("update", "follow one code change")):
        command = commands.add_parser(name, help=words)
        command.add_argument("case", type=Path)
        command.add_argument("run", type=Path)
        command.add_argument("--agent", choices=AGENTS, help="default: claude-code")
        command.add_argument("--model", help="LLM for all sessions")
        command.add_argument("--effort", help="reasoning effort for all sessions, default: medium")
        command.add_argument("--claude-alias", help="use the Claude Code configuration in ~/.NAME, default: claude")
        command.add_argument("--ci-dir", type=Path, help="bug record of one target branch, shared by all its runs")
        command.add_argument("--revision", help="revision in new-source/, needed for the bug record")
        if name == "audit":
            command.add_argument(
                "--parts", type=int, help="sessions that share the actions, default: one per 500 lines"
            )
        else:
            command.add_argument("--base", help="revision in old-source/, needed for the bug record")
            command.add_argument("--pr", type=int, help="PR number, left out for a change of the target branch")
            command.add_argument("--pr-base", help="revision of the target branch that the PR is compared with")
    command = commands.add_parser("resume", help="go on with a run that stopped")
    command.add_argument("run", type=Path)
    for command in commands.choices.values():
        command.add_argument(
            "--cost-limit",
            type=dollars,
            default=argparse.SUPPRESS,
            metavar="USD",
            help="stop when the whole run has cost this much, at least 0.01, or none for no limit",
        )
    command = commands.add_parser("ignore", help="dismiss a finding of a finished run")
    command.add_argument("run", type=Path)
    command.add_argument("bug_id")
    command.add_argument("--actor", required=True, help="developer, verified by the caller")
    command.add_argument("--reason", required=True)
    command.add_argument("--attempt", help="refuse if the run has been checked again since this attempt")
    merge = commands.add_parser("record-merge", help="record a verified merge of a PR")
    merge.add_argument("--base", required=True, help="target branch right before the merge, or the checked PR base")
    merge.add_argument("--revision", required=True, help="merged revision")
    merge.add_argument("--pr-revision", help="checked PR revision if it is not the merged one")
    last = commands.add_parser("last-complete-check", help="print the PR check that record-merge records")
    for command in (merge, last):
        command.add_argument("--ci-dir", type=Path, required=True)
        command.add_argument("--pr", type=int, required=True)
    return parser, parser.parse_args(argv)


def tools():
    jars = [Path(os.getenv(name, "")).resolve() for name in ("TLA2TOOLS", "TLC_COMMUNITY_MODULES") if os.getenv(name)]
    if not os.getenv("TLA2TOOLS") or not all(jar.is_file() for jar in jars):
        raise ValueError(
            "TLA2TOOLS has to name tla2tools.jar, TLC_COMMUNITY_MODULES the community modules if they are used"
        )
    return jars


def check_case(args, case, run):
    """Raise what is missing before anything is written."""
    needed = ["new-source", "spec/base.tla", "model-scope.md"]
    if args.action == "update":
        needed += ["old-source", "update.patch"]
        # main has changes that were not checked, and a bug of theirs must not be blamed on the PR
        needed += ["main-source"] if args.pr_base not in (None, args.base) else []
    if missing := [name for name in needed if not (case / name).exists()]:
        raise ValueError(f"Missing in {case}: {', '.join(missing)}")
    if run.is_relative_to(case):
        raise ValueError("Choose an output directory outside the case")


def started(args, case, run):
    """The state of a new run, or of the run that this command began earlier."""
    if args.action == "audit":
        ci = bug_records.context(args.ci_dir, args.ci_dir and args.revision, args.revision, None, None)
    else:
        ci = bug_records.context(args.ci_dir, args.base, args.revision, args.pr, args.pr_base)
    if ci and any(Path(ci["directory"]).is_relative_to(root) for root in (case, run)):
        raise ValueError("Keep --ci-dir outside the case and run directories")
    given = {name: value for name in SETTINGS if (value := getattr(args, name)) is not None}
    if state := load(run / "run.json"):
        if (state["action"], state["case"]) != (args.action, str(case)):
            raise ValueError(f"{run} belongs to another run")
        before = {name: value for name, value in state.get("ci", {}).items() if name not in ("attempt", "check")}
        if before != (ci or {}):
            raise ValueError("The run was started with another bug record or revision")
        if changed := [name for name, value in given.items() if value != state[name]]:
            raise ValueError(f"The run was started with another {', '.join(changed)}")
        return state
    state = {"action": args.action, "case": str(case), "agent": "claude-code", "model": None, "effort": "medium"}
    state |= {"claude_alias": None, **given, "parts": getattr(args, "parts", None)}
    if state["agent"] == "claude-code":
        # Settle these once, as the adapter would.
        state["model"] = state["model"] or os.getenv("CLAUDE_MODEL") or None
        state["claude_alias"] = state["claude_alias"] or os.getenv("CLAUDE_ALIAS") or "claude"
    elif state["claude_alias"]:
        raise ValueError("--claude-alias is for Claude Code")
    state.update(turns=[], usage={}, status="running")
    if ci:
        open_record(case, run, ci)
        state["ci"] = ci
    return state


def main(argv=None):
    parser, args = arguments(argv)
    try:
        if args.action == "last-complete-check":
            # src/specular/update_workflow.py last_complete_check reads this line; null when the PR has none.
            print(json.dumps(bug_records.last_complete_check(args.ci_dir, args.pr)))
            return 0
        if args.action == "record-merge":
            reusable = bug_records.record_merge(
                args.ci_dir, args.pr, args.base, args.revision, pr_revision=args.pr_revision
            )
            # src/specular/update_workflow.py record_merge reads this line.
            print("reusable" if reusable else "check the merged code")
            return 0
        run = args.run.resolve()
        if args.action in ("audit", "update"):
            case = args.case.resolve()
            check_case(args, case, run)
            jars = tools()
            run.mkdir(parents=True, exist_ok=True)
        elif not (run / "run.json").is_file():
            raise ValueError(f"No started run in {run}")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))
    try:
        with locked(run / "run.lock"):
            try:
                if args.action == "ignore":
                    return ignore(run, load(run / "run.json"), args)
                if args.action == "resume":
                    state, jars = load(run / "run.json"), tools()
                else:
                    state = started(args, case, run)
                if "cost_limit" in args:
                    state["cost_limit_usd"] = args.cost_limit
                agent = Agent(run, state, jars)
                agent.save()
                # The record is complete if only the last step of the run was cut off.
                recorded = bug_records.resume(run, state["ci"]) if "ci" in state else None
            except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                parser.error(str(error))
            return execute(agent, recorded)
    except RuntimeError as error:  # The run is locked.
        parser.error(str(error))


def execute(agent, recorded):
    run, state = agent.run, agent.state
    case, ci = Path(state["case"]), state.get("ci")
    try:
        if recorded:
            close(agent, recorded)
        else:
            agent.save(status="running")
            audit(agent, case, run, state["parts"], ci) if state["action"] == "audit" else update(agent, case, run, ci)
    except cost.LimitReached as error:
        agent.save(status="incomplete")
        say(f"Incomplete run: {error}:\n{resume_command(run, '--cost-limit', error.limit)}")
        return 3
    except KeyboardInterrupt:
        agent.save(status="interrupted")
        say(f"\nInterrupted. Continue the run with:\n{resume_command(run)}")
        return 130
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
        agent.save(status="failed")
        raise SystemExit(f"{error}\nContinue the run with:\n{resume_command(run)}") from error
    finally:
        say(cost.describe(cost.total(state)))
    say(f"Report: {run / ('bugs.md' if ci else 'report.md')}\nModel: {run / 'spec'}")
    say(f"Open entries: {len(load(run / 'open.json').get('entries', []))}")
    return 2 if state["status"] == "needs_review" else 0


def resume_command(run, *options):
    return shlex.join(["python3", str(HERE / "run.py"), "resume", str(run), *options])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit("Interrupted") from None
