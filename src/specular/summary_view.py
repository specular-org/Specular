"""Reader-facing reports built from the full internal records.

The view combines:

- the disposition table and entry headings in ``.confirmed-bugs.md``;
- the per-entry severity table in ``.bug-severity.md``;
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
    CLASSIFICATION,
    CONFIRMATION,
    IMPACT_STATUSES,
    SEVERITIES,
    confirmation_entries,
    entry_anchor,
    entry_links,
    heading_anchor,
    record_path,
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
    label: str = ""
    legacy: bool = False
    reasoning: str | None = None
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
    def bugs(self) -> tuple[Finding, ...]:
        """Only these entries have a bug number, in confirmation order."""
        return tuple(f for f in self.findings if f.status == "REPRODUCED")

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
    path = record_path(work_dir, CONFIRMATION)
    try:
        report = read(path)
    except (OSError, UnicodeError):
        return None
    ratings = _optional(read, record_path(work_dir, CLASSIFICATION))
    return from_records(work_dir, read, report, ratings, fragment, legacy=path.name == REPORT)


def from_records(
    work_dir: Path,
    read: Reader | None,
    report: str,
    ratings: str | None = None,
    fragment: str | None = None,
    *,
    legacy: bool = False,
) -> FindingsView | None:
    """Assign public numbers before sorting. The index passes no reader to skip evidence lookups."""
    rows = confirmation_entries(report)
    if rows is None:
        return None
    entries = _entries(unfenced(report))
    severities = _severities(ratings, entry_links(report)) if ratings else {}
    items, takeaway, limits = _fragment(fragment)

    labels: dict[str, str] = {}
    bugs = others = 0
    for fid, row in rows.items():
        if row.status == "REPRODUCED":
            bugs += 1
            labels[fid] = f"Bug {bugs}"
        elif row.status != "FIXED":
            others += 1
            labels[fid] = f"Finding {others}"

    findings: list[Finding] = []
    for finding_id, label in labels.items():
        row = rows[finding_id]
        number, status = int(row.number), row.status
        block_title, block = entries.get(number, ("", ""))
        block = current_result(block)
        record = _issue_record(read, work_dir, finding_id) if read and status in IMPACT_STATUSES else {}
        short, caveat = items.get(finding_id, (None, None))
        rating, reason = severities.get(finding_id, (None, None))
        findings.append(
            Finding(
                entry=number,
                id=finding_id,
                status=status,
                title=_references(_clean_title(block_title or _text(record.get("title")) or label, finding_id), labels),
                heading=block_title,
                short_title=_references(_clean_title(short, finding_id), labels) if short else None,
                caveat=_references(caveat, labels) if caveat else None,
                severity=rating,
                reasoning=_references(reason, labels) if reason else None,
                label=label,
                legacy=legacy,
                prior=prior_report(block) if status in IMPACT_STATUSES else None,
                reproduction=(
                    "Previously reproduced" if "historical conclusion reused" in block else _reproduction(block)
                )
                if status == "REPRODUCED"
                else None,
                tests=_tests(work_dir, finding_id, record) if read and status == "REPRODUCED" else (),
            )
        )
    return FindingsView(
        tuple(findings),
        _references(takeaway, labels) if takeaway else None,
        tuple(_references(limit, labels) for limit in limits),
    )


# ── rendering ────────────────────────────────────────────────────────────────


def display_title(finding: Finding) -> str:
    """Keep conditions affecting applicability, including those at the end."""
    return finding.short_title or finding.title


def _clean_title(value: str, fid: str) -> str:
    title = " ".join(value.split())
    if title.startswith(fid) and (len(title) == len(fid) or title[len(fid)] in " :—–"):
        title = title[len(fid) :].lstrip(" :—–")
    return title or "See reproduction details"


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


def _bug_heading(finding: Finding) -> str:
    # The classifier can shorten a title later. The heading and anchor always
    # use the title from confirmation so that links work even without ratings.
    return f"{finding.label}: {_inline(finding.title)}"


def entry_link(finding: Finding, *, local: bool = False) -> str:
    """Use one display number across all reports. Existing archives keep their entry anchors."""
    label = finding.label or f"Finding {finding.entry}"
    if finding.legacy:
        anchor = entry_anchor(finding.entry, finding.heading)
    elif finding.status == "REPRODUCED":
        anchor = heading_anchor(_bug_heading(finding))
    else:
        return f"[{label}](index.md#evidence-by-finding)"
    return f"[{label}]({'' if local else REPORT}#{anchor})"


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
            lines.append(f"- {label.capitalize()} — " + ", ".join(entry_link(finding) for finding in members))
        lines.append("")

    if view.limits:
        lines += ["## Validation limits", ""]
        lines += [f"- {_inline(limit)}" for limit in view.limits]
        lines.append("")
    return lines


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
        evidence = _reproduction_cell(finding)
        cells = [entry_link(finding), finding.severity or NONE, _cell(display_title(finding)), _cell(evidence or NONE)]
        if tests:
            cells.append(_test_link(finding))
        if references:
            cells.append(_prior_label(finding.prior))
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _reproduction_cell(finding: Finding) -> str:
    return " · ".join(part for part in (finding.reproduction, finding.caveat) if part) or "Reproduced"


def _bug_details(body: str, labels: dict[str, str]) -> str:
    """Show the current explanation and exact commands. Keep worker notes in the record."""
    body = current_result(body)
    lines: list[str] = []
    fence = ""
    skip_level = 0
    for line in body.splitlines():
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            if not skip_level:
                lines.append(line)
            continue
        if marker := _FENCE_RE.match(line):
            fence = marker[1]
            if not skip_level:
                lines.append(line)
            continue
        if heading := re.match(r"^(#{2,6})\s+(.+)", line):
            level = len(heading[1])
            if level <= skip_level:
                skip_level = 0
            if not skip_level and heading[2].strip().lower() in {
                "supporting evidence",
                "developer intent",
                "developer intent investigation",
                "checklist",
                "model checking",
                "debate addendum",
                "validation limits",
            }:
                skip_level = level
        if skip_level or re.match(
            r"(?i)^\s*[-*]?\s*(?:\*\*)?(?:Finding ID|Status|Title|Source|Novelty|Files|Persistence|Debate|Transcript|Repair request)(?:\*\*)?:",
            line,
        ):
            continue
        if line.startswith("- **Location**:"):
            line = line.removeprefix("- ")
        if re.match(r"^#{2,6}\s+(MC|CR)-", line):
            continue
        lines.append(line)

    text = "\n".join(lines).strip()
    if text == "---" or text.endswith("\n---"):
        text = text.removesuffix("---").rstrip()
    return _references(text, labels)


def _references(text: str, labels: dict[str, str]) -> str:
    """Replace references in prose, leaving literal commands and evidence paths intact."""

    def public_name(match: re.Match[str]) -> str:
        return labels.get(match[0], match[0])

    return map_prose(text, lambda prose: re.sub(r"(?<![\w/.-])(?:MC|CR)-[\w-]+(?![\w/-])", public_name, prose))


def render_confirmation(name: str, report: str, view: FindingsView) -> str:
    """The public bug list and its details contain only demonstrated consequences."""
    bugs = view.bugs
    lines = [f"# Confirmed bugs — {_inline(name)}", ""]
    incomplete = view.count("INCOMPLETE", "PENDING REPAIR") > 0
    if not bugs:
        message = (
            "Confirmation is incomplete and no bugs have been confirmed yet."
            if incomplete
            else "No bugs were confirmed in this revision."
        )
        return "\n".join([*lines, message, ""])
    fixed = sum(novelty(f.prior) == "KNOWN-fixed" for f in bugs)
    suffix = f", including {fixed} already fixed upstream" if fixed else ""
    scope = "so far" if incomplete else "in this revision"
    show_test = any(f.tests for f in bugs)
    lines += [
        f"Specular confirmed {len(bugs)} {'bug' if len(bugs) == 1 else 'bugs'} {scope}{suffix}.",
        "",
        "| Bug | What happens | Reproduction |" + (" Test |" if show_test else ""),
        "|---|---|---|" + ("---|" if show_test else ""),
    ]
    for f in bugs:
        row = f"| {entry_link(f, local=True)} | {_cell(display_title(f))} | {_cell(_reproduction_cell(f))} |"
        lines.append(row + (f" {_test_link(f)} |" if show_test else ""))
    labels = {f.id: f.label for f in view.findings}
    entries = _entries(report)
    for f in bugs:
        lines += ["", f"## {_bug_heading(f)}", ""]
        if f.prior and f.prior.novelty in {"KNOWN", "PARTIALLY KNOWN"}:
            lines += [f"**Prior report** · {_prior_label(f.prior)}", ""]
        details = _bug_details(entries.get(f.entry, ("", ""))[1], labels)
        if details:
            lines.append(details)
        if f.tests:
            lines += ["", f"**Reproduction test** · {_test_link(f)}"]
    return "\n".join(lines).rstrip() + "\n"


def render_severity(name: str, view: FindingsView) -> str:
    """Only confirmed bugs contribute to the public distribution."""
    bugs = view.bugs
    lines = [f"# Bug severity — {_inline(name)}", ""]
    if not bugs:
        return "\n".join([*lines, "No confirmed bugs to rate.", ""])
    ratings = [f.severity or "unassessed" for f in bugs]
    parts = [
        f"{ratings.count(t)} {'is' if ratings.count(t) == 1 else 'are'} {t}"
        for t in (*SEVERITIES, "unassessed")
        if t in ratings
    ]
    if len(parts) == 1:
        sentence = (
            f"All {len(bugs)} confirmed bugs are {ratings[0]}."
            if len(bugs) > 1
            else f"The confirmed bug is {ratings[0]}."
        )
    else:
        sentence = f"Of the {len(bugs)} confirmed bugs, {', '.join(parts[:-1])} and {parts[-1]}."
    lines += [
        sentence,
        "",
        "| Bug | What happens | Reproduction | Severity | Why it matters |",
        "|---|---|---|---|---|",
    ]
    for f in bugs:
        lines.append(
            f"| {entry_link(f)} | {_cell(display_title(f))} | {_cell(_reproduction_cell(f))} | "
            f"{f.severity or 'Unassessed'} | {_cell(f.reasoning or NONE)} |"
        )
    return "\n".join(lines) + "\n"


def _test_link(finding: Finding) -> str:
    """Link the test a developer would run first, a runner script when there is one, by its name.

    The output index lists the remaining files.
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


def _severities(text: str | None, links: dict[str, str]) -> dict[str, tuple[str | None, str]]:
    if not text:
        return {}
    severities: dict[str, tuple[str | None, str]] = {}
    in_table = False
    for line in text.splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"), maxsplit=4)]
        if not line.lstrip().startswith("|"):
            in_table = False
            continue
        if len(cells) >= 4 and cells[:4] == ["Entry", "Finding", "Status", "Severity"]:
            in_table = True
            continue
        if in_table and len(cells) == 5 and cells[0].isdigit():
            rating = cells[3] if cells[3] in SEVERITIES else None
            severities.setdefault(links.get(cells[1], cells[1]), (rating, cells[4].replace(r"\|", "|")))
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
