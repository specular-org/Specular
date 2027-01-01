"""The bugs that were reported before, from the record of the PR workflow (`workflow/bug_records.py`)."""

import json
import re
from contextlib import closing
from pathlib import Path

import bug_records

UNTOUCHED = "Unresolved on the target branch."  # how the record writes a bug that a check did not look at


def listed(ci):
    """The open bugs on record, one line each, for a session that looks for new ones."""
    with closing(bug_records._connect(ci)) as db:
        history = bug_records._history(db, ci)
    lines = []
    for key, rows in sorted(bug_records._merge(history.reviewed, history.active).items()):
        if opened := bug_records._open(rows):
            inputs = ", ".join(name for name in opened if name)
            title = " ".join(next(iter(opened.values()))["title"].split())
            lines.append(f"- `{key}`: {title}" + (f" Inputs: {inputs}" if inputs else ""))
    return "\n".join(lines) + "\n" if lines else ""


def mark(run):
    """Say in bugs.md which bugs were reported before this run. Those that it has nothing new about are only counted."""
    path, rows = run / "bugs.md", {}
    for bug in json.loads((run / "ci-bugs.json").read_text())["bugs"]:
        rows.setdefault(bug["id"], []).append(bug)
    before = {name for name, bugs in rows.items() if all(bug.get("reported_before") for bug in bugs)}
    quiet = {name for name in before if all(bug["detail"].startswith(UNTOUCHED) for bug in rows[name])}
    head, *entries = re.split(r"\n\n(?=\d+\. \*\*)", path.read_text())
    shown, count, rest = [], 0, ""
    for entry in entries:
        name = re.search(r"\(`([\w-]+)`(?:, reported before)?\)  \n", entry)
        if name and name[1] in quiet:
            count += 1
            rest = entry.partition("\n\n")[2]  # the last entry is followed by the notes
            continue
        if name and name[1] in before:
            entry = entry.replace(f"(`{name[1]}`)", f"(`{name[1]}`, reported before)", 1)
        shown.append(re.sub(r"^\d+", str(len(shown) + 1), entry))
        rest = ""
    if count:
        older = f"{count} older bugs are" if count > 1 else "1 older bug is"
        head += f"\n\n{older} still on record, and this run has nothing new about them. See `ci-bugs.json`."
    path.write_text("\n\n".join([head, *shown, *([rest] if rest else [])]).rstrip("\n") + "\n")


def findings(spec):
    """What the Specular run found that made the model in SPEC: from findings.json, or from bug-report.md without it."""
    path = next((spec / name for name in ("findings.json", "bug-report.md") if (spec / name).is_file()), None)
    if path is None:
        return []
    if path.suffix == ".json":
        rows = json.loads(path.read_text())["findings"]
    else:
        heading = r"(?mi)^##+ +\W*((?:bug|finding|mc|cr)[ #_-]*(?:[a-z]+-)?\d+)\b\W*(\S.*)$"
        rows = [{"id": m[1], "title": m[2]} for m in re.finditer(heading, path.read_text())]
    bugs = {}
    for row in rows:
        title = " ".join(row["title"].replace("**", "").split())
        code = row.get("affected_code") or ""
        code = str(code if isinstance(code, str) else code[0])
        name = re.search(r"([\w-]+)\.\w+", code)
        place = re.sub(r"[^a-z0-9_]+", "-", (name[1] if name else "model").lower())
        key = f"{place}:{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:100].rstrip('-')}"
        if key in bugs:
            key += "-" + re.sub(r"[^a-z0-9]+", "-", str(row["id"]).lower())
        detail = f"{row['id']} in {path.name}." + (f" {code}." if code else "")
        bugs[key] = {"key": key, "title": title, "origin": "PRE_EXISTING", "detail": detail}
    return list(bugs.values())


def is_empty(ci):
    """True before the first check of the target branch."""
    with bug_records.starting(ci) as db:
        return not bug_records._load(db, "branch-tip")


def start(directory, revision, spec):
    """Begin the record with the findings of the starting model in REVISION, so that no update reports them as new."""
    bugs = findings(spec)
    ci = bug_records.context(directory, revision, revision, None, None)
    run = Path(ci["directory"]) / "import"
    run.mkdir(parents=True, exist_ok=True)
    bug_records.begin(run, ci)
    # Without a test they stay unverified and cannot fail a check.
    bug_records.publish(run, ci, {"bugs": bugs}, review=False)
    return len(bugs)
