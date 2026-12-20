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

TITLE_LIMIT = 90  # characters of a long title shown when the agent gave no short one
NONE = "—"  # a value that does not apply
REPORT = "confirmed-bugs.md"
# Captured output beside a reproduction test; the test itself is any other file.
OUTPUT_SUFFIXES = (".log", ".stdout", ".stderr", ".out", ".err", ".output")

IMPACT_STATUSES = ("REPRODUCED", "ENV_LIMITED", "MASKED")
_SEVERITIES = ("Critical", "High", "Medium", "Low")
_REPORT_STATUSES = (
    "PENDING REPAIR",
    "FALSE POSITIVE",
    "NEEDS MORE INFO",
    "ENV_LIMITED",
    "REPRODUCED",
    "INCOMPLETE",
    "DEFERRED",
    "DROPPED",
    "FIXED",
    "MASKED",
)
_SHORT_STATUS = {
    "REPRODUCED": "Confirmed",
    "ENV_LIMITED": "Likely",
    "MASKED": "Masked",
}
_HIDDEN_STATUS = {
    "ENV_LIMITED": "likely, but this environment could not run the full scenario",
    "MASKED": "real, but another mechanism currently hides its effect",
}
_OTHER_STATUS = {
    "FALSE POSITIVE": "ruled out (not a bug)",
    "DROPPED": "already reported upstream, so not re-tested",
    "NEEDS MORE INFO": "unresolved (needs more information)",
    "PENDING REPAIR": "unresolved (waiting for a model repair)",
    "DEFERRED": "unresolved (the repair loop ran out of rounds)",
    "INCOMPLETE": "unresolved (confirmation did not finish; a rerun retries it)",
    "FIXED": "fixed",
}
_TABLE_HEADER = "| Entry | Finding | Status | Counts as final bug? |"
_ENTRY_RE = re.compile(r"(?m)^##\s+(?:Bug|Entry)\s+(\d+)\s*:\s*(.*)$")
_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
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

    novelty: str  # NEW, KNOWN or UNKNOWN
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
    rows = _disposition_rows(report)
    if rows is None:
        return None
    entries = _entries(report)
    severities = _severities(_optional(read, work_dir / "bug-severity.md"))
    items, takeaway, limits = _fragment(fragment)

    findings: list[Finding] = []
    for number, finding_id, status in rows:
        if status == "FIXED":
            # A fixed finding from an earlier run is not a result of this one.
            continue
        block_title, block = entries.get(number, ("", ""))
        record = _issue_record(read, work_dir, finding_id) if status in IMPACT_STATUSES else {}
        short, caveat = items.get(finding_id, (None, None))
        findings.append(
            Finding(
                entry=number,
                id=finding_id,
                status=status,
                title=_text(record.get("title")) or block_title or finding_id,
                heading=block_title,
                short_title=short,
                caveat=caveat,
                severity=severities.get(finding_id),
                prior=_prior(block) if status in IMPACT_STATUSES else None,
                source=_source(block, record, finding_id),
                tests=tuple(
                    path
                    for path in _evidence_paths(record.get("evidence"))
                    if _TEST_PATH_RE.fullmatch(path) and not is_output(path)
                ),
            )
        )
    return FindingsView(tuple(findings), takeaway, limits)


# ── rendering ────────────────────────────────────────────────────────────────


def short_title(title: str, limit: int = TITLE_LIMIT) -> str:
    """One line, cut at a word boundary so a table stays readable; full titles appear elsewhere."""
    one_line = " ".join(title.split())
    if len(one_line) <= limit:
        return one_line
    return one_line[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:(") + "…"


def display_title(finding: Finding) -> str:
    """The agent's short title, else the report's; cut to fit either way (older agents wrote long ones)."""
    return short_title(finding.short_title or finding.title)


def status_label(status: str) -> str:
    """The plain result name a reader sees for one disposition."""
    if status in _SHORT_STATUS:
        return _SHORT_STATUS[status]
    label = _OTHER_STATUS.get(status, status.lower())
    return label[:1].upper() + label[1:]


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


def entry_anchor(number: int, title: str) -> str:
    """The anchor GitHub and common previews give the report heading ``## Entry N: title``.

    Lowercase the rendered text, drop punctuation other than ``-`` and ``_``, and
    turn each space into ``-`` (repeated hyphens are kept).
    """
    text = re.sub(r"\\(.)", r"\1", f"Entry {number}: {' '.join(title.split())}").strip().lower()
    return "".join(ch for ch in text if ch.isalnum() or ch in " -_").replace(" ", "-")


def entry_link(finding: Finding, label: str | None = None) -> str:
    """A link from a file beside the report to the finding's entry in it."""
    return f"[{_cell(label or finding.id)}]({REPORT}#{entry_anchor(finding.entry, finding.heading)})"


def headline(view: FindingsView) -> str:
    confirmed = view.count("REPRODUCED")
    if confirmed == 0:
        return "no confirmed bugs"
    return f"{confirmed} confirmed {'bug' if confirmed == 1 else 'bugs'}"


def render(view: FindingsView) -> list[str]:
    """Lines from the severity line through the validation limits."""
    lines: list[str] = []
    counts = _counts_line(view)
    if counts:
        lines += [counts, ""]
    if view.takeaway:
        lines += [_inline(view.takeaway), ""]

    confirmed = [finding for finding in view.impact if finding.status == "REPRODUCED"]
    lines += ["## Bugs", ""]
    lines += _bug_table(confirmed) if confirmed else ["No bugs were confirmed.", ""]

    hidden = [finding for finding in view.impact if finding.status != "REPRODUCED"]
    if hidden:
        lines += ["## Other defects", ""]
        for finding in hidden:
            severity = f" · {finding.severity}" if finding.severity else ""
            caveat = f" {_inline(_sentence(finding.caveat))}" if finding.caveat else ""
            lines.append(
                f"- {entry_link(finding)}{severity} — {_inline(_sentence(display_title(finding)))} "
                f"Status: {_HIDDEN_STATUS[finding.status]}.{caveat}"
            )
        lines.append("")

    others = view.others
    if others:
        lines += ["## Other results", ""]
        groups: dict[str, list[Finding]] = {}
        for finding in others:
            groups.setdefault(status_label(finding.status), []).append(finding)
        for label, members in groups.items():
            lines.append(f"- {label}: " + ", ".join(entry_link(finding) for finding in members))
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


def _counts_line(view: FindingsView) -> str:
    """Severity of the confirmed bugs and how many were already known; the title has the total."""
    confirmed = [finding for finding in view.findings if finding.status == "REPRODUCED"]
    if not confirmed:
        return ""
    parts: list[str] = []
    severities = [finding.severity for finding in confirmed]
    if all(severity in _SEVERITIES for severity in severities):
        levels = " · ".join(f"{severities.count(level)} {level}" for level in _SEVERITIES if level in severities)
        parts.append(f"**{levels}**")
    known = [finding.prior for finding in confirmed if finding.prior and finding.prior.novelty == "KNOWN"]
    fixed = sum(prior.fixed is True for prior in known)
    unfixed = sum(prior.fixed is False for prior in known)
    unclear = len(known) - fixed - unfixed
    if fixed:
        parts.append(f"{fixed} already fixed upstream")
    if unfixed:
        # "Unfixed", not "open": an upstream issue can be closed without a fix.
        parts.append(f"{unfixed} reported upstream but unfixed")
    if unclear:
        parts.append(f"{unclear} reported upstream")
    return " · ".join(parts)


def _bug_table(findings: list[Finding]) -> list[str]:
    columns = ["ID", "Severity", "Finding"]
    caveats = any(finding.caveat for finding in findings)
    tests = any(finding.tests for finding in findings)
    if caveats:
        columns.append("Conditions")
    if tests:
        columns.append("Test")
    columns.append("Prior report")
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for finding in findings:
        cells = [entry_link(finding), _cell(finding.severity or NONE), _cell(display_title(finding))]
        if caveats:
            cells.append(_cell(finding.caveat or NONE))
        if tests:
            cells.append(_test_link(finding))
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
    label = "Reported"
    if prior.url:
        match = re.search(r"github\.com/[^/\s]+/[^/\s]+/(?:issues|pull)/(\d+)", prior.url)
        label = f"[#{match.group(1)}](<{prior.url}>)" if match else f"[Reported](<{prior.url}>)"
    if prior.fixed is True:
        return f"{label} · Fixed"
    if prior.fixed is False:
        return f"{label} · Unfixed"
    return label


def _sentence(text: str) -> str:
    text = " ".join(text.split())
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else f"{text}."


# ── parsing ──────────────────────────────────────────────────────────────────


def _disposition_rows(report: str) -> list[tuple[int, str, str]] | None:
    first_entry = _ENTRY_RE.search(report)
    lines = report[: first_entry.start() if first_entry else len(report)].splitlines()
    headers = [index for index, line in enumerate(lines) if line.strip() == _TABLE_HEADER]
    if len(headers) != 1:
        return None
    rows: list[tuple[int, str, str]] = []
    seen: set[str] = set()
    for line in lines[headers[0] + 2 :]:
        if not line.strip():
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 4 or not cells[0].isdigit():
            return None
        finding_id = cells[1]
        if not _FINDING_ID_RE.fullmatch(finding_id) or finding_id in seen:
            return None
        seen.add(finding_id)
        status = next(
            (s for s in _REPORT_STATUSES if cells[2] == s or cells[2].startswith(f"{s} (")),
            None,
        )
        if status is None:
            return None
        rows.append((int(cells[0]), finding_id, status))
    return rows


def _entries(report: str) -> dict[int, tuple[str, str]]:
    matches = list(_ENTRY_RE.finditer(report))
    entries: dict[int, tuple[str, str]] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(report)
        entries.setdefault(int(match.group(1)), (match.group(2).strip(), report[match.end() : end]))
    return entries


def _severities(text: str | None) -> dict[str, str]:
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
        if in_table and len(cells) >= 4 and cells[0].isdigit() and cells[3] in _SEVERITIES:
            severities.setdefault(cells[1], cells[3])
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


def _prior(block: str) -> Prior | None:
    """The entry's last Novelty claim: NEW, or KNOWN with its citation and fix status."""
    claims = re.findall(r"(?im)^\s*-?\s*\*\*Novelty\*\*:\s*([^\r\n]+)", block)
    if not claims:
        return None
    claim = claims[-1]
    match = re.match(r"\s*(NEW|KNOWN|UNKNOWN)(?:-(fixed|unfixed))?\b", claim, re.IGNORECASE)
    if match is None:
        return None
    novelty = match.group(1).upper()
    if novelty != "KNOWN":
        return Prior(novelty)
    state = (match.group(2) or "").lower()
    if not state:
        stated = re.search(r"(?i)fix[- ]status:\s*([a-z-]+)", claim)
        state = stated.group(1).lower() if stated else ""
    fixed = True if state == "fixed" else False if state in {"unfixed", "open", "not-fixed"} else None
    # A URL in backticks, bold or at a sentence end must not keep that punctuation.
    urls = [url.rstrip("`*_.'\"!?") for url in _URL_RE.findall(claim)]
    url = next((u for u in urls if re.search(r"/(?:issues|pull)/\d+$", u)), urls[0] if urls else None)
    return Prior("KNOWN", url, fixed)


def _source(block: str, record: dict[str, object], finding_id: str) -> str:
    source = _text(record.get("source")) or ""
    if not source:
        claims = re.findall(r"(?im)^\s*-\s*\*\*Source\*\*:\s*([^\r\n]+)", block)
        source = claims[-1].strip() if claims else ""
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
    severity = _SEVERITIES.index(finding.severity) if finding.severity in _SEVERITIES else len(_SEVERITIES)
    return severity, IMPACT_STATUSES.index(finding.status), finding.entry


def _inline(text: str) -> str:
    """One line of reader text: no raw HTML, links, headings or table breaks."""
    one_line = " ".join(text.split())
    return one_line.replace("<", "&lt;").replace("[", "\\[").replace("]", "\\]")


def _cell(text: str) -> str:
    return _inline(text).replace("|", "\\|")
