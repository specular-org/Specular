"""The texts of the comments on a PR: a summary of its current state and, in manual mode, the result of each request."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from specular.ci_request import COMMAND
from specular.ci_store import CIError, read_json
from specular.resource_summary import format_brief_usage

MARKER = "specular-ci"  # examples/ci/specular-ci.yml finds the summary by it.
MOST_BUGS = 20
LONGEST_TEXT = 200
RESULTS = {"PASS": "Passed", "WARNING": "Warning", "FAIL": "Failed"}
ORIGINS = {
    "INTRODUCED": "introduced by this PR",
    "NEWLY_EXPOSED": "already in the code, but this PR makes it reachable",
    "PRE_EXISTING": "already in the code before this PR",
}
# The check also covered commits of the target branch that its model had not checked.
SHARED_ORIGINS = {
    **ORIGINS,
    "INTRODUCED": "introduced by this PR or by a commit on the target branch that was not checked before",
    "NEWLY_EXPOSED": (
        "already in the code, but this PR or a commit on the target branch that was not checked before"
        " makes it reachable"
    ),
}
# Why the PR's current commit was not checked, by the reason in the Actions summary.
NOT_RUN = {
    "no check was requested": f"has not been checked. Comment `{COMMAND}` to check it.",
    "draft": "was not checked because the PR is a draft.",
    "only ignored paths changed": "was not checked because the PR only changes paths in `ignore_paths`.",
}
# LATER_HEAD is for the comment job, which puts in the PR's commit if the check was of an earlier one.
PENDING = ("Pending", "Waiting for the result of commit LATER_HEAD.")
COST_LIMITS = {
    "reached": "it reached the cost limit of a check",
    "per_week": "the checks reached the cost limit of the week",
    "per_month": "the checks reached the cost limit of the month",
    "per_year": "the checks reached the cost limit of the year",
    "unknown_price": "the price of the LLM is unknown, so the cost limit does not work",
}


def _code(text: str) -> str:
    """Show text from the agent as it is. In a code span, it cannot mention people, add links or HTML."""
    text = " ".join(text.split())
    if len(text) > LONGEST_TEXT:
        text = text[: LONGEST_TEXT - 3] + "..."
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    space = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{space}{text}{space}{fence}"


def _new_bug(bug: dict[str, Any], origins: dict[str, str]) -> str:
    origin = origins.get(bug["origin"], "unclear whether this PR introduced it")
    test = f" Test: {_code(bug['test']['name'])}" if "test" in bug else ""
    return f"{_code(bug['title'])} ({bug['id']}): {origin}.{test}"


def _bug_groups(bugs: list[dict[str, Any]], origins: dict[str, str]) -> Iterable[tuple[str, list[str]]]:
    known = [f"{bug['id']}: {_code(bug['title'])}" for bug in bugs if bug["reported_before"]]
    # Older bugs last, so a long list does not hide the bugs of this PR.
    new = sorted((bug for bug in bugs if not bug["reported_before"]), key=lambda bug: bug["origin"] == "PRE_EXISTING")
    other = [bug for bug in new if bug["effect"] != "fail"]
    for title, rows in (
        ("New bugs", [_new_bug(bug, origins) for bug in new if bug["effect"] == "fail"]),
        ("Other bugs that do not fail the check", [_new_bug(bug, origins) for bug in other if "test" in bug]),
        (
            "Possible new bugs, not reproduced by this check",
            [_new_bug(bug, origins) for bug in other if "test" not in bug],
        ),
        ("Reported before", known),
    ):
        if rows:
            yield title, rows


def _findings(run: Path | None, verdict: str, short: bool) -> Iterable[str]:
    path = run / "workflow/ci-bugs.json" if run is not None else None
    if path is None or not path.is_file():
        if verdict != "PASS":
            yield "The report lists the findings.\n"
        return
    result = read_json(path)
    if result.get("version") != 1:
        raise CIError(f"unsupported version of {path}")
    only_the_pr = result.get("pr_base") in (None, result.get("base"))
    groups = list(_bug_groups(result["bugs"], ORIGINS if only_the_pr else SHARED_ORIGINS))
    warnings = [_code(warning) for warning in dict.fromkeys(result.get("warnings", []))]
    if warnings and verdict == "WARNING":
        groups.append(("To review", warnings))
    if short and groups:
        yield "".join(f"- {title}: {len(rows)}\n" for title, rows in groups)
        return
    for title, rows in groups:
        yield f"**{title} ({len(rows)})**\n"
        yield from (f"- {row}" for row in rows[:MOST_BUGS])
        if len(rows) > MOST_BUGS:
            yield f"- {len(rows) - MOST_BUGS} more in the report"
        yield ""
    if result["bugs"]:
        yield "With write access, comment `/specular ignore BUG-<id> <reason>` to dismiss a finding.\n"


def _covered(branch: str, base: str, model: str, unchecked: int) -> str:
    """What the check compared. The target branch can be ahead of its latest checked model."""
    text = f"The check merged it into {_code(branch)} at {base} and started from the model of "
    if model == base:
        return f"{text}the same commit."
    if unchecked:
        commits = f"{unchecked} unchecked commit{'s' if unchecked > 1 else ''}"
        return f"{text}{model}, so it also covers {commits} on {_code(branch)}."
    return f"{text}{model}."


def _why_incomplete(row: dict[str, Any], retry_hint: str | None) -> str:
    if row.get("verdict") == "INCOMPLETE":
        return "TLC did not finish. Ignoring a finding does not complete the check."
    failure, reason = row.get("failure"), str(row.get("reason"))
    period, _, not_started = reason.partition(", ")
    if failure == "cost_limit":
        text = f"The check {'did not start' if not_started else 'stopped'}: {COST_LIMITS.get(period, period)}."
    elif failure == "provider":
        text = f"The provider of the agent stopped the check ({reason})."
    elif failure == "interrupted":
        text = "The check was interrupted."
    elif failure == "disk_full":
        text = (
            f"The check {'did not start' if reason == 'not started' else 'stopped'}: the runner's disk is almost full."
        )
    else:
        text = "The check stopped on an error."
    if retry_hint is not None and failure != "cost_limit":
        if row.get("resume"):
            return (
                f"{text} {retry_hint} to continue it, or to start a new check if the target branch or the CI settings"
                " have changed."
            )
        if row.get("run_id") and reason != "not started":
            return f"{text} It cannot be resumed. {retry_hint} to start over, at the cost of a new check."
    return text + (" It can be resumed." if row.get("resume") else "") + " The Actions run shows what to do."


def _cost(row: dict[str, Any], run: Path | None, month: dict[str, Any] | None, limit: float | None) -> Iterable[str]:
    usage = row.get("usage")
    reused = "usage" not in row
    if reused and run is not None and (run / "ci-result.json").is_file():
        usage = read_json(run / "ci-result.json").get("usage")
    shown = format_brief_usage(usage)
    if shown != "-":
        yield f"This check: {shown}{', reused at no new cost' if reused else ''}."
    if month is not None:
        yield f"All checks this month: {format_brief_usage(month)}{f' of ${limit:.2f}' if limit is not None else ''}."


def check(
    commit: str,
    row: dict[str, Any] | None,
    run: Path | None,
    covered: dict[str, Any] | None,
    month: dict[str, Any] | None,
    limit: float | None,
    *,
    retry_hint: str | None = None,
    short: bool = False,
) -> tuple[str, str]:
    """The title and text for the result of a check. row is None if the check stopped before a result.

    retry_hint is what the reader does to continue an unfinished check, or None if it is not about the current commit.
    """
    row = row or {}
    complete = row.get("complete") is True
    lines = [f"Checked commit: {commit}", ""]
    if row.get("ignored"):
        lines += [f"Ignored {_code(row['ignored'])}. The report records who dismissed it and why.", ""]
    if complete:
        if covered is not None:
            lines += [_covered(**covered), ""]
        lines += _findings(run, row["verdict"], short)
    else:
        lines += [_why_incomplete(row, retry_hint), ""]
    lines.append(" ".join(_cost(row, run, month, limit)))
    return RESULTS[row["verdict"]] if complete else "Incomplete", "\n".join(lines).strip()


def not_run(commit: str, reason: str, conflicts: list[str], failed: str | None) -> tuple[str, str] | None:
    """The title and text for a commit that no check covers, or None if the summary stays as it is.

    failed is an earlier commit whose failure still counts.
    """
    if conflicts:
        text = (
            f"Commit {commit} does not merge cleanly into the target branch, so it was not checked."
            " Merge the target branch into the PR or rebase it first."
        )
    elif reason in NOT_RUN:
        text = f"Commit {commit} {NOT_RUN[reason]}"
    else:
        return None
    if failed is not None:
        text += f" The failure of {failed} counts until a check passes."
    lines = [text]
    if conflicts:
        lines += ["", "Conflicts in:", "", *(f"- {_code(name)}" for name in conflicts[:MOST_BUGS])]
        if len(conflicts) > MOST_BUGS:
            lines.append(f"- {len(conflicts) - MOST_BUGS} more")
    return "Failed on an earlier commit" if failed is not None else "Not run", "\n".join(lines)


def titled(title: str, text: str) -> str:
    return f"### Specular CI: {title}\n\n{text}"


def summary(title: str, text: str, last: dict[str, Any] | None = None) -> str:
    """The PR's current state. last is its last check if that does not cover the current commit."""
    lines = [f"<!-- {MARKER} {int(time.time())} -->", titled(title, text)]
    if last is not None:
        lines += ["", f"#### Last check: {last['result']}", "", last["text"]]
    return "\n".join(lines)
