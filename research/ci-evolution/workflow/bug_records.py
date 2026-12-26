"""Record the final CI bug assessment independently of model publication."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

ORIGINS = ("INTRODUCED", "NEWLY_EXPOSED", "PRE_EXISTING", "UNKNOWN")
OUTCOMES = {
    "pass": ("INTRODUCED", "NEWLY_EXPOSED"),
    "absent": ("INTRODUCED", "NEWLY_EXPOSED"),
    "reproduced": ("PRE_EXISTING",),
    "unknown": ORIGINS,
}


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


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated key in CI bug report")
    return result


def parse(text):
    if fence := re.fullmatch(r"\s*```(?:json)?[ \t]*\r?\n(.*?)\r?\n```\s*", text, re.I | re.S):
        text = fence[1]
    report = json.loads(text, object_pairs_hook=_unique)
    # JSON can encode lone surrogates that cannot be rendered in the UTF-8 report.
    json.dumps(report, ensure_ascii=False).encode("utf-8")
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
    for bug in report["bugs"]:
        if not isinstance(bug, dict) or not required <= bug.keys() <= required | {"test", "match"}:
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
            old = bug["test"]["old"]
            if not isinstance(old, str) or bug["origin"] not in OUTCOMES.get(old, ()):
                raise ValueError("Inconsistent bug origin and reproduction evidence")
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
    return report


def _representative(rows):
    """Count one bug, but retain the evidence for each reproduced input."""

    def rank(row):
        test = row.get("test", {})
        return (row.get("effect") != "fail", not test, test.get("old") not in ("pass", "absent"), test.get("name", ""))

    first, *others = sorted(rows, key=rank)
    extra = "".join(
        f" Also: {row['test']['name']} ({row['origin']}, old: {row['test']['old']}, new: reproduced). {row['detail']}"
        for row in others
        if "test" in row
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
        lines.append(f"{number}. **{bug['title']}** — `{bug['origin']}`  \n   {bug['detail']}{evidence}")
    if report.get("notes"):
        lines.append(report["notes"])
    return "\n\n".join(lines) + "\n"


def _stage(folder, result, text):
    (folder / "bugs.md").write_text(text)
    (folder / "ci-bugs.json").write_text(json.dumps(result, indent=2) + "\n")


def _publish_files(folder, run):
    # The machine-readable verdict is the last file to become visible.
    for name in ("bugs.md", "ci-bugs.json"):
        (folder / name).replace(run / name)


def _result(run, ci, verdict, bugs):
    return {
        "version": 1,
        "run_id": run.name,
        **{k: ci[k] for k in ("base", "revision", "pr", "pr_base")},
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
        **{k: ci[k] for k in ("base", "revision", "pr", "pr_base")},
    }


def begin(run, ci, *, db=None, recheck=False):
    # Even two attempts in the same directory on identical code are distinct.
    attempt = uuid4().hex
    transaction = starting(ci) if db is None else nullcontext(db)
    with transaction as db, TemporaryDirectory(dir=run) as folder:
        scope = f"last:{ci['pr']}"
        previous = _load(db, "last:None")
        if recheck:
            latest = previous if ci["pr"] is None else _load(db, scope)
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
        _store(db, scope, identity)
        _stage(Path(folder), _result(run, ci, "INCOMPLETE", []), "INCOMPLETE\n")
        _publish_files(Path(folder), run)
    ci["attempt"] = attempt


def _finding(key, title, origin, detail, fail=False):
    fid = "BUG-" + hashlib.sha256(key.encode()).hexdigest()[:16]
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


def _merge(*layers):
    """Later observations supersede only the same input, including closures."""
    result = {}
    for layer in layers:
        for key, rows in layer.items():
            current = result.setdefault(key, {})
            current.update(rows)
            # A reproduction replaces an inference. A fix for some other input cannot.
            if "" in current and any(_open(current)):
                current.pop("")
    return result


def _open(rows):
    return {name: row for name, row in rows.items() if not row.get("fixed")}


def _unresolved(evidence):
    return {key: opened for key, rows in evidence.items() if (opened := _open(rows))}


def _findings(history, inferred, changed):
    """Expose one finding per stable ID, preferring a blocking reproduction."""
    bugs = []
    for key, rows in history.active.items():
        if opened := _open(rows):
            finding = _representative(opened.values())
            if key in inferred and finding["effect"] != "fail":
                finding = inferred[key]
            reported = key in history.base and key not in changed and finding["effect"] != "fail"
            bugs.append(dict(finding, reported_before=reported))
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


def _baseline(db, source):
    if _checked(db, source):
        return _unresolved(_rows(db, source))
    tip = _load(db, "branch-tip")
    return _unresolved(_merge(_rows(db, tip) if tip else {}, _rows(db, "skipped")))


@dataclass
class _History:
    source: str
    target: str
    base: dict
    active: dict
    local: dict
    resolved: dict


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
            carried.setdefault(key, {})[name] = _finding(key, row["title"], origin, detail, blocking)
    return carried


def _history(db, ci):
    _init(db)
    source = "rev:" + (ci["pr_base"] or ci["base"])
    target = "rev:" + ci["revision"]
    base = _baseline(db, source)
    resolved = {}
    if ci["pr"]:
        # An identical revision is not evidence that another PR was merged.
        scope = f"pr:{ci['pr']}"
        target = f"{scope}:{target}"
        previous = _rows(db, scope)
        # A pass on a previous push cannot prove a fix on this head, but a
        # subsequent reproduction of that input is a recurrence.
        for key, rows in previous.items():
            for name, row in rows.items():
                if row.get("fixed"):
                    resolved.setdefault(key, {})[name] = row
        prior = _carry(previous, private=True)
        local = _merge(prior, _rows(db, target))
        # Reusing an earlier head does not settle a failure on a later push.
        for key, rows in prior.items():
            for name, row in rows.items():
                if row["effect"] == "fail" and local[key][name].get("effect") != "fail":
                    local[key][name] = row
    else:
        local = _merge(_carry(_rows(db, "skipped")), _rows(db, target))
        # The same tree can land again. Its original failure is not a recurrence
        # if the branch continued to report that input between the two checks.
        if target != _load(db, "branch-tip") or source == target:
            for key, rows in local.items():
                for name, row in rows.items():
                    if name in base.get(key, {}) and not row.get("fixed"):
                        row["effect"] = "warning"
    active = _merge(_carry(base), local)
    return _History(source, target, base, active, local, resolved)


def prior(ci):
    """Use a single name for one trigger, a list for several, and null for an inference."""
    with closing(_connect(ci)) as db:
        active = _history(db, ci).active
    prior_keys = {}
    for key, rows in sorted(active.items()):
        if names := list(_open(rows)):
            prior_keys[key] = names if len(names) > 1 else names[0] or None
    return prior_keys


def hints(ci, findings, work):
    """Bound prior context, not history. Prefer symbols in the current findings."""
    prior_keys = prior(ci)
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


def _assess(report, history, comparable, allow_fixes, warnings):
    active = history.active
    inferred = {}
    if allow_fixes:
        for key, test in _fixes(report):
            try:
                _test(test, fixed=True)
                name = test["name"]
                if key not in active:
                    raise ValueError("No matching unresolved bug")
                if name not in active[key]:
                    raise ValueError("The test does not match the original trigger")
                if "test" in active[key][name]:
                    raise ValueError("Conflicting test results on the same revision")
            except ValueError as error:
                warnings.append(f"Ignored fix for {key}: {error}.")
                continue
            closed = {"fixed": True, "title": active[key][name]["title"]}
            own = history.local.setdefault(key, {})
            own.pop("", None)
            own[name] = active[key][name] = closed
            # Closing a PR-only trigger cannot close an unverified branch finding.
            if not _open(active[key]) and (prior := history.base.get(key, {}).get("")):
                active[key][""] = _finding(key, prior["title"], "PRE_EXISTING", "Unresolved on the target branch.")
    for bug in report["bugs"]:
        key, title = bug["key"], bug["title"]
        origin = bug["origin"] if comparable else "UNKNOWN"
        rows = active.setdefault(key, {})
        own = history.local.setdefault(key, {})
        if test := bug.get("test"):
            name = test["name"]
            prior = rows.get(name, {})
            known = name in history.base.get(key, {}) and name not in history.resolved.get(key, {})
            blocking = not known or "match" in bug or prior.get("effect") == "fail" or prior.get("fixed", False)
            row = _finding(key, title, origin, bug["detail"], blocking)
            row["test"] = test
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
    return inferred


def _advance(db, source, target, active):
    if not _checked(db, source):
        _store(db, source, _baseline(db, source))
    _store(db, target, active)
    _store(db, "branch-tip", target)
    _store(db, "skipped", {})


def _record(db, ci, history, complete):
    if ci["pr"]:
        _store(db, history.target, history.local)
        _store(db, f"pr:{ci['pr']}", _merge(history.resolved, history.local))
    elif complete:
        _advance(db, history.source, history.target, history.active)
    else:
        # Carry positive evidence through skipped commits, never a closure or tip.
        db.execute("INSERT OR IGNORE INTO snapshots VALUES (?, ?)", (history.source, json.dumps(history.base)))
        observed = _unresolved(history.active)
        _store(db, history.target, _merge(_rows(db, history.target), observed))
        _store(db, "skipped", _merge(_rows(db, "skipped"), observed))


def record_merge(directory, pr, base, revision):
    """The trusted caller has verified which PR and exact revision landed."""
    ci = context(directory, base, revision, pr, base)
    with starting(ci) as db:
        latest = _load(db, f"last:{pr}")
        branch = _load(db, "last:None")
        source = "rev:" + base
        if (
            not latest.get("complete")
            or latest["revision"] != revision
            or latest["base"] != base
            or latest["pr_base"] != base
            or latest["branch_attempt"] != branch.get("attempt")
            or (branch and "check" not in branch)
            or (_checked(db, source) and _load(db, "branch-tip") != source)
        ):
            raise ValueError("Expected the latest complete PR check against the current target")
        history = _history(db, ci)
        # No test ran at merge time. Future checks inherit warnings, not the PR verdict.
        _advance(db, history.source, "rev:" + revision, _carry(history.active))
        _store(db, "last:None", {"check": latest["check"], "attempt": latest["attempt"]})
        _store(db, f"last:{pr}", {})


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
        if ci["pr"] and ci["base"] != ci["pr_base"]:
            warnings.append("The checked base differs from the PR target.")

        # A timed-out model check cannot prove a fix, but it does not invalidate
        # a reproduced regression in the real code. Invalid models stay incomplete.
        comparable = ci["pr_base"] in (None, ci["base"]) and not incomplete
        inferred = _assess(
            report,
            history,
            comparable,
            comparable and not tlc_incomplete,
            warnings,
        )
        complete = not (incomplete or tlc_incomplete)
        _record(db, ci, history, complete)
        changed = {bug["key"] for bug in report["bugs"] if "match" in bug}
        bugs = _findings(history, inferred, changed)
        verdict = "INCOMPLETE" if incomplete else _verdict(bugs, warnings, tlc_incomplete)
        result = _result(run, ci, verdict, bugs)
        if warnings:
            result["warnings"] = warnings
        text = markdown({**report, "bugs": bugs})
        if verdict == "INCOMPLETE":
            text = "INCOMPLETE\n" + (text if bugs else "")
        _stage(Path(folder), result, text + "".join(f"\nWarning: {warning}\n" for warning in warnings))
        check = db.execute("INSERT INTO checks VALUES (?, ?, ?)", (run.name, json.dumps(result), json.dumps(report)))
        current.update(check=check.lastrowid, complete=complete)
        _store(db, scope, current)
        db.commit()
        _publish_files(Path(folder), run)
        return result
