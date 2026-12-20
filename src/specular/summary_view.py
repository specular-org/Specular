"""Reader-facing findings for summary.md, built from records Specular already keeps.

The view combines:

- the disposition table and entry headings in ``confirmed-bugs.md``;
- the per-entry severity table in ``bug-severity.md``;
- the persistent record ``confirmation/<ID>/issue.json`` that confirmation
  writes for each impact-bearing finding (trigger, consequence, code sites and
  evidence paths); and
- the short titles, caveats, conclusion and run-wide limits in the validated
  ``.summary-findings.md`` fragment, when it exists.

Every input is optional except the disposition table. Missing pieces leave a
field empty instead of blocking the summary. Agent-written text is rendered
as inline text only: it cannot add headings, links or table cells. Links are
built here, from report paths and the report's own prior-report URLs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specular.finding_reports import (
    IMPACT_STATUSES,
    SEVERITIES,
    confirmation_entries,
    entry_anchor,
    entry_links,
    unfenced,
)

NONE = "—"  # a value that does not apply
REPORT = "confirmed-bugs.md"
# Captured output beside a reproduction test; the test itself is any other file.
OUTPUT_SUFFIXES = (".log", ".stdout", ".stderr", ".out", ".err", ".output")

_METHODS = ("Public API", "Controlled timing", "State injection", "Source timing hook")
_OTHER_STATUS = {
    "FALSE POSITIVE": "ruled out",
    "DROPPED": "already reported upstream, so not re-tested",
    "NEEDS MORE INFO": "unresolved (needs more information)",
    "PENDING REPAIR": "unresolved (waiting for a model repair)",
    "DEFERRED": "unresolved (the repair loop ran out of rounds)",
    "INCOMPLETE": "unresolved (confirmation incomplete, retry on rerun)",
    "FIXED": "fixed",
}
_ENTRY_RE = re.compile(r"(?m)^##[ \t]+(?:Bug|Entry)[ \t]+(\d+)[ \t]*:[ \t]*(.*)$")
_FRAGMENT_ITEM_RE = re.compile(
    r"^[-*+]\s+\*\*`?(?P<id>[A-Za-z0-9._-]+?)`?(?:(?:\s*[—–:]\s*|\s+-+\s+|\s+)(?P<title>.*?))?\*\*"
    r"\s*(?:[—–:-]+)?\s*Status:\s*`?(?P<status>[A-Z_ ]+?)`?(?=[.\s]|$)\.?\s*(?P<rest>.*)$"
)
_NO_LIMITS_RE = re.compile(
    r"(?i)(?:none(?: recorded)?|no (?:finding-specific|run-wide) validation limits were recorded)\.?"
)
_URL_RE = re.compile(r"https?://[^\s;,()<>\[\]]+")
_TEST_PATH_RE = re.compile(r"^repro/test_bug[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class Prior:
    """What confirmation found about an earlier report of the same defect."""

    novelty: str  # NEW, PARTIALLY KNOWN, KNOWN or UNKNOWN
    url: str | None = None
    fixed: bool | None = None


@dataclass(frozen=True)
class Finding:
    entry: int
    id: str
    status: str
    title: str
    heading: str = ""  # the entry heading's title in the report, for its anchor
    short_title: str | None = None
    caveat: str | None = None
    severity: str | None = None
    prior: Prior | None = None
    source: str = ""
    tests: tuple[str, ...] = ()
    reproduction: str | None = None

    @property
    def impact_bearing(self) -> bool:
        return self.status in IMPACT_STATUSES


@dataclass(frozen=True)
class FindingsView:
    findings: tuple[Finding, ...]
    takeaway: str | None
    limits: tuple[str, ...]

    @property
    def impact(self) -> tuple[Finding, ...]:
        ranked = [finding for finding in self.findings if finding.impact_bearing]
        return tuple(sorted(ranked, key=_rank))

    @property
    def others(self) -> tuple[Finding, ...]:
        return tuple(finding for finding in self.findings if not finding.impact_bearing)

    def count(self, *statuses: str) -> int:
        return sum(finding.status in statuses for finding in self.findings)


Reader = Callable[[Path], str]


def load(work_dir: Path, read: Reader, fragment: str | None) -> FindingsView | None:
    """Return the view, or ``None`` when the disposition table cannot be read."""
    try:
        report = read(work_dir / "confirmed-bugs.md")
    except (OSError, UnicodeError):
        return None
    rows = confirmation_entries(report)
    if rows is None:
        return None
    entries = _entries(unfenced(report))
    severities = _severities(_optional(read, work_dir / "bug-severity.md"), entry_links(report))
    items, takeaway, limits = _fragment(fragment)

    findings: list[Finding] = []
    for finding_id, row in rows.items():
        number, status = int(row.number), row.status
        if status == "FIXED":
            # A fixed finding from an earlier run is not a result of this one.
            continue
        block_title, block = entries.get(number, ("", ""))
        block = current_result(block)
        record = _issue_record(read, work_dir, finding_id) if status in IMPACT_STATUSES else {}
        short, caveat = items.get(finding_id, (None, None))
        findings.append(
            Finding(
                entry=number,
                id=finding_id,
                status=status,
                title=block_title or _text(record.get("title")) or finding_id,
                heading=block_title,
                short_title=short,
                caveat=caveat,
                severity=severities.get(finding_id),
                prior=prior_report(block) if status in IMPACT_STATUSES else None,
                source=_source(block, record, finding_id),
                reproduction=_reproduction(block) if status == "REPRODUCED" else None,
                tests=_tests(work_dir, finding_id, record) if status == "REPRODUCED" else (),
            )
        )
    return FindingsView(tuple(findings), takeaway, limits)


# ── rendering ────────────────────────────────────────────────────────────────


def display_title(finding: Finding) -> str:
    # A trailing qualifier (for example the minimum cluster size) can change applicability.
    return " ".join((finding.short_title or finding.title).split())


def is_output(path: str) -> bool:
    """Captured output of a reproduction, as opposed to the test that produced it."""
    return path.lower().endswith(OUTPUT_SUFFIXES)


_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CODE_SPAN_RE = re.compile(r"(`+).+?(?<!`)\1(?!`)")
_LINK_TARGET_RE = re.compile(r"\]\((<[^>\n]*>|[^)\s]+)\)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def map_prose(text: str, change: Callable[[str], str]) -> str:
    """Apply ``change`` to Markdown text outside fenced code and inline code.

    Commands in code are copied and run as written, so they keep their paths.
    """
    lines: list[str] = []
    fence: str | None = None
    for line in text.split("\n"):
        marker = _FENCE_RE.match(line)
        if marker is not None:
            char = marker.group(1)[0]
            if fence is None:
                fence = char
            elif fence == char:
                fence = None
            lines.append(line)
            continue
        if fence is not None:
            lines.append(line)
            continue
        pieces: list[str] = []
        start = 0
        for span in _CODE_SPAN_RE.finditer(line):
            pieces += [change(line[start : span.start()]), span.group(0)]
            start = span.end()
        pieces.append(change(line[start:]))
        lines.append("".join(pieces))
    return "\n".join(lines)


def absolute_links(text: str, root: Path) -> str:
    """Point relative link targets at ``root``, for a copy of a report kept outside it.

    Absolute targets, anchors and URLs are unchanged, so applying it twice is stable.
    """

    def anchor(match: re.Match[str]) -> str:
        target = match.group(1)
        inner = target[1:-1] if target.startswith("<") else target
        if not inner or inner.startswith(("/", "#")) or _SCHEME_RE.match(inner):
            return match.group(0)
        return f"](<{root.absolute().as_posix()}/{inner}>)"

    return map_prose(text, lambda prose: _LINK_TARGET_RE.sub(anchor, prose))


def entry_link(finding: Finding, label: str | None = None) -> str:
    """A link from a file beside the report to the finding's entry in it."""
    return f"[{_cell(label or finding.id)}]({REPORT}#{entry_anchor(finding.entry, finding.heading)})"


def headline(view: FindingsView) -> str:
    confirmed = view.count("REPRODUCED")
    if confirmed == 0:
        return "no confirmed bugs"
    return f"{confirmed} confirmed {'bug' if confirmed == 1 else 'bugs'}"


# Presentation order is independent of the order in the confirmation report.
_GROUPS = (
    ("NEW", "Newly identified bugs", "newly identified"),
    ("PARTIALLY KNOWN", "Partially known bugs", "partially known"),
    ("KNOWN-unfixed", "Previously reported, unfixed bugs", "reported upstream but unfixed"),
    ("UNKNOWN", "Bugs with unknown prior-report status", "with unknown prior-report status"),
    ("KNOWN-fixed", "Already fixed upstream", "already fixed upstream"),
)


def novelty(prior: Prior | None) -> str:
    if prior is None:
        return "UNKNOWN"
    if prior.novelty != "KNOWN":
        return prior.novelty
    if prior.fixed is None:
        return "UNKNOWN"
    return "KNOWN-fixed" if prior.fixed else "KNOWN-unfixed"


def render(view: FindingsView) -> list[str]:
    """Group only reproduced bugs by novelty. Others keep their own status."""
    lines: list[str] = []
    confirmed: dict[str, list[Finding]] = {}
    hidden: list[Finding] = []
    for finding in view.impact:
        if finding.status == "REPRODUCED":
            confirmed.setdefault(novelty(finding.prior), []).append(finding)
        else:
            hidden.append(finding)

    if confirmed:
        counts = " · ".join(f"{len(confirmed[key])} {label}" for key, _, label in _GROUPS if key in confirmed)
        lines += [f"**{counts}**", ""]
        ratings = [f.severity for group in confirmed.values() for f in group]
        if all(rating in SEVERITIES for rating in ratings):
            lines += [" · ".join(f"{ratings.count(tier)} {tier}" for tier in SEVERITIES if tier in ratings), ""]
    if view.takeaway:
        lines += [_inline(view.takeaway), ""]
    for key, heading, _ in _GROUPS:
        if key in confirmed:
            lines += [f"## {heading}", "", *_bug_table(confirmed[key])]

    if hidden:
        lines += ["## Other findings", "", "| ID | Status | Severity | Finding | Limitation |", "|---|---|---|---|---|"]
        for finding in hidden:
            masked = finding.status == "MASKED"
            status = "Masked" if masked else "Environment limited"
            limit = finding.caveat or ("Impact currently masked" if masked else "Could not reproduce here")
            lines.append(
                f"| {entry_link(finding)} | {status} | {finding.severity or NONE} | "
                f"{_cell(display_title(finding))} | {_cell(limit)} |"
            )
        lines.append("")
    if view.others:
        lines += ["## Other results", ""]
        groups: dict[str, list[Finding]] = {}
        for finding in view.others:
            groups.setdefault(_OTHER_STATUS.get(finding.status, finding.status.lower()), []).append(finding)
        for label, members in groups.items():
            lines.append(f"- {len(members)} {label} — " + ", ".join(entry_link(finding) for finding in members))
        lines.append("")

    if view.limits:
        lines += ["## Validation limits", ""]
        lines += [f"- {_inline(limit)}" for limit in view.limits]
        lines.append("")
    return lines


def candidate_counts(view: FindingsView) -> str:
    total = len(view.findings)
    by_source = {
        label: sum(finding.source == label for finding in view.findings) for label in ("model checking", "code review")
    }
    parts = [f"{count} from {label}" for label, count in by_source.items() if count]
    detail = f" ({', '.join(parts)})" if parts else ""
    return f"{total} candidate {'finding' if total == 1 else 'findings'} reviewed{detail}."


def _bug_table(findings: list[Finding]) -> list[str]:
    columns = ["ID", "Severity", "Finding", "Reproduction"]
    tests = any(f.tests for f in findings)
    references = any(f.prior and f.prior.novelty in {"KNOWN", "PARTIALLY KNOWN"} for f in findings)
    if tests:
        columns.append("Test")
    if references:
        columns.append("Prior report")
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for finding in findings:
        evidence = " · ".join(part for part in (finding.reproduction, finding.caveat) if part)
        cells = [entry_link(finding), finding.severity or NONE, _cell(display_title(finding)), _cell(evidence or NONE)]
        if tests:
            cells.append(_test_link(finding))
        if references:
            cells.append(_prior_label(finding.prior))
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _test_link(finding: Finding) -> str:
    """Link the test a developer would run first, a runner script when there is one, by its name.

    The entry's Files line in the report lists the rest.
    """
    if not finding.tests:
        return NONE
    first = next((path for path in finding.tests if path.endswith(".sh")), finding.tests[0])
    name = first.rsplit("/", 1)[-1].removeprefix(f"test_bug{finding.id}_")
    return f"[{_cell(name)}](<{first}>)"


def _prior_label(prior: Prior | None) -> str:
    if prior is None or prior.novelty == "UNKNOWN":
        return NONE
    if prior.novelty == "NEW":
        return "None found"
    partial = prior.novelty == "PARTIALLY KNOWN"
    label = "Partly reported" if partial else "Reported"
    if prior.url:
        match = re.search(r"github\.com/[^/\s]+/[^/\s]+/(?:issues|pull)/(\d+)", prior.url)
        label = f"[#{match.group(1)}](<{prior.url}>)" if match else f"[{label}](<{prior.url}>)"
        if partial and match:
            label += " · Partly reported"
    if prior.fixed is True:
        return f"{label} · Fixed"
    if prior.fixed is False:
        return f"{label} · Unfixed"
    return label


def current_result(block: str) -> str:
    """Earlier repair evidence cannot supply a missing result in the latest round."""
    return re.split(
        r"(?m)^(?:## Phase 4 confirmation after repair round \d+|Result after repair round \d+:)[ \t]*$", block
    )[-1]


def _reproduction(block: str) -> str | None:
    """Read only the latest confirmation's explicit, successful trial rows.

    Control runs and earlier attempts cannot establish the method used to
    reproduce the defect. Older reports still have their narrative caveats.
    """
    # Later headings contain checklists, controls or historical results.
    sections = re.split(r"(?im)^#{2,6} Reproduction[ \t]*$", block)
    if len(sections) == 1:
        return None
    results = re.split(r"(?m)^#{1,6} ", sections[-1], maxsplit=1)[0]
    tables = re.findall(
        r"(?m)^\| *Method *\| *Reproduced *\|[ \t]*\n"
        r"\| *:?-{3,}:? *\| *:?-{3,}:? *\|[ \t]*\n((?:^\|.*\|[ \t]*(?:\n|$))+)",
        results,
    )
    if len(tables) != 1:
        return None
    batches: dict[str, list[str]] = {}
    successful: set[str] = set()
    for line in tables[0].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2 or cells[0] not in _METHODS:
            continue
        method, result = cells
        if result == "Yes":
            successful.add(method)
        elif match := re.fullmatch(r"(0|[1-9]\d{0,8})/([1-9]\d{0,8})", result):
            hits, trials = int(match[1]), int(match[2])
            if hits <= trials:
                batches.setdefault(method, []).append(result)
                if hits:
                    successful.add(method)
    for method in _METHODS:
        if method in successful:
            counts = ", ".join(batches.get(method, []))
            return f"{method} · {counts}" if counts else method
    return None


def _entries(report: str) -> dict[int, tuple[str, str]]:
    matches = list(_ENTRY_RE.finditer(report))
    entries: dict[int, tuple[str, str]] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(report)
        entries.setdefault(int(match.group(1)), (match.group(2).strip(), report[match.end() : end]))
    return entries


def _severities(text: str | None, links: dict[str, str]) -> dict[str, str]:
    if not text:
        return {}
    severities: dict[str, str] = {}
    in_table = False
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not line.lstrip().startswith("|"):
            in_table = False
            continue
        if len(cells) >= 4 and cells[:4] == ["Entry", "Finding", "Status", "Severity"]:
            in_table = True
            continue
        if in_table and len(cells) >= 4 and cells[0].isdigit() and cells[3] in SEVERITIES:
            severities.setdefault(links.get(cells[1], cells[1]), cells[3])
    return severities


def _fragment(fragment: str | None) -> tuple[dict[str, tuple[str | None, str | None]], str | None, tuple[str, ...]]:
    """Short title and caveat per finding ID, the opening sentences, and the run-wide limits."""
    if not fragment:
        return {}, None, ()
    findings = re.search(r"(?m)^## Findings\s*$", fragment)
    limits = re.search(r"(?m)^## Validation limits\s*$", fragment)
    if findings is None or limits is None:
        return {}, None, ()
    takeaway = " ".join(fragment[: findings.start()].split()) or None
    items: dict[str, tuple[str | None, str | None]] = {}
    for line in _bullets(fragment[findings.end() : limits.start()]):
        match = _FRAGMENT_ITEM_RE.match(line)
        if match is None:
            continue
        title = " ".join((match.group("title") or "").split()) or None
        caveat = re.search(r"Caveat:\s*(.*?)\s*$", match.group("rest"))
        # Earlier classifiers used Evidence for the same finding-specific qualifications.
        if not caveat:
            caveat = re.search(r"Evidence:\s*(.*?)\s*$", match.group("rest"))
        items[match.group("id")] = (title, caveat.group(1).rstrip(".").strip() or None if caveat else None)
    limits_text = fragment[limits.end() :]
    limit_lines = [re.sub(r"^[-*+]\s+", "", line) for line in _bullets(limits_text)]
    if not limit_lines:
        limit_lines = [" ".join(limits_text.split())]
    return items, takeaway, tuple(line for line in limit_lines if line and not _NO_LIMITS_RE.fullmatch(line))


def _bullets(text: str) -> list[str]:
    """Top-level list items, each joined into one line with its wrapped continuation lines."""
    items: list[str] = []
    for line in text.splitlines():
        if re.match(r"^[ ]{0,3}[-*+]\s+\S", line):
            items.append(line.strip())
        elif items and line.strip() and line[:1].isspace():
            items[-1] += " " + line.strip()
        elif not line.strip() and items:
            continue
    return items


def reproduction_files(work_dir: Path, finding_id: str) -> list[Path]:
    """Collect just this finding's test files and logs, without following symlinks."""
    directory = work_dir / "repro"
    prefix = f"test_bug{finding_id}_"
    try:
        if work_dir.is_symlink() or directory.is_symlink() or not directory.is_dir():
            return []
        return sorted(
            path
            for path in directory.iterdir()
            if path.name.startswith(prefix) and not path.is_symlink() and path.is_file()
        )
    except OSError:
        return []


def _tests(work_dir: Path, finding_id: str, record: dict[str, object]) -> tuple[str, ...]:
    """Prefer the recorded tests. Legacy reports may have tests but no issue record."""
    available = [
        f"repro/{p.name}"
        for p in reproduction_files(work_dir, finding_id)
        if not is_output(p.name) and _TEST_PATH_RE.fullmatch(f"repro/{p.name}")
    ]
    cited = [path for path in _evidence_paths(record.get("evidence")) if path in available]
    return tuple(cited or available)


def _issue_record(read: Reader, work_dir: Path, finding_id: str) -> dict[str, object]:
    text = _optional(read, work_dir / "confirmation" / finding_id / "issue.json")
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict) or data.get("id") not in (None, finding_id):
        return {}
    return data


def prior_report(block: str) -> Prior | None:
    """The entry's last Novelty claim: NEW, PARTIALLY KNOWN with its citation, or KNOWN with its citation and fix status."""
    claims = re.findall(r"(?im)^\s*-?\s*\*\*Novelty\*\*:\s*([^\r\n]+)", block)
    if not claims:
        return None
    claim = claims[-1]
    match = re.match(r"\s*(NEW|KNOWN|UNKNOWN|PARTIALLY[ -]KNOWN)(?:-(fixed|unfixed))?\b", claim, re.IGNORECASE)
    if match is None:
        return None
    novelty = match.group(1).upper().replace("-", " ")
    if novelty in {"NEW", "UNKNOWN"}:
        return Prior(novelty)
    # A URL in backticks, bold or at a sentence end must not keep that punctuation.
    urls = [url.rstrip("`*_.'\"!?") for url in _URL_RE.findall(claim)]
    url = next((u for u in urls if re.search(r"/(?:issues|pull)/\d+$", u)), urls[0] if urls else None)
    if novelty == "PARTIALLY KNOWN":
        # Confirmation counts a partial claim without a citation as UNKNOWN; so does the summary.
        return Prior(novelty, url) if re.search(r"(?i)cite:\s*\S", claim) else Prior("UNKNOWN")
    state = (match.group(2) or "").lower()
    if not state:
        stated = re.search(r"(?i)fix[- ]status:\s*([a-z-]+)", claim)
        state = stated.group(1).lower() if stated else ""
    fixed = True if state == "fixed" else False if state in {"unfixed", "open", "not-fixed"} else None
    if fixed:
        url = next((u for u in urls if re.search(r"/pull/\d+$", u)), url)
    return Prior("KNOWN", url, fixed)


def _source(block: str, record: dict[str, object], finding_id: str) -> str:
    claims = re.findall(r"(?im)^\s*-\s*\*\*Source\*\*:\s*([^\r\n]+)", block)
    source = claims[-1].strip() if claims else _text(record.get("source")) or ""
    lowered = source.lower()
    if lowered.startswith(("mc", "model")) or (not lowered and finding_id.startswith("MC-")):
        return "model checking"
    if lowered.startswith(("code review", "code-review", "cr")) or (not lowered and finding_id.startswith("CR-")):
        return "code review"
    return ""


def _evidence_paths(value: object) -> list[str]:
    paths: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict) and isinstance(item.get("path"), str):
            paths.append(item["path"])
    return paths


def _optional(read: Reader, path: Path) -> str | None:
    try:
        return read(path)
    except (OSError, UnicodeError):
        return None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _rank(finding: Finding) -> tuple[int, int, int]:
    severity = SEVERITIES.index(finding.severity) if finding.severity in SEVERITIES else len(SEVERITIES)
    return severity, ("REPRODUCED", "ENV_LIMITED", "MASKED").index(finding.status), finding.entry


def _inline(text: str) -> str:
    """One line of reader text: no raw HTML, links, headings or table breaks."""
    one_line = " ".join(text.split())
    return one_line.replace("\\", "\\\\").replace("<", "&lt;").replace("[", "\\[").replace("]", "\\]")


def _cell(text: str) -> str:
    return _inline(text).replace("|", "\\|")
