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
        if not isinstance(bug, dict) or not required <= bug.keys() <= required | {"test"}:
            raise ValueError("Invalid CI bug fields")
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
        regression = row.get("effect") == "fail" if "effect" in row else test.get("old") in ("pass", "absent")
        return (not regression, not test, test.get("name", ""))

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
        # A new serialized check means an unfinished branch attempt was interrupted.
        # Don't let a running attempt mistake its own evidence for the old revision's.
        if previous and "check" not in previous and not previous.get("carried"):
            _carry_forward(db, _history(db, previous))
            _store(db, "last:None", dict(previous, carried=True))
        _store(db, scope, _identity(run, dict(ci, attempt=attempt)))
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


def _findings(active, inferred):
    """Expose one finding per stable ID, preferring an unambiguous regression."""
    bugs = []
    for key, rows in active.items():
        if opened := _open(rows):
            finding = _representative(opened.values())
            if key in inferred and finding["effect"] != "fail":
                finding = inferred[key]
            bugs.append(finding)
    return sorted(bugs, key=lambda row: row["effect"] != "fail")


def _parent(db, source, *, candidate=False):
    """A proposed parent describes the PR, not the order in which changes landed."""
    parent = _load(db, "parent:" + source)
    return parent if candidate or not parent.get("proposed") else {}


def _baseline(db, source, *, candidate=False):
    """Resolve the nearest observation of each trigger, including closures."""
    tip = _load(db, "branch-tip")
    seen = set()
    layers = []
    while source and source not in seen:
        seen.add(source)
        layers.append(_rows(db, source))
        if parent := _parent(db, source, candidate=candidate):
            source = parent["revision"]
        else:
            # A PR may prove a bug in a skipped base before the next branch check.
            layers.append(_rows(db, "skipped"))
            source = tip
    return _unresolved(_merge(*reversed(layers))), seen


@dataclass
class _History:
    source: str
    target: str
    pair: str | None
    base: dict
    prior_pr: dict
    active: dict
    ancestors: set
    failures: dict
    candidate: str

    def local(self):
        """Keep independent PR evidence even if the base now has the same input."""
        local = {}
        for key, rows in self.active.items():
            for name, row in _open(rows).items():
                if name not in self.base.get(key, {}) or name in self.prior_pr.get(key, {}):
                    local.setdefault(key, {})[name] = row
        return local


def _init(db):
    db.execute("CREATE TABLE IF NOT EXISTS snapshots (scope TEXT PRIMARY KEY, records TEXT)")
    # The first prototype stored a single mutable branch list with no revision link.
    if db.execute("SELECT 1 FROM snapshots WHERE scope = 'branch'").fetchone():
        raise ValueError("This prototype journal is incompatible. Keep it for reference and rebuild the CI baseline.")


def _history(db, ci):
    _init(db)
    source = "rev:" + (ci["pr_base"] or ci["base"])
    target = "rev:" + ci["revision"]
    comparable = source != target and source == "rev:" + ci["base"]
    pair = "pair:" + json.dumps([source, target]) if comparable else None
    base, ancestors = _baseline(db, source)
    # Pending branch observations can warn, but do not prove a bug on a checked base.
    pending = _rows(db, "skipped") if not ci["pr"] else {}
    prior_pr = _rows(db, f"pr:{ci['pr']}") if ci["pr"] else {}
    latest = _rows(db, target)
    # A proposed revert must not edit an ancestor still used by the live branch.
    candidate = "revert:" + json.dumps([source, target]) if target in ancestors and source != target else target
    if source == target and ci["pr"]:
        candidate = "empty-pr:" + json.dumps([ci["pr"], source])
    if candidate != target:
        latest = _merge(latest, _rows(db, candidate))
    if source != target and (target in ancestors or _load(db, "parent:" + target)):
        # A revert or reused tree can restore an inherited warning.
        inherited, _ = _baseline(db, target, candidate=True)
        latest = _merge(inherited, latest)
    # A previous push can warn. Only the exact comparison can still fail.
    failures = _load(db, pair) if pair else {}
    for matches in failures.values():
        for row in matches.values():
            row.pop("trigger", None)  # Legacy pair rows used a separate trigger field.
    active = _merge(base, pending, prior_pr, failures, latest)
    for key, rows in active.items():
        for name, row in _open(rows).items():
            if name in base.get(key, {}):
                origin, reason = "PRE_EXISTING", "Unresolved on the target branch."
            else:
                origin, reason = "UNKNOWN", "Unresolved in an earlier check."
            rows[name] = _finding(key, row["title"], origin, reason)
    history = _History(source, target, pair, base, prior_pr, active, ancestors, failures, candidate)
    if pair:
        _reconcile(history, _load(db, "tests:" + source), _load(db, "tests:" + target))
    return history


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


def _test_history(db, source, target, report, fixes):
    """A test on a revision is evidence even when that revision changes roles."""
    old = _load(db, "tests:" + source)
    new = old if source == target else _load(db, "tests:" + target)

    def remember(history, key, test, outcome):
        results = history.setdefault(key, {})
        # Both pass and absent rule out this trigger. Keep the raw report for audit.
        if outcome == "absent":
            outcome = "pass"
        if results.setdefault(test["name"], outcome) != outcome:
            results[test["name"]] = "conflict"

    for bug in report["bugs"]:
        if test := bug.get("test"):
            remember(old, bug["key"], test, test["old"])
            remember(new, bug["key"], test, test["new"])
    for key, test in fixes:
        remember(new, key, test, test["new"])
    _store(db, "tests:" + source, old)
    _store(db, "tests:" + target, new)
    return old, new


def _fixes(report):
    for key, value in report.get("fixed", {}).items():
        for test in value if isinstance(value, list) and value else [value]:
            yield key, test


def _assess(report, history, comparable, allow_fixes, warnings):
    active = history.active
    accepted = []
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
            except ValueError as error:
                warnings.append(f"Ignored fix for {key}: {error}.")
                continue
            accepted.append((key, test))
            active[key][name] = {"fixed": True, "title": active[key][name]["title"]}
            # A private PR trigger can mask, but cannot resolve, an untested base warning.
            if "" not in active[key] and not _open(active[key]) and (prior := history.base.get(key, {}).get("")):
                active[key][""] = _finding(key, prior["title"], "PRE_EXISTING", "Unresolved on the target branch.")
    for bug in report["bugs"]:
        key, title = bug["key"], bug["title"]
        origin = bug["origin"] if comparable else "UNKNOWN"
        blocking = comparable and bug.get("test", {}).get("old") in ("pass", "absent")
        rows = active.setdefault(key, {})
        row = _finding(key, title, origin, bug["detail"], blocking)
        if test := bug.get("test"):
            rows.pop("", None)
            row["test"] = test
            rows[test["name"]] = row
        elif not _open(rows) or "" in rows:
            rows[""] = row
        else:
            # Update the explanation without inventing or replacing a test.
            inferred[key] = row
    return accepted, inferred


def _reconcile(history, old, new):
    """One conflicting test does not invalidate another independent reproduction."""
    for key, rows in history.active.items():
        failures = history.failures.get(key, {})
        for name, row in rows.items():
            before, after = old.get(key, {}).get(name), new.get(key, {}).get(name)
            if row.get("effect") == "fail":
                failures[name] = row
            if before == "pass" and after == "reproduced" and name in failures:
                rows[name] = failures[name]
            elif after == "conflict" or (before == "conflict" and not row.get("fixed")):
                failures.pop(name, None)
                detail = f"Conflicting results for {name} on the same code."
                rows[name] = _finding(key, row["title"], "UNKNOWN", detail)
        if failures:
            history.failures[key] = failures
        else:
            history.failures.pop(key, None)


def _anchor(db, source):
    if not _parent(db, source):
        tip = _load(db, "branch-tip") or None
        _store(db, "parent:" + source, {"revision": tip if tip != source else None})


def _take_proposal(db, history):
    """Once the branch contains a revert, its PR snapshot must not override later observations."""
    if history.candidate == history.target:
        return {}
    proposal = _rows(db, history.candidate)
    _store(db, history.candidate, {})
    return proposal


def _carry_forward(db, history):
    """Keep positive branch evidence for skipped successors, without advancing the tip."""
    observed = _unresolved(history.active)
    _anchor(db, history.source)
    _store(db, history.target, _merge(_rows(db, history.target), _take_proposal(db, history), observed))
    _store(db, "skipped", _merge(_rows(db, "skipped"), observed))


def _advance(db, history, *, branch):
    source, target = history.source, history.target
    if branch:
        _anchor(db, source)
        # Keep skipped observations and any warning that a reused tree would
        # otherwise lose when its old parent is replaced by this check's base.
        _store(db, target, _merge(_rows(db, "skipped"), _rows(db, target), history.local()))
        _store(db, "skipped", {})
        _store(db, "branch-tip", target)
        if source == target:
            return
    # Reusing a tree after a revert must not create a cycle in its history.
    if target not in history.ancestors and (branch or not _load(db, "parent:" + target)):
        parent = {"revision": source} if branch else {"revision": source, "proposed": True}
        _store(db, "parent:" + target, parent)
    elif branch:
        # There is no new parent link to carry discoveries made since this tree.
        _store(db, target, _merge(history.base, _rows(db, target), _take_proposal(db, history)))


def _record(db, ci, history, report, fixes, complete):
    """Keep direct evidence separate from warnings inherited via the parent."""
    source, target, active = history.source, history.target, history.active
    old, new = _test_history(db, "rev:" + ci["base"], target, report, fixes)
    _reconcile(history, old, new)
    # A matched old tree can prove a baseline input even for a no-op PR.
    if source == "rev:" + ci["base"]:
        proven = {}
        for bug in report["bugs"]:
            if bug.get("test", {}).get("old") == "reproduced":
                key = bug["key"]
                proven.setdefault(key, {})[bug["test"]["name"]] = {"title": bug["title"]}
        if proven:
            history.base = _merge(history.base, proven)
            _store(db, source, _merge(_rows(db, source), proven))
            if not _parent(db, source):
                _store(db, "skipped", _merge(_rows(db, "skipped"), proven))
    if history.pair:
        _store(db, history.pair, history.failures)
    if complete and (history.pair or not ci["pr"]):
        _advance(db, history, branch=not ci["pr"])
    observed = {}
    for key, test in fixes:
        name = test["name"]
        observed.setdefault(key, {})[name] = active[key][name]
    for bug in report["bugs"]:
        key, name = bug["key"], bug.get("test", {}).get("name", "")
        if name in active[key]:
            observed.setdefault(key, {})[name] = active[key][name]
    if ci["pr"]:
        # A test run on the PR is independent evidence, even if it also failed on the base.
        observed = _merge(observed, history.local())
        _store(db, f"pr:{ci['pr']}", _unresolved(observed))
    elif not complete:
        # There is no new parent link, even on a revert. Carry positive
        # evidence to this tree and skipped successors, never a closure or tip.
        _carry_forward(db, history)
        return
    scope = history.candidate if ci["pr"] else target
    latest = _rows(db, scope)
    for key, _ in fixes:
        # A fresh matching check supersedes this tree's earlier inference.
        # Keep any new suspicion submitted alongside the fix in observed.
        latest.get(key, {}).pop("", None)
    _store(db, scope, _merge(latest, observed))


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
        active = history.active
        warnings = [f"Project check failed: {name}." for name in failed_checks]
        if tlc_incomplete:
            warnings.append("TLC did not finish a valid candidate check.")
        elif review:
            warnings.append("The model check needs review.")
        if ci["pr"] and ci["base"] != ci["pr_base"]:
            warnings.append("The checked base differs from the PR target.")

        # A timed-out model check cannot prove a fix, but it does not invalidate
        # a reproduced regression in the real code. Invalid models stay incomplete.
        comparable = bool(history.pair) and not incomplete
        fixes, inferred = _assess(
            report,
            history,
            comparable,
            comparable and not tlc_incomplete,
            warnings,
        )
        _record(db, ci, history, report, fixes, not (incomplete or tlc_incomplete))
        bugs = _findings(active, inferred)
        verdict = "INCOMPLETE" if incomplete else _verdict(bugs, warnings, tlc_incomplete)
        result = _result(run, ci, verdict, bugs)
        if warnings:
            result["warnings"] = warnings
        text = markdown({**report, "bugs": bugs})
        if verdict == "INCOMPLETE":
            text = "INCOMPLETE\n" + (text if bugs else "")
        _stage(Path(folder), result, text + "".join(f"\nWarning: {warning}\n" for warning in warnings))
        check = db.execute("INSERT INTO checks VALUES (?, ?, ?)", (run.name, json.dumps(result), json.dumps(report)))
        _store(db, scope, dict(_identity(run, ci), check=check.lastrowid))
        db.commit()
        _publish_files(Path(folder), run)
        return result
