"""Reader-facing findings for summary.md, built from records Specular already keeps.

The view combines:

- the disposition table and entry headings in ``confirmed-bugs.md``;
- the per-entry severity table in ``bug-severity.md``;
- the persistent record ``confirmation/<ID>/issue.json`` that confirmation
  writes for each impact-bearing finding (trigger, consequence, code sites and
  evidence paths); and
- the plain-language impact, evidence, conclusion and limits in the validated
  ``.summary-findings.md`` fragment, when it exists.

Every input is optional except the disposition table. Missing pieces leave a
field empty instead of blocking the summary. Agent-written text is rendered
as inline text only: it cannot add headings, links or table cells.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

DETAIL_LIMIT = 10
TITLE_LIMIT = 90  # characters of a bug title shown in a table
WHERE_LIMIT = 3  # code locations listed for one bug
NONE = "—"  # a value that does not apply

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
_LONG_STATUS = {
    "REPRODUCED": "Confirmed: reproduced against the real code",
    "ENV_LIMITED": "Likely: the defect is real, but this environment could not run the full scenario",
    "MASKED": "Real defect, but another mechanism currently hides its effect",
}
_OTHER_STATUS = {
    "FALSE POSITIVE": "ruled out (not a bug)",
    "DROPPED": "already reported upstream, so not re-tested",
    "NEEDS MORE INFO": "unresolved: needs more information",
    "PENDING REPAIR": "unresolved: waiting for a model repair",
    "DEFERRED": "unresolved: the repair loop ran out of rounds",
    "INCOMPLETE": "unresolved: confirmation did not finish",
    "FIXED": "fixed",
}
_TABLE_HEADER = "| Entry | Finding | Status | Counts as final bug? |"
_ENTRY_RE = re.compile(r"(?m)^##\s+(?:Bug|Entry)\s+(\d+)\s*:\s*(.*)$")
_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FRAGMENT_ITEM_RE = re.compile(
    r"^[-*+]\s+\*\*(?P<id>[A-Za-z0-9._-]+)\s+[—-]+\s+.*?\*\*\s+[—-]+\s+Status:\s*`?(?P<status>[A-Z_ ]+?)`?\.\s*(?P<rest>.*)$"
)
_NO_LIMITS_RE = re.compile(r"(?i)(?:none(?: recorded)?|no finding-specific validation limits were recorded)\.?")
_URL_RE = re.compile(r"https?://[^\s;,)]+")
_TEST_PATH_RE = re.compile(r"(?:^|/)repro/test_[^/]+$")


@dataclass(frozen=True)
class Finding:
    entry: int
    id: str
    status: str
    title: str
    severity: str | None = None
    upstream: str | None = None
    source: str = ""
    impact: str | None = None
    evidence: str | None = None
    trigger: str | None = None
    consequence: str | None = None
    sites: tuple[str, ...] = ()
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
        impact, evidence = items.get(finding_id, (None, None))
        title = _text(record.get("title")) or block_title or finding_id
        findings.append(
            Finding(
                entry=number,
                id=finding_id,
                status=status,
                title=title,
                severity=severities.get(finding_id),
                upstream=_upstream(block) if status in IMPACT_STATUSES else None,
                source=_source(block, record, finding_id),
                impact=impact,
                evidence=evidence,
                trigger=_text(record.get("trigger")),
                consequence=_text(record.get("consequence")),
                sites=tuple(site for site in _strings(record.get("sites")) if site),
                tests=tuple(path for path in _evidence_paths(record.get("evidence")) if _TEST_PATH_RE.search(path)),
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


def status_label(status: str) -> str:
    """The plain result name a reader sees for one disposition."""
    if status in _SHORT_STATUS:
        return _SHORT_STATUS[status]
    label = _OTHER_STATUS.get(status, status.lower())
    return label[:1].upper() + label[1:]


def headline(view: FindingsView) -> str:
    confirmed = view.count("REPRODUCED")
    if confirmed == 0:
        return "no bugs confirmed"
    return f"{confirmed} {'bug' if confirmed == 1 else 'bugs'} confirmed"


def render(view: FindingsView) -> list[str]:
    """Lines from the counts line through the validation limits."""
    lines = [_counts_line(view), ""]
    if view.takeaway:
        lines += [_inline(view.takeaway), ""]

    impact = view.impact
    lines += ["## Bugs", ""]
    if not impact:
        lines += ["No bugs were confirmed.", ""]
    else:
        lines += _bug_table(impact)
        detailed, brief = impact[:DETAIL_LIMIT], impact[DETAIL_LIMIT:]
        for finding in detailed:
            lines += _bug_details(finding)
        if brief:
            lines += ["### Other bugs", ""]
            for finding in brief:
                severity = f" ({finding.severity.lower()})" if finding.severity else ""
                text = finding.impact or finding.title
                lines.append(f"- **{_inline(finding.id)}**{severity}: {_inline(text)}")
            lines.append("")
        lines += ["Each bug's full investigation is in the [confirmation report](confirmed-bugs.md).", ""]

    others = view.others
    if others:
        lines += ["## Other results", ""]
        for finding in others:
            lines.append(f"- **{_inline(finding.id)}** — {status_label(finding.status)}: {_inline(finding.title)}")
        lines.append("")

    lines += ["## Validation limits", ""]
    if view.limits:
        lines += [f"- {_inline(limit)}" for limit in view.limits]
    else:
        lines.append("No finding-specific validation limits were recorded.")
    lines.append("")
    return lines


def candidate_counts(view: FindingsView) -> str:
    total = len(view.findings)
    by_source = {
        label: sum(finding.source == label for finding in view.findings) for label in ("model checking", "code review")
    }
    parts = [f"{count} from {label}" for label, count in by_source.items() if count]
    detail = f" ({', '.join(parts)})" if parts else ""
    return f"{total} candidate {'finding' if total == 1 else 'findings'} tested against the real code{detail}."


def _counts_line(view: FindingsView) -> str:
    confirmed = [finding for finding in view.findings if finding.status == "REPRODUCED"]
    parts: list[str] = []
    if confirmed:
        severities = [finding.severity for finding in confirmed]
        breakdown = ""
        if all(severity in _SEVERITIES for severity in severities):
            counts = [(level, severities.count(level)) for level in _SEVERITIES]
            breakdown = " (" + ", ".join(f"{n} {level.lower()}" for level, n in counts if n) + ")"
        parts.append(f"**{len(confirmed)} confirmed {'bug' if len(confirmed) == 1 else 'bugs'}**{breakdown}")
        known = sum(finding.upstream is not None for finding in confirmed)
        if known:
            parts.append(
                "already reported upstream" if len(confirmed) == 1 else f"{known} of them already reported upstream"
            )
    else:
        parts.append("**No confirmed bugs**")
    for status, singular, plural in (
        (
            "ENV_LIMITED",
            "likely bug that could not be fully reproduced here",
            "likely bugs that could not be fully reproduced here",
        ),
        ("MASKED", "real but masked defect", "real but masked defects"),
    ):
        count = view.count(status)
        if count:
            parts.append(f"{count} {singular if count == 1 else plural}")
    unresolved = view.count("NEEDS MORE INFO", "PENDING REPAIR", "DEFERRED", "INCOMPLETE")
    if unresolved:
        parts.append(f"{unresolved} unresolved")
    ruled_out = view.count("FALSE POSITIVE")
    if ruled_out:
        parts.append(f"{ruled_out} ruled out")
    dropped = view.count("DROPPED")
    if dropped:
        parts.append(f"{dropped} not re-tested because already reported upstream")
    return " · ".join(parts)


def _bug_table(findings: Iterable[Finding]) -> list[str]:
    lines = ["| ID | Severity | Status | Bug | Where | Upstream |", "|---|---|---|---|---|---|"]
    for finding in findings:
        lines.append(
            "| "
            + " | ".join(
                (
                    _cell(finding.id),
                    _cell(finding.severity or NONE),
                    _SHORT_STATUS.get(finding.status, finding.status),
                    _cell(short_title(finding.title)),
                    f"`{_code(_short_site(finding.sites[0]))}`" if finding.sites else NONE,
                    _upstream_label(finding.upstream),
                )
            )
            + " |"
        )
    lines.append("")
    return lines


def _bug_details(finding: Finding) -> list[str]:
    lines = [f"### {_inline(finding.id)}. {_inline(finding.title)}", ""]
    meta = [f"**Status:** {_LONG_STATUS.get(finding.status, finding.status)}"]
    if finding.severity:
        meta.insert(0, f"**Severity:** {_inline(finding.severity)}")
    lines += [" · ".join(meta), ""]
    what = finding.impact or finding.consequence
    if what:
        lines += [f"**What goes wrong.** {_inline(what)}", ""]
    if finding.trigger:
        lines += [f"**When.** {_inline(finding.trigger)}", ""]
    if finding.sites:
        shown = ", ".join(f"`{_code(site)}`" for site in finding.sites[:WHERE_LIMIT])
        more = len(finding.sites) - WHERE_LIMIT
        if more > 0:
            shown += f", and {more} more"
        lines += [f"**Where.** {shown}", ""]
    evidence = []
    if finding.evidence:
        evidence.append(_inline(finding.evidence))
    if finding.tests:
        label = "Test" if len(finding.tests) == 1 else "Tests"
        evidence.append(f"{label}: " + ", ".join(f"`{_code(path)}`" for path in finding.tests))
    if evidence:
        lines += ["**Evidence.** " + " ".join(evidence), ""]
    if finding.upstream:
        lines += [f"**Already reported.** <{finding.upstream}>", ""]
    return lines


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
        rest = match.group("rest")
        impact = re.search(r"Impact:\s*(.*?)(?:\s+Evidence:|$)", rest)
        evidence = re.search(r"Evidence:\s*(.*)$", rest)
        plain = rest.strip() if impact is None and evidence is None else ""
        items[match.group("id")] = (
            impact.group(1).strip() if impact else (plain or None),
            evidence.group(1).strip() if evidence else None,
        )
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


def _upstream(block: str) -> str | None:
    claims = re.findall(r"(?im)^\s*-?\s*\*\*Novelty\*\*:\s*([^\r\n]+)", block)
    if not claims or not re.match(r"\s*KNOWN\b", claims[-1], re.IGNORECASE):
        return None
    url = _URL_RE.search(claims[-1])
    return url.group(0) if url else "reported"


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


def _strings(value: object) -> list[str]:
    return [item.strip() for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _rank(finding: Finding) -> tuple[int, int, int]:
    severity = _SEVERITIES.index(finding.severity) if finding.severity in _SEVERITIES else len(_SEVERITIES)
    return severity, IMPACT_STATUSES.index(finding.status), finding.entry


def _short_site(site: str) -> str:
    # "src/a/Retryer.java:call" -> "Retryer.java:call"
    path, _, symbol = site.rpartition(":") if ":" in site else (site, "", "")
    name = (path or site).rsplit("/", 1)[-1]
    return f"{name}:{symbol}" if symbol and path else name


def _upstream_label(url: str | None) -> str:
    if url is None:
        return NONE
    match = re.search(r"github\.com/([^/\s]+)/([^/\s]+)/(?:issues|pull)/(\d+)", url)
    return f"{match.group(1)}/{match.group(2)}#{match.group(3)}" if match else "yes"


def _inline(text: str) -> str:
    """One line of reader text: no raw HTML, links, headings or table breaks."""
    one_line = " ".join(text.split())
    return one_line.replace("<", "&lt;").replace("[", "\\[").replace("]", "\\]")


def _cell(text: str) -> str:
    return _inline(text).replace("|", "\\|")


def _code(text: str) -> str:
    return " ".join(text.split()).replace("`", "'").replace("|", "\\|")
