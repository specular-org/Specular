"""Cross-report invariants, including repair suffixes and non-rated dispositions."""

from pathlib import Path

import pytest

from specular import summary_view
from specular.finding_reports import render_severity, severity_report_issue, without_severity_fields

CONFIRMED = """| Entry | Finding | Status | Counts as final bug? |
|---|---|---|---|
| 1 | CR-4 | REPRODUCED | yes |
| 2 | MC-1 | MASKED | no |
| 3 | MC-2 | ENV_LIMITED | no |
| 4 | MC-3 | DEFERRED (repair loop exhausted; RR-007 in deferred/) | no |

## Entry 1: A late operation changes an evaluation
- **Finding ID**: CR-4
- **Status**: REPRODUCED

## Entry 2: Guarded
## Entry 3: Needs a real cluster
## Entry 4: Repair deferred
"""

REPORT = r"""# Severity Classification — example

## Summary

- Total entries: 4
- Reproduced bugs: 1
- Severity-bearing findings: 2
- Critical: 1
- High: 1
- Medium: 0
- Low: 1
- No-severity dispositions: 1

## Per-entry classification

| Entry | Finding | Status | Severity | Reasoning |
|---|---|---|---|---|
| 1 | CR-4 | REPRODUCED | High | A late operation changes the result of one evaluation. |
| 2 | MC-1 | MASKED | Low | The guard `a \| b` masks a rounding error. |
| 3 | MC-2 | ENV_LIMITED | Critical | A cluster restart loses committed writes. |
| 4 | MC-3 | DEFERRED (repair loop exhausted; RR-007 in deferred/) | — | Deferred. |
"""


def test_matches_by_id_and_preserves_full_status() -> None:
    assert severity_report_issue(REPORT, CONFIRMED) is None
    assert severity_report_issue(REPORT.replace("RR-007", "RR-002"), CONFIRMED) is not None
    assert severity_report_issue(REPORT, CONFIRMED.replace("MC-1", "CR-4")) is not None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("| 1 | CR-4", "| 3 | CR-4"),
        ("| 2 | MC-1", "| 2 | CR-4"),
        ("| 2 | MC-1", "| 2 | unknown"),
        ("MASKED", "REPRODUCED"),
        ("| High |", "| Severe |"),
        ("| Critical |", "| — |"),
        ("| Low |", "| — |"),
        ("| — |", "| Critical |"),
        ("Deferred.", ""),
        ("- High: 1", "- High: 2"),
        ("- Medium: 0", "- Medium: 1"),
        ("- High: 1", "- High: 1\n- High: 1"),
        ("- Reproduced bugs: 1", ""),
        ("- Total entries: 4", "- Total entries: 3"),
        ("- Severity-bearing findings: 2", "- Severity-bearing findings: 3"),
        ("- No-severity dispositions: 1", "- No-severity dispositions: 0"),
    ],
)
def test_rejects_bad_rows_and_totals(old: str, new: str) -> None:
    assert severity_report_issue(REPORT.replace(old, new), CONFIRMED) is not None


def test_rejects_missing_and_extra_rows() -> None:
    missing = REPORT[: REPORT.index("| 4 | MC-3")]
    assert "MC-3" in (severity_report_issue(missing, CONFIRMED) or "")
    assert severity_report_issue(REPORT + "| 5 | MC-4 | MASKED | High | Extra. |\n", CONFIRMED) is not None


def test_preserves_quoted_evidence_and_incidental_words() -> None:
    evidence = (
        "The severity field is part of the output.\n```text\n- **Severity**: High\n```\n~~~\nSeverity: Low\n~~~\n"
    )
    body = "- **Severity**: High\n" + evidence + "## Repair round 1 evidence\n* **Severity:** Medium\n"
    assert without_severity_fields(body) == evidence + "## Repair round 1 evidence\n"


def test_severity_links_round_trip_and_bind_the_exact_current_finding(tmp_path: Path) -> None:
    rendered = render_severity(REPORT, CONFIRMED)
    assert rendered.count("**Critical**") == 1
    assert "| 1 | [CR-4](confirmed-bugs.md#entry-1-a-late-operation-changes-an-evaluation) |" in rendered
    assert severity_report_issue(rendered, CONFIRMED) is None
    assert render_severity(rendered, CONFIRMED) == rendered
    assert severity_report_issue(rendered.replace("entry-1-", "entry-2-"), CONFIRMED)
    assert severity_report_issue(rendered.replace("[CR-4]", "[MC-1]"), CONFIRMED)
    assert severity_report_issue(rendered.replace("confirmed-bugs.md#", "wrong.md#"), CONFIRMED)
    assert severity_report_issue(rendered.replace("RR-007", "RR-002"), CONFIRMED)
    assert severity_report_issue(rendered.replace("- Low: 1", "- Low: 2"), CONFIRMED)
    (tmp_path / "confirmed-bugs.md").write_text(CONFIRMED)
    (tmp_path / "bug-severity.md").write_text(rendered)
    view = summary_view.load(tmp_path, Path.read_text, None)
    assert view
    assert [f.severity for f in view.findings] == ["High", "Low", "Critical", None]


def test_novelty_groups_order_and_independent_impact_counts() -> None:
    def bug(number: int, severity: str, prior: summary_view.Prior | None) -> summary_view.Finding:
        return summary_view.Finding(number, f"MC-{number}", "REPRODUCED", "finding", prior=prior, severity=severity)

    findings = (
        bug(1, "Critical", summary_view.Prior("KNOWN", fixed=True)),
        bug(2, "Low", summary_view.Prior("NEW")),
        bug(3, "High", summary_view.Prior("PARTIALLY KNOWN", "https://example.com")),
        bug(4, "Critical", summary_view.Prior("NEW")),
        bug(5, "High", None),
        bug(6, "Medium", summary_view.Prior("KNOWN", fixed=False)),
        summary_view.Finding(7, "MC-7", "ENV_LIMITED", "One machine only", severity="Critical"),
        summary_view.Finding(8, "MC-8", "MASKED", "Retry", severity="High"),
    )
    view = summary_view.FindingsView(findings, None, ())
    text = "\n".join(summary_view.render(view))
    assert summary_view.headline(view) == "6 confirmed bugs"
    assert "2 newly identified · 1 partially known · 1 reported upstream but unfixed" in text
    assert "2 Critical · 2 High · 1 Medium · 1 Low" in text
    assert [line.split("]")[0] for line in text.splitlines() if line.startswith("| [")] == [
        f"| [MC-{i}" for i in [4, 2, 3, 6, 5, 1, 7, 8]
    ]
    assert "## Other findings" in text
    assert "## Other results" not in text


@pytest.mark.parametrize(
    ("trials", "expected"),
    [
        ("| Controlled timing | 2/25 |\n| Public API | 1/55 |", "Public API · 1/55"),
        (
            "| Public API | 0/50 |\n| Controlled timing | 6/8 |\n| Controlled timing | 5/8 |",
            "Controlled timing · 6/8, 5/8",
        ),
        ("| Public API | 0/10 |\n| Public API | 1/12 |", "Public API · 0/10, 1/12"),
        ("| Public API | 5/4 |\n| Controlled timing | 1/0 |\n| State injection | Yes |", "State injection"),
        ("| Source timing hook | 3/3 |", "Source timing hook · 3/3"),
        ("| Public API | 0/55 |\n| Control | 5/5 |", None),
    ],
)
def test_uses_only_recorded_successful_methods(trials: str, expected: str | None) -> None:
    body = f"### Reproduction\n\n| Method | Reproduced |\n|---|---|\n{trials}\n\n"
    body += "### Supporting evidence\n\n| Method | Reproduced |\n|---|---|\n| Public API | 10/10 |\n"
    assert summary_view._reproduction(body) == expected
