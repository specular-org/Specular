"""Record the final CI bug assessment independently of model publication."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

ORIGINS = ("INTRODUCED", "NEWLY_EXPOSED", "PRE_EXISTING", "UNKNOWN")


def context(directory, base, revision, pr, pr_base):
    if all(value is None for value in (directory, base, revision, pr, pr_base)):
        return None
    if not directory or not base or not revision:
        raise ValueError("CI requires --ci-dir, --base and --revision")
    if (pr is None) != (pr_base is None) or (pr is not None and (pr < 1 or not pr_base)):
        raise ValueError("Provide both a positive --pr and its --pr-base")
    return {"directory": str(directory.resolve()), "base": base, "revision": revision, "pr": pr, "pr_base": pr_base}


def _test(test, *, fixed=False):
    if not isinstance(test, dict) or set(test) != ({"name", "new"} if fixed else {"name", "old", "new"}):
        raise ValueError("Expected a test with explicit outcomes")
    if not isinstance(test["name"], str) or not test["name"].strip():
        raise ValueError("Expected the test name and input")
    if test["new"] not in (("pass", "absent") if fixed else ("reproduced",)):
        raise ValueError("Test result does not support the reported outcome")
    # A pre-existing bug can have a new trigger that passed on the old code.
    if not fixed and test["old"] not in ("pass", "absent", "reproduced", "unknown"):
        raise ValueError("Invalid test result for the old code")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated key in CI bug report")
    return result


def _compact_witness(data, name):
    """Only keep short observations. Invalid optional data must not reject a CI report."""
    if not isinstance(data, dict):
        return {}

    def comparable(event):
        return (
            isinstance(event, dict)
            and event.get("input", name) == name
            and all(k not in event or event[k] == data.get(k) for k in ("context", "trigger", "expected"))
        )

    # Some agents report symmetric before/after observations instead of a flat actual.
    if "after" in data:
        after = data["after"]
        if not comparable(after) or after.get("reached") is not True:
            return {}
        if "actual" in data and data["actual"] != after.get("actual"):
            return {}
        data["actual"] = after.get("actual")
    result = {
        k: data[k]
        for k in ("trigger", "context", "expected", "actual", "file", "symbol")
        if isinstance(data.get(k), str) and len(data[k]) <= 1024
    }
    before = data.get("before")
    if before in ("absent", "unavailable", "unknown"):
        result["before"] = before
    elif comparable(before):
        reached = before.get("reached")
        observation = {"reached": reached if isinstance(reached, bool) else None}
        if isinstance(before.get("actual"), str) and len(before["actual"]) <= 1024:
            observation["actual"] = before["actual"]
        result["before"] = observation
    try:
        json.dumps(result, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return {}
    return result


def parse(text, *, attribution=False):
    if fence := re.fullmatch(r"\s*```(?:json)?[ \t]*\r?\n(.*?)\r?\n```\s*", text, re.I | re.S):
        text = fence[1]
    report = json.loads(text, object_pairs_hook=_unique)
    if (
        not isinstance(report, dict)
        or not isinstance(report.get("bugs"), list)
        or report.keys() - {"bugs", "fixed", "notes"}
    ):
        raise ValueError("Expected a CI report with a bugs list")
    fixed = report.get("fixed", {})
    if not isinstance(fixed, dict) or not isinstance(report.get("notes", ""), str):
        raise ValueError("Invalid fixes or notes")
    # Validate individual fixes against prior evidence at publication time.
    seen = {}
    required = {"key", "title", "origin", "detail"}
    allowed = required | {"test", "match"}
    if attribution:
        allowed.add("witness")
    for bug in report["bugs"]:
        if not isinstance(bug, dict) or not required <= bug.keys() <= allowed:
            raise ValueError("Invalid CI bug fields")
        if "match" in bug and bug["match"] not in ("easier", "uncertain"):
            raise ValueError("Invalid prior bug comparison")
        if any(not isinstance(bug[k], str) or not bug[k].strip() for k in required):
            raise ValueError("CI bug fields must be nonempty strings")
        key = bug["key"]
        if not re.fullmatch(r"[a-z0-9_.:/-]{1,160}", key):
            raise ValueError("Expected a stable bug key")
        if bug["origin"] not in ORIGINS:
            raise ValueError("Unknown bug origin")
        if "test" in bug:
            _test(bug["test"])
        if attribution and "witness" in bug:
            witness = _compact_witness(bug.pop("witness"), bug.get("test", {}).get("name"))
            if "test" in bug and witness:
                bug["witness"] = witness
        names = seen.setdefault(key, set())
        name = bug.get("test", {}).get("name")
        if name in names or None in names or (name is None and names):
            raise ValueError("Repeated bug keys require distinct test inputs")
        names.add(name)
    for key, test in _fixes(report):
        if key not in seen:
            continue
        name = test.get("name") if isinstance(test, dict) else None
        if isinstance(name, str) and name in seen[key]:
            raise ValueError("Cannot report the same input as both fixed and failing")
    # Check for unrenderable Unicode after discarding unusable optional evidence.
    json.dumps(report, ensure_ascii=False).encode("utf-8")
    return report


def explain(text, error, *, attribution=False):
    """Name the problems inside the JSON too when text around it was rejected."""
    if not isinstance(error, json.JSONDecodeError):
        return str(error)
    problem = "Expected only JSON, without other text"
    try:
        parse(text[text.find("{") : text.rfind("}") + 1], attribution=attribution)
    except json.JSONDecodeError:
        return str(error)
    except ValueError as inner:
        return f"{problem}. {inner}"
    return problem


def _representative(rows):
    """Count one bug, but retain the evidence for each reproduced input."""

    def rank(row):
        test = row.get("test", {})
        # A new trigger does not make an already reproduced root cause new.
        return (row.get("effect") != "fail", not test, test.get("old") != "reproduced", test.get("name", ""))

    first, *others = sorted(rows, key=rank)
    extra = "".join(
        f" Also: {row['test']['name']} ({row['origin']}, old: {row['test']['old']}, new: reproduced). {row['detail']}"
        if "test" in row
        else f" {row['detail']}"
        for row in others
    )
    return dict(first, detail=first["detail"] + extra) if extra else first


def markdown(report):
    grouped = {}
    for bug in report["bugs"]:
        grouped.setdefault(bug.get("key") or bug["id"], []).append(bug)
    bugs = [_representative(rows) for rows in grouped.values()]
    lines = ["BUGS" if bugs else "NO BUGS"]
    if bugs:
        lines.append(" | ".join(f"{origin}: {sum(b['origin'] == origin for b in bugs)}" for origin in ORIGINS))
    for number, bug in enumerate(bugs, 1):
        evidence = ""
        if test := bug.get("test"):
            evidence = f" Test: {test['name']} (old: {test['old']}, new: {test['new']})."
        label = f" (`{bug['id']}`)" if "id" in bug else ""
        lines.append(f"{number}. **{bug['title']}** — `{bug['origin']}`{label}  \n   {bug['detail']}{evidence}")
    if report.get("notes"):
        lines.append(report["notes"])
    return "\n\n".join(lines) + "\n"


def _stage(folder, result, text):
    (folder / "bugs.md").write_text(text)
    (folder / "ci-bugs.json").write_text(json.dumps(result, indent=2) + "\n")


def _stage_report(folder, result, report):
    text = markdown({**report, "bugs": result["bugs"]})
    if result["verdict"] == "INCOMPLETE":
        text = "INCOMPLETE\n" + (text if result["bugs"] else "")
    for warning in result.get("warnings", []):
        text += f"\nWarning: {warning}\n"
    if report.get("ignored"):
        text += "\n## Ignored findings\n"
        for entry in report["ignored"]:
            note = f"Ignored {entry['id']} by {entry['actor']} at {entry['time']}: {entry['reason']}"
            text += "\n    " + "\n    ".join(note.splitlines()) + "\n"
    _stage(folder, result, text)


def _publish_files(folder, run):
    # The machine-readable verdict is the last file to become visible.
    for name in ("bugs.md", "ci-bugs.json"):
        (folder / name).replace(run / name)


def _version(ci):
    return {k: ci[k] for k in ("base", "revision", "pr", "pr_base")}


def _result(run, ci, verdict, bugs):
    return {
        "version": 1,
        "run_id": run.name,
        **_version(ci),
        "verdict": verdict,
        "bugs": bugs,
    }


@contextmanager
def starting(ci):
    """Acquire the journal before allocating a run or invalidating its previous result."""
    if not ci:
        yield None
        return
    with closing(_connect(ci)) as db, db:
        # A shared reader can block an IMMEDIATE transaction at commit, after
        # the previous verdict has already been replaced.
        db.execute("BEGIN EXCLUSIVE")
        _init(db)
        yield db


def _identity(run, ci):
    return {
        "path": str(run.resolve()),
        "attempt": ci.get("attempt"),
        **_version(ci),
    }


def begin(run, ci, *, db=None, recheck=False):
    # Even two attempts in the same directory on identical code are distinct.
    attempt = uuid4().hex
    transaction = starting(ci) if db is None else nullcontext(db)
    with transaction as db, TemporaryDirectory(dir=run) as folder:
        scope = f"last:{ci['pr']}"
        previous = _load(db, "last:None")
        latest = previous if ci["pr"] is None else _load(db, scope)
        if recheck:
            expected = _identity(run, ci)
            if "check" not in latest:
                # An interruption can leave this run's new attempt in the journal but not in run.json.
                expected.pop("attempt")
            if not expected.items() <= latest.items():
                target = "branch" if ci["pr"] is None else f"PR #{ci['pr']}"
                raise ValueError(f"Cannot check or repair an outdated {target} run. Use the latest {target} run.")
        identity = _identity(run, dict(ci, attempt=attempt))
        if ci["pr"]:
            identity["branch_attempt"] = previous.get("attempt")
            identity["branch_check"] = previous.get("check", 0)
            # A later push changes which decisions apply, not what this PR reported.
            for field in ("reviewed", "verified"):
                if latest.get(field):
                    identity[field] = latest[field]
        # A PR keeps its decisions across pushes and targets; the branch only for the same code.
        if latest.get("dismissed") and (ci["pr"] or _same_version(latest, ci, previous)):
            identity["dismissed"] = latest["dismissed"]
            if latest.get("dismissals"):
                identity["dismissals"] = latest["dismissals"]
        _store(db, scope, identity)
        _stage(Path(folder), _result(run, ci, "INCOMPLETE", []), "INCOMPLETE\n")
        _publish_files(Path(folder), run)
    ci["attempt"] = attempt
    ci.pop("check", None)


def _same_version(latest, ci, branch):
    if not _version(ci).items() <= latest.items():
        return False
    if not ci["pr"]:
        return True
    # Feedback changes a verdict, not the code already reviewed.
    return latest.get("branch_attempt") == branch.get("attempt")


def _bug_id(key):
    return "BUG-" + hashlib.sha256(key.encode()).hexdigest()[:16]


def current_inputs(run, ci):
    """Read this check's actual reproductions, not carried inputs or dismissed bugs."""
    path = Path(ci["directory"]) / "bugs.sqlite3"
    if path.is_symlink():
        raise ValueError("Unexpected symlink at bug database")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if _load(db, "history-format") != 2:
            raise ValueError("Incompatible CI history")
        current = _load(db, f"last:{ci['pr']}")
        if (
            not _identity(run, ci).items() <= current.items()
            or not ci.get("check")
            or ci["check"] != current.get("check")
        ):
            raise ValueError("Expected the latest finished check for this run")
        row = db.execute(
            "SELECT result, report FROM checks WHERE rowid=? AND run_id=?", (ci["check"], run.name)
        ).fetchone()
        result = json.loads(row[0]) if row else {}
        if result.get("version") != 1 or result != json.loads((run / "ci-bugs.json").read_text()):
            raise ValueError("Cannot use a stale CI result")
    visible = {b["id"] for b in result["bugs"]}
    return [
        dict(b, id=_bug_id(b["key"]))
        for b in json.loads(row[1])["bugs"]
        if "test" in b and _bug_id(b["key"]) in visible
    ]


def resume(run, ci):
    """Reject superseded attempts and recover files if publication stopped after the commit."""
    with starting(ci) as db:
        current = _load(db, f"last:{ci['pr']}")
        if not _identity(run, ci).items() <= current.items():
            raise ValueError("Cannot resume an outdated CI run")
        if "check" not in current:
            return None
        row = db.execute("SELECT result, report FROM checks WHERE rowid = ?", (current["check"],)).fetchone()
        result, report = map(json.loads, row)
        with TemporaryDirectory(dir=run) as folder:
            _stage_report(Path(folder), result, report)
            _publish_files(Path(folder), run)
        ci["check"] = current["check"]
        return result


def _finding(key, title, origin, detail, fail=False):
    fid = _bug_id(key)
    return {"id": fid, "title": title, "origin": origin, "effect": "fail" if fail else "warning", "detail": detail}


def _connect(ci):
    directory = Path(ci["directory"])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = directory / "bugs.sqlite3"
    if db.is_symlink():
        raise ValueError("Unexpected symlink at bug database")
    return sqlite3.connect(db)


def _load(db, scope):
    row = db.execute("SELECT records FROM snapshots WHERE scope = ?", (scope,)).fetchone()
    return json.loads(row[0]) if row else {}


def _store(db, scope, records):
    db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?)", (scope, json.dumps(records)))


def _rows(db, scope):
    """One row per (bug key, exact input); an empty input denotes inference."""
    evidence = _load(db, scope)
    for key, rows in evidence.items():
        # Older journals stored a single row directly under the bug key.
        if isinstance(rows.get("title"), str):
            evidence[key] = {rows.pop("trigger", ""): rows}
    return evidence


def _combine(*layers):
    """Keep each input, including inferences, until decisions have been applied."""
    result = {}
    for layer in layers:
        for key, rows in layer.items():
            result.setdefault(key, {}).update(rows)
    return result


def _merge(*layers):
    """A visible reproduction replaces an inference. A fix for some other input cannot."""
    result = _combine(*layers)
    for rows in result.values():
        if "" in rows and any(_open(rows)):
            rows.pop("")
    return result


def _open(rows):
    return {name: row for name, row in rows.items() if not row.get("fixed")}


def _hide_reviewed(evidence, dismissed):
    """Hide only the reviewed inputs, never a fix or another input for that key."""
    for key in dismissed.keys() & evidence.keys():
        rows = evidence[key]
        for name in dismissed[key]:
            if name in rows and not rows[name].get("fixed"):
                del rows[name]
        if not rows:
            del evidence[key]


def _unresolved(evidence):
    return {key: opened for key, rows in evidence.items() if (opened := _open(rows))}


def _findings(history, inferred, changed):
    """Expose one finding per stable ID, preferring a blocking reproduction."""
    bugs = []
    for key, rows in history.active.items():
        if opened := _open(rows):
            finding = _representative(opened.values())
            if key in inferred and finding["effect"] != "fail":
                # The new inference describes the bug, not a rerun of these inputs.
                detail = f"{inferred[key]['detail']} Earlier inputs: {', '.join(opened)}."
                finding = dict(inferred[key], detail=detail)
            reported = key in history.known and key not in changed and finding["effect"] != "fail"
            public = dict(finding, reported_before=reported)
            public.pop("observed", None)
            bugs.append(public)
    return sorted(bugs, key=lambda row: row["effect"] != "fail")


def _init(db):
    db.execute("CREATE TABLE IF NOT EXISTS snapshots (scope TEXT PRIMARY KEY, records TEXT)")
    # Old PR checks wrote directly to branch snapshots. Their provenance cannot be recovered.
    version = _load(db, "history-format")
    if not version and not db.execute("SELECT 1 FROM snapshots LIMIT 1").fetchone():
        _store(db, "history-format", 2)
    elif version != 2:
        raise ValueError("This prototype journal is incompatible. Keep it for reference and rebuild the CI baseline.")


def _checked(db, source):
    # An empty checked snapshot is different from a revision skipped by CI.
    return db.execute("SELECT 1 FROM snapshots WHERE scope = ?", (source,)).fetchone() is not None


def _titles(evidence):
    # Carry the input and title, not a claim that this revision was tested.
    return {key: {name: {"title": row["title"]} for name, row in rows.items()} for key, rows in evidence.items()}


def _baseline(db, source, *, branch=False):
    tip = _load(db, "branch-tip")
    # A batch after a merge can start before the target moved. PRs against
    # historical bases, on the other hand, must still see their own snapshot.
    checked = _checked(db, source)
    if checked and not (branch and _checked(db, "pending-merge")):
        base = _unresolved(_rows(db, source))
        ignored = _load(db, "ignored:" + source)
    else:
        base = _unresolved(_merge(_rows(db, tip) if tip else {}, _rows(db, "skipped")))
        ignored = _load(db, "ignored:" + tip) if tip else {}
    if branch or not checked:
        ignored = _combine(ignored, _load(db, "ignored:skipped"))
    if branch or not checked or source == tip:
        base = _merge(_rows(db, "pending-merge"), base)
    return base, _titles(ignored)


def _save_ignored(db, revision, inputs):
    # Keep names for validating an explicit fix without adding them to agent hints.
    if inputs:
        _store(db, "ignored:" + revision, inputs)
    else:
        db.execute("DELETE FROM snapshots WHERE scope = ?", ("ignored:" + revision,))


@dataclass
class _History:
    source: str
    target: str
    base: dict
    active: dict
    local: dict
    previous: dict
    known: set
    ignored: dict
    reviewed: dict


def _carry(evidence, *, private=False):
    """Carry unresolved inputs without claiming a test ran on this revision."""
    carried = {}
    for key, rows in _unresolved(evidence).items():
        for name, row in rows.items():
            blocking = private and row.get("effect") == "fail"
            origin = "UNKNOWN" if private else "PRE_EXISTING"
            detail = "Unresolved on this PR." if private else "Unresolved on the target branch."
            if name:
                detail += f" Earlier input: {name}."
            item = _finding(key, row["title"], origin, detail, blocking)
            if private and "observed" in row:
                item["observed"] = row["observed"]
            carried.setdefault(key, {})[name] = item
    return carried


def _history(db, ci):
    _init(db)
    latest = _load(db, f"last:{ci['pr']}")
    dismissed = latest.get("dismissed", {})
    if dismissed and not ci["pr"] and not _same_version(latest, ci, _load(db, "last:None")):
        dismissed = {}
    source = "rev:" + (ci["pr_base"] or ci["base"])
    target = "rev:" + ci["revision"]
    tip = _load(db, "branch-tip")
    # A repeated batch must not revive findings from before a merged PR.
    baseline = target if not ci["pr"] and target == tip else source
    base, ignored = _baseline(db, baseline, branch=not ci["pr"])
    known = set(base)
    reviewed = latest.get("reviewed", {}) if ci["pr"] else {}
    previous = {}
    if ci["pr"]:
        # An identical revision is not evidence that another PR was merged.
        scope = f"pr:{ci['pr']}"
        target = f"{scope}:{target}"
        previous = _rows(db, scope)
        # A confirmed fix makes the next reproduction new, even on a different input.
        fixed = {key for key, rows in previous.items() if not _open(rows)}
        fixed.update(latest.get("verified", ()))
        # A recurrence after a verified fix is new, even for a dismissed input.
        dismissed = _still_dismissed(dismissed, latest.get("dismissals", {}), _load(db, "branch-fixes"), fixed)
        known.difference_update(fixed)
        prior = _carry(previous, private=True)
        exact = _rows(db, target)
        _hide_reviewed(exact, dismissed)
        # Revisiting a reviewed head must not revive its original blocking verdict.
        for key in exact.keys() & reviewed.keys():
            for name, row in _open(exact[key]).items():
                prior_review = reviewed[key].get(name)
                if prior_review and row.get("observed", 0) <= prior_review.get("observed", 0):
                    row["effect"] = "warning"
        local = _merge(prior, exact)
        # Reusing a head must not backdate an observation or let a stale pass
        # cancel a failure on a later push.
        for key, rows in prior.items():
            for name, row in rows.items():
                saved = local[key].get(name, {})
                if saved.get("observed", 0) > row.get("observed", 0):
                    continue
                if saved.get("fixed") and row["effect"] == "fail":
                    local[key][name] = row
                elif saved and not saved.get("fixed") and "observed" in row:
                    saved["observed"] = row["observed"]
    else:
        fixed = set()
        skipped = _rows(db, "skipped")
        local = _merge(_carry(skipped), _rows(db, target))
        known.update(skipped)
        # Only a real test on this exact tree can prove a silent recurrence.
        closed = _load(db, "branch-fixes")
        for key, rows in _load(db, "ignored:" + target).items():
            fixes = closed.get(key, {})
            for name, row in rows.items():
                if name in ignored.get(key, {}):
                    ignored[key][name] = row
                elif "test" in row and (
                    name in base.get(key, {}) or name in skipped.get(key, {}) or name in fixes or "" in fixes
                ):
                    local.setdefault(key, {}).setdefault(name, row)
        # The same tree can land again. Its original failure is not a recurrence
        # if the branch continued to report that key between the two checks.
        if target != tip or source == target:
            for key, rows in local.items():
                # An unfinished check is not a prior report for its own retry.
                if (key in base or key in ignored) and not any(
                    row.get("effect") == "fail" for row in skipped.get(key, {}).values()
                ):
                    for row in _open(rows).values():
                        row["effect"] = "warning"
    # Branch fixes apply to the tip and skipped bases, not historical targets.
    candidates = (local.keys() | reviewed.keys()) - known - ignored.keys()
    if candidates and (baseline == tip or not _checked(db, baseline)):
        closed = _load(db, "branch-fixes")
        fixed.update(key for key in candidates if "" in closed.get(key, {}))
    # An exact-tree reproduction still proves recurrence on a silent return.
    # Carried evidence has no test on this tree and stays a warning.
    for key in fixed:
        for row in local.get(key, {}).values():
            if "test" in row:
                row["effect"] = "fail"
                # Date the recurrence on this check, not the report that was fixed.
                row.pop("observed", None)
    inherited = _carry(base)
    _hide_reviewed(inherited, dismissed)
    _hide_reviewed(local, dismissed)
    active = _merge(inherited, local)
    known.intersection_update(_unresolved(active).keys() | dismissed.keys())
    # A review counts on this PR only. It is neither an open finding nor a fix.
    known.update((ignored.keys() | reviewed.keys()) - fixed)
    return _History(source, target, base, active, local, previous, known, ignored, reviewed)


def prior(ci, *, include_reviewed=False):
    """Use a single name for one trigger, a list for several, and null for an inference."""
    with closing(_connect(ci)) as db:
        history = _history(db, ci)
    active = _merge(history.reviewed, history.active) if include_reviewed else history.active
    prior_keys = {}
    for key, rows in sorted(active.items()):
        if names := list(_open(rows)):
            prior_keys[key] = names if len(names) > 1 else names[0] or None
    return prior_keys


def hints(ci, findings, work):
    """Bound prior context, not history. Prefer symbols in the current findings."""
    prior_keys = prior(ci, include_reviewed=True)
    symbols = set(re.findall(r"[a-z0-9_]+", findings.lower()))
    keys = sorted(prior_keys, key=lambda k: re.split(r"[./]", k.split(":")[0])[-1] not in symbols)
    lines = ["# Prior keys/tests (not evidence)"]
    remaining = 60
    for key in keys:
        line = json.dumps([key, prior_keys[key]])
        if len(line) <= remaining:
            lines.append(line)
            remaining -= len(line) + 1
    if len(lines) - 1 < len(keys):
        (work / "prior.json").write_text(json.dumps(prior_keys, indent=2))
        lines.append("Missing match? Search prior.json by symbol.")
    return "\n".join(lines) if len(lines) > 1 else ""


def _fixes(report):
    for key, value in report.get("fixed", {}).items():
        for test in value if isinstance(value, list) and value else [value]:
            yield key, test


def _assess(report, history, finished, allow_fixes, warnings):
    active = history.active
    inferred = {}
    # A failure belongs to the key. Neither a different input nor a warning
    # saved on an earlier head can clear it.
    blocking = {
        key
        for layer in (history.previous, active)
        for key, rows in layer.items()
        if any(row.get("effect") == "fail" for row in rows.values())
    }
    if allow_fixes:
        for key, test in _fixes(report):
            try:
                _test(test, fixed=True)
                name = test["name"]
                if key not in active and key not in history.ignored:
                    raise ValueError("No matching unresolved bug")
                original = active.get(key, {}).get(name) or history.ignored.get(key, {}).get(name)
                if original is None:
                    raise ValueError("The test does not match the original trigger")
                if "test" in original:
                    raise ValueError("Conflicting test results on the same revision")
            except ValueError as error:
                warnings.append(f"Ignored fix for {key}: {error}.")
                continue
            closed = {"fixed": True, "title": original["title"]}
            own = history.local.setdefault(key, {})
            # A pass for a hidden input doesn't resolve a separate, visible inference.
            if "" not in active.get(key, {}):
                own.pop("", None)
            own[name] = active.setdefault(key, {})[name] = closed
            # Closing a PR-only trigger cannot close an unverified branch finding.
            if not _open(active[key]) and (prior := history.base.get(key, {}).get("")):
                active[key][""] = _finding(key, prior["title"], "PRE_EXISTING", "Unresolved on the target branch.")
    for bug in report["bugs"]:
        key, title = bug["key"], bug["title"]
        origin = bug["origin"] if finished else "UNKNOWN"
        rows = active.setdefault(key, {})
        own = history.local.setdefault(key, {})
        if test := bug.get("test"):
            name = test["name"]
            prior = rows.get(name, {})
            if key not in history.known or "match" in bug:
                blocking.add(key)
            row = _finding(key, title, origin, bug["detail"])
            row["test"] = test
            if test["old"] == "reproduced" and origin in ("INTRODUCED", "NEWLY_EXPOSED"):
                row["origin"] = "UNKNOWN"
            if previous := prior.get("test"):
                outcomes = {previous["old"], test["old"]}
                if "reproduced" in outcomes and outcomes.intersection(("pass", "absent")):
                    row["origin"] = "UNKNOWN"
            rows.pop("", None)
            own.pop("", None)
            rows[name] = own[name] = row
        else:
            row = _finding(key, title, origin, bug["detail"])
            if not _open(rows) or "" in rows:
                rows[""] = own[""] = row
            else:
                # Inference cannot replace a reproduction or clear a failure.
                inferred[key] = row
    for key in blocking:
        for name, row in _open(active[key]).items():
            if name:
                row["effect"] = "fail"
    return inferred


def _save_base(db, history):
    if not _checked(db, history.source):
        _store(db, history.source, history.base)
        _save_ignored(db, history.source, _titles(history.ignored))


def _remaining(inputs, observations):
    """Only a matching input supersedes a review decision."""
    remaining = {}
    for key, rows in inputs.items():
        other = observations.get(key, {})
        kept = {name: row for name, row in rows.items() if name not in other and (name or not any(other))}
        if kept:
            remaining[key] = kept
    return remaining


def _advance(db, history, target, *, merged=None, dismissed):
    _save_base(db, history)
    if merged is None:
        # A branch batch can also verify fixes for earlier incomplete checks.
        prior = _merge(history.base, _rows(db, "skipped"))
        assessed = active = history.active
    else:
        prior = history.base
        assessed = _combine(prior, merged)
        # Observations superseded by a branch fix cannot undo that fix.
        dismissed = {key: rows for key, rows in dismissed.items() if _open(assessed.get(key, {}))}
        _hide_reviewed(assessed, dismissed)
        active = _carry(_merge(assessed))
    # Later snapshots omit closed rows. Remember which already-published PR
    # checks a confirmed fix supersedes, even after the branch moves again.
    closed = _load(db, "branch-fixes")
    cutoff = db.execute("SELECT max(rowid) FROM checks").fetchone()[0] or 0
    ignored = _remaining(_combine(history.ignored, dismissed), assessed)
    # A verified fix supersedes earlier observations whether or not the
    # input was visible. An ignored input has no such cutoff.
    for key, rows in _combine(history.ignored, prior).items():
        remaining = _open(active.get(key, {}))
        if not remaining and key not in ignored:
            closed[key] = {"": cutoff}  # The entire key was fixed.
        elif names := rows.keys() - remaining.keys() - ignored.get(key, {}).keys() - {""}:
            closed.setdefault(key, {}).update(dict.fromkeys(names, cutoff))
    _store(db, "branch-fixes", closed)
    _store(db, target, active)
    _save_ignored(db, target, ignored)
    _store(db, "branch-tip", target)
    _store(db, "skipped", {})
    _save_ignored(db, "skipped", ())
    db.execute("DELETE FROM snapshots WHERE scope = 'pending-merge'")


def _record(db, ci, history, complete, check_id, dismissed):
    if ci["pr"]:
        # A quiet push carries evidence; it does not refresh its date.
        for rows in history.local.values():
            for row in rows.values():
                row.setdefault("observed", check_id)
        # Keep exact-tree observations for a future comparison against a
        # different target. They must not re-enter the PR's pending list.
        snapshot = history.local
        if dismissed:
            original = _rows(db, history.target)
            hidden = {k: {n: r for n, r in original.get(k, {}).items() if n in names} for k, names in dismissed.items()}
            snapshot = _combine(_unresolved(hidden), snapshot)
        _store(db, history.target, snapshot)
        # Partial passes are evidence on this head only. Carry all previously
        # failing inputs to the next push until one head clears the whole key.
        pending = _merge(history.previous, _unresolved(history.local))
        still_ignored = _remaining(history.ignored, history.local)
        for key, rows in history.local.items():
            # The empty input is an inference, not an outstanding failing test.
            if not (_open(history.active[key]).keys() - {""}):
                if key not in dismissed and (key not in still_ignored or _open(rows)):
                    pending[key] = rows
        _store(db, f"pr:{ci['pr']}", pending)
    elif complete:
        _advance(db, history, history.target, dismissed=dismissed)
    else:
        # Carry positive evidence through skipped commits, never a closure or tip.
        _save_base(db, history)
        observed = _unresolved(history.active)
        if not _checked(db, history.target):
            _save_ignored(db, history.target, history.ignored)
        _store(db, history.target, _merge(_rows(db, history.target), observed))
        _store(db, "skipped", _merge(_rows(db, "skipped"), observed))


def _merged_reports(db, latest):
    """Return the checked PR's own evidence, excluding observations superseded on main."""
    reports = _rows(db, f"pr:{latest['pr']}:rev:{latest['revision']}")
    # An exact merge applies the decision in _advance. Otherwise retain the
    # evidence observed on the PR, not the decision made for a different tree.
    reports = _combine(latest.get("reviewed", {}), reports)
    closed = _load(db, "branch-fixes")
    for key, rows in reports.items():
        fixed = closed.get(key, {})
        for name in list(rows):
            observed = rows[name].get("observed", latest["check"])
            if observed <= max(fixed.get("", 0), fixed.get(name, 0)):
                del rows[name]
    return {key: rows for key, rows in reports.items() if rows}


def record_merge(directory, pr, base, revision, *, pr_revision=None):
    """The caller verified that this PR source was merged, possibly into a different tree.

    Return whether the branch can reuse the PR result; otherwise it needs a check of the merged code.
    """
    ci = context(directory, base, revision, pr, base)
    with starting(ci) as db:
        latest = _load(db, f"last:{pr}")
        branch = _load(db, "last:None")
        source = "rev:" + base
        moved = latest.get("branch_attempt") != branch.get("attempt")
        # An unfinished check identifies the current branch revision without
        # advancing the tip. Even a merge after skipped commits must wait.
        unfinished = branch.get("complete") is False
        current = "rev:" + branch["revision"] if unfinished else _load(db, "branch-tip")
        # The PR was checked on its target, which can be ahead of the model.
        pr_target = latest.get("pr_base") or base
        target = "rev:" + pr_target
        if (
            not latest.get("complete")
            or latest["revision"] != (revision if pr_revision is None else pr_revision)
            or (base != latest["base"] and not (moved and source == current))
            or (branch and "check" not in branch)
            or (not moved and _checked(db, source) and current not in (source, target))
        ):
            raise ValueError("Expected the latest complete PR check and its base or the current target")
        reports = _merged_reports(db, latest)
        # A PR check covers an unfinished branch revision only if that revision was
        # its target and the check started from the branch's last checked revision,
        # or from the initial model when the branch has none.
        tip = _load(db, "branch-tip")
        from_last_checked = not tip or source == tip
        covered = current == target and from_last_checked
        reusable = not moved and (not unfinished or covered) and revision == latest["revision"]
        if reusable:
            # Start from the bugs the PR check saw on its target, which include
            # those of an unfinished branch check.
            history = _history(db, {**ci, "pr_base": pr_target})
            dismissed = latest.get("dismissed", {})
            _advance(db, history, "rev:" + revision, merged=reports, dismissed=dismissed)
        else:
            # A branch check is still needed. Carry reports without promoting
            # either the PR tree or its verdict to the branch tip.
            _store(db, "pending-merge", _merge(_rows(db, "pending-merge"), _carry(reports)))
        # Another PR may merge before the branch check catches up.
        marker = {"check": latest["check"], "attempt": latest["attempt"], "revision": revision, "complete": reusable}
        _store(db, "last:None", marker)
        _store(db, f"last:{pr}", {})
        return reusable


def _verdict(bugs, warnings, incomplete):
    if any(row["effect"] == "fail" for row in bugs):
        return "FAIL"
    if incomplete:
        return "INCOMPLETE"
    return "WARNING" if bugs or warnings else "PASS"


def publish(run, ci, report, *, review, incomplete=False, tlc_incomplete=False, failed_checks=()):
    """Archive all observations, including PRs that never publish a model."""
    with TemporaryDirectory(dir=run) as folder, closing(_connect(ci)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS checks (run_id TEXT, result TEXT, report TEXT)")
        scope = f"last:{ci['pr']}"
        current = _load(db, scope)
        if "check" in current or not _identity(run, ci).items() <= current.items():
            raise ValueError("Expected the current, unfinished CI check")
        history = _history(db, ci)
        warnings = [f"Project check failed: {name}." for name in failed_checks]
        if tlc_incomplete:
            warnings.append("TLC did not finish a valid candidate check.")
        elif review:
            warnings.append("The model check needs review.")
        # A timed-out model check cannot prove a fix, but it does not invalidate
        # a reproduced regression in the real code. Invalid models stay incomplete.
        finished = not incomplete
        if ci["pr"]:
            # A later push can verify a dismissed input. These private
            # observations don't make the key known on the target branch.
            history.ignored = _combine(history.ignored, _titles(history.reviewed), _dismissed_here(current, ci))
        inferred = _assess(
            report,
            history,
            finished,
            finished and not tlc_incomplete,
            warnings,
        )
        complete = not (incomplete or tlc_incomplete)
        changed = {bug["key"] for bug in report["bugs"] if "match" in bug}
        bugs = _findings(history, inferred, changed)
        verdict = "INCOMPLETE" if incomplete else _verdict(bugs, warnings, tlc_incomplete)
        result = _result(run, ci, verdict, bugs)
        if warnings:
            result["warnings"] = warnings
        current["complete"] = complete
        # Recovery can restore a check number, but cannot add inputs an old report omitted.
        current["all_inputs_shown"] = True
        # Once fixed on this PR, a new reproduction is a recurrence even
        # if the developer subsequently dismissed an intervening report.
        verified = {k for k, rows in history.previous.items() if not _open(rows)}
        if verified:
            current["verified"] = sorted(verified.union(current.get("verified", ())))
        if "dismissed" in current:
            current["dismissed"] = _remaining(current["dismissed"], history.active)
        if current.get("reviewed"):
            # Partial passes on separate pushes cannot prove the key fixed.
            outstanding = _remaining(history.ignored, history.local)
            current["reviewed"] = {
                key: rows
                for key, rows in current["reviewed"].items()
                if key in outstanding or _open(history.active.get(key, {}))
            }
        return _save_check(db, Path(folder), run, ci, current, result, report, history)


def _save_check(db, folder, run, ci, current, result, report, history=None):
    _stage_report(folder, result, report)
    check = db.execute("INSERT INTO checks VALUES (?, ?, ?)", (run.name, json.dumps(result), json.dumps(report)))
    if history is not None:
        _record(db, ci, history, current["complete"], check.lastrowid, current.get("dismissed", {}))
    current["check"] = check.lastrowid
    _store(db, f"last:{ci['pr']}", current)
    db.commit()
    _publish_files(folder, run)
    ci["check"] = check.lastrowid
    return result


def _still_dismissed(dismissed, dismissals, closed, fixed):
    """A PR's decisions, without inputs that were fixed after the decision, on this PR or on the branch."""
    kept = {}
    for key, rows in dismissed.items():
        if key in fixed:
            continue
        after = dismissals.get(key, {}).get("after_check", 0)
        fixes = closed.get(key, {})
        if fixes.get("", 0) > after:
            continue
        if remaining := {name: row for name, row in rows.items() if fixes.get(name, 0) <= after}:
            kept[key] = remaining
    return kept


def _dismissed_here(current, ci):
    """Only a decision made on this code still holds its observations; elsewhere it names the inputs."""
    dismissed = current.get("dismissed", {})
    dismissals = current.get("dismissals", {})
    here = {key: rows for key, rows in dismissed.items() if dismissals.get(key, _version(ci)) == _version(ci)}
    return _combine(_titles({key: rows for key, rows in dismissed.items() if key not in here}), here)


def _dismiss(db, ci, current, history, key):
    target = history.target
    pending = f"pr:{ci['pr']}" if ci["pr"] else "skipped"
    # Keep the PR's own observations for a possible changed-tree merge.
    # Do not archive inherited branch inputs as if the PR reproduced them.
    snapshot = _rows(db, target)
    reviewed = _open(snapshot.get(key, {}))
    if ci["pr"] and reviewed:
        current["reviewed"] = _merge(current.get("reviewed", {}), {key: reviewed})
    inputs = _open(history.active[key])
    # A reproduction supersedes the same bug's earlier inference. Ignoring
    # that finding must not bring the inference back on an identical recheck.
    if "" in history.base.get(key, {}):
        inputs.setdefault("", history.base[key][""])
    current["dismissed"] = _combine(current.get("dismissed", {}), {key: inputs})
    if ci["pr"]:
        # A PR keeps the decision on later pushes and targets, until the branch fixes the bug.
        after = db.execute("SELECT max(rowid) FROM checks").fetchone()[0] or 0
        current.setdefault("dismissals", {})[key] = {"after_check": after, **_version(ci)}
    if not ci["pr"]:
        decision = {key: current["dismissed"][key]}
        _hide_reviewed(snapshot, decision)
        _save_ignored(db, target, _combine(_load(db, "ignored:" + target), decision))
        if not current["complete"]:
            _save_ignored(db, "skipped", _combine(_load(db, "ignored:skipped"), decision))
        _store(db, target, snapshot)
    carry = _rows(db, pending)
    if _open(carry.get(key, {})):
        _hide_reviewed(carry, {key: inputs})
        _store(db, pending, carry)


def ignore(run, ci, bug_id, actor, reason, *, retry=False):
    """Dismiss one open finding in the latest saved check. The caller authenticates the actor."""
    if not actor.strip() or not reason.strip():
        raise ValueError("An actor and a reason are required")
    feedback = {"id": bug_id, "actor": actor, "reason": reason}
    with TemporaryDirectory(dir=run) as folder, starting(ci) as db:
        current = _load(db, f"last:{ci['pr']}")
        if not ci.get("attempt") or "check" not in current or not _identity(run, ci).items() <= current.items():
            raise ValueError("Use the latest finished CI check for this revision")
        row = db.execute("SELECT result, report FROM checks WHERE rowid = ?", (current["check"],)).fetchone()
        result, report = map(json.loads, row)
        if current.get("previous") == ci.get("check", 0):
            # The journal committed, but a report or run.json was not saved.
            if not feedback.items() <= report["ignored"][-1].items():
                raise ValueError("Retry the original dismissal before submitting different feedback")
            _stage_report(Path(folder), result, report)
            _publish_files(Path(folder), run)
            ci["check"] = current["check"]
            return result
        branch = _load(db, "last:None")
        # New feedback must be based on the latest result as well as the
        # same code. Older journals recorded only the PR's check number.
        checked = current.get("branch_check", current["check"])
        if ci["pr"] and (
            ci["revision"] == ci["base"]
            or (branch and "check" not in branch)
            or branch.get("check", 0) > checked
            or not _same_version(current, ci, branch)
        ):
            raise ValueError("Check the PR against the current target before ignoring a finding")
        if ci.get("check", current["check"]) != current["check"] or result != json.loads(
            (run / "ci-bugs.json").read_text()
        ):
            raise ValueError("Cannot use a stale CI result")
        if not any(b["id"] == bug_id for b in result["bugs"]):
            # The caller may have stopped after saving run.json but before reporting the verdict.
            if retry and report.get("ignored") and feedback.items() <= report["ignored"][-1].items():
                return result
            raise ValueError("Expected an open bug ID from this check")
        history = _history(db, ci)
        keys = [key for key in history.active if _bug_id(key) == bug_id]
        if len(keys) != 1:
            raise ValueError("Bug evidence changed. Check again before ignoring a finding.")
        (key,) = keys
        # Pre-feedback reports could omit carried inputs. Don't let one
        # visible test dismiss other inputs on the same key.
        if not current.get("all_inputs_shown"):
            opened = _open(history.active[key])
            inferred = any(b["key"] == key and "test" not in b for b in report["bugs"])
            if (inferred and any(opened)) or (len(opened) > 1 and any("test" not in row for row in opened.values())):
                raise ValueError("Older reports may omit inputs. Check again before ignoring this finding.")

        _dismiss(db, ci, current, history, key)
        current["previous"] = ci.get("check", 0)
        report.setdefault("ignored", []).append(dict(feedback, time=datetime.now(timezone.utc).isoformat()))
        result["bugs"] = [b for b in result["bugs"] if b["id"] != bug_id]
        if result["verdict"] != "INCOMPLETE":
            result["verdict"] = _verdict(result["bugs"], result.get("warnings"), not current["complete"])
        return _save_check(db, Path(folder), run, ci, current, result, report)
