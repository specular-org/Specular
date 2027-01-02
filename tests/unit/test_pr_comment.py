from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from specular import pr_comment
from specular.ci_store import CIError

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "research/ci-evolution/model-maintenance/ci-bugs.schema.json"
USAGE = {"complete": True, "runtime_seconds": 125.0, "cost_usd": 1.5}


def checked(verdict: str, **more: Any) -> dict[str, Any]:
    return {"status": "candidate checked", "complete": True, "verdict": verdict, "usage": USAGE, **more}


def save(run: Path, result: dict[str, Any]) -> Path:
    (run / "workflow").mkdir(parents=True, exist_ok=True)
    (run / "workflow/ci-bugs.json").write_text(json.dumps(result))
    return run


def text(
    row: dict[str, Any] | None,
    run: Path | None = None,
    month: Any = None,
    limit: float | None = None,
    covered: dict[str, Any] | None = None,
    **options: Any,
) -> str:
    return pr_comment.titled(*pr_comment.check("abc123", row, run, covered, month, limit, **options))


def summary(title: str, body: str, last: dict[str, Any] | None = None) -> str:
    marker, _, shown = pr_comment.summary(title, body, last).partition("\n")
    assert re.fullmatch(r"<!-- specular-ci \d+ -->", marker)
    return shown


def bug(number: int, **more: Any) -> dict[str, Any]:
    return {
        "id": f"BUG-{number:016x}",
        "title": f"Bug {number}",
        "origin": "INTRODUCED",
        "reported_before": False,
        "effect": "fail",
        "detail": "Details stay in the report.",
        **more,
    }


def test_new_bugs_have_their_origin_and_known_bugs_only_id_and_title(tmp_path: Path) -> None:
    example = json.loads(SCHEMA.read_text())["examples"][3]
    assert text(checked("FAIL"), save(tmp_path, example)) == (
        "### Specular CI: Failed\n\nChecked commit: abc123\n\n"
        "**New bugs (1)**\n\n"
        "- `Zero count crashes` (BUG-d1d6432da0d30980): already in the code, but this PR makes it reachable."
        " Test: `handle(1,0)`\n\n"
        "**Reported before (1)**\n\n"
        "- BUG-7ce9ea1112f604ac: `Retry repeats a write`\n\n"
        "With write access, comment `/specular ignore BUG-<id> <reason>` to dismiss a finding.\n\n"
        "This check: 2m 5s, $1.50."
    )


def test_every_example_of_the_workflow_can_be_shown(tmp_path: Path) -> None:
    for number, example in enumerate(json.loads(SCHEMA.read_text())["examples"]):
        if example["verdict"] != "INCOMPLETE":
            shown = text(checked(example["verdict"]), save(tmp_path / str(number), example))
            assert all(entry["id"] in shown and entry["detail"] not in shown for entry in example["bugs"])


def test_every_origin_is_explained(tmp_path: Path) -> None:
    origins = json.loads(SCHEMA.read_text())["properties"]["bugs"]["items"]["properties"]["origin"]["enum"]
    bugs = [bug(number, origin=origin) for number, origin in enumerate(origins)]
    shown = text(checked("FAIL"), save(tmp_path, {"version": 1, "bugs": bugs}))
    assert [line.partition("): ")[2] for line in shown.splitlines() if line.startswith("- ")] == [
        "introduced by this PR.",
        "already in the code, but this PR makes it reachable.",
        "unclear whether this PR introduced it.",
        "already in the code before this PR.",
    ]


def test_a_long_list_of_older_bugs_does_not_hide_the_bugs_of_the_pr(tmp_path: Path) -> None:
    bugs = [bug(number, origin="PRE_EXISTING") for number in range(pr_comment.MOST_BUGS)]
    shown = text(checked("FAIL"), save(tmp_path, {"version": 1, "bugs": [*bugs, bug(99)]}))
    first = next(line for line in shown.splitlines() if line.startswith("- "))
    assert first == f"- `Bug 99` ({bug(99)['id']}): introduced by this PR."


def test_a_check_that_covers_other_commits_does_not_blame_the_pr_alone(tmp_path: Path) -> None:
    origins = ["INTRODUCED", "NEWLY_EXPOSED", "PRE_EXISTING", "UNKNOWN"]
    result = {"version": 1, "bugs": [bug(number, origin=origin) for number, origin in enumerate(origins)]}
    ahead = text(checked("FAIL"), save(tmp_path, {**result, "base": "a", "pr_base": "b"}))
    assert [line.partition("): ")[2] for line in ahead.splitlines() if line.startswith("- ")] == [
        "introduced by this PR or by a commit on the target branch that was not checked before.",
        "already in the code, but this PR or a commit on the target branch that was not checked before"
        " makes it reachable.",
        "unclear whether this PR introduced it.",
        "already in the code before this PR.",
    ]
    assert ": introduced by this PR." in text(checked("FAIL"), save(tmp_path, {**result, "base": "a", "pr_base": "a"}))


@pytest.mark.parametrize(
    ("model", "unchecked", "shown"),
    [
        ("fed987", 6, "the model of fed987, so it also covers 6 unchecked commits on `main`."),
        ("fed987", 1, "the model of fed987, so it also covers 1 unchecked commit on `main`."),
        ("fed987", 0, "the model of fed987."),
        ("cba321", 0, "the model of the same commit."),
    ],
)
def test_a_result_says_what_the_check_covered(model: str, unchecked: int, shown: str) -> None:
    covered = {"branch": "main", "base": "cba321", "model": model, "unchecked": unchecked}
    assert text(checked("PASS"), covered=covered) == (
        "### Specular CI: Passed\n\nChecked commit: abc123\n\n"
        f"The check merged it into `main` at cba321 and started from {shown}\n\nThis check: 2m 5s, $1.50."
    )


def test_a_short_text_counts_the_findings(tmp_path: Path) -> None:
    bugs = [bug(1), bug(2), bug(3, effect="warning"), bug(4, effect="warning", reported_before=True)]
    save(tmp_path, {"version": 1, "bugs": bugs, "warnings": ["Model needs review."]})
    counts = "- New bugs: 2\n- Possible new bugs, not reproduced by this check: 1\n- Reported before: 1\n"
    body = "### Specular CI: {}\n\nChecked commit: abc123\n\n{}\nThis check: 2m 5s, $1.50."
    assert text(checked("FAIL"), tmp_path, short=True) == body.format("Failed", counts)
    assert text(checked("WARNING"), tmp_path, short=True) == body.format("Warning", f"{counts}- To review: 1\n")
    save(tmp_path, {"version": 1, "bugs": []})
    assert text(checked("PASS"), tmp_path, short=True) == text(checked("PASS"), tmp_path)


def test_the_summary_of_a_conflict_keeps_the_last_check() -> None:
    result, last = pr_comment.check("abc123", checked("FAIL"), None, None, None, None)
    state = pr_comment.not_run("def456", "conflicts", ["a.go", "@team `x`"], None)
    assert state is not None
    assert summary(*state, {"result": result, "text": last, "run": "17"}) == (
        "### Specular CI: Not run\n\n"
        "Commit def456 does not merge cleanly into the target branch, so it was not checked."
        " Merge the target branch into the PR or rebase it first.\n\n"
        "Conflicts in:\n\n- `a.go`\n- `` @team `x` ``\n\n"
        "#### Last check: Failed\n\nChecked commit: abc123\n\n"
        "The report lists the findings.\n\nThis check: 2m 5s, $1.50."
    )
    state = pr_comment.not_run("def456", "conflicts", [f"{number}.go" for number in range(23)], None)
    assert state is not None and summary(*state).endswith("- `19.go`\n- 3 more")


def test_a_commit_that_was_not_checked_says_why() -> None:
    ask = "Commit def456 has not been checked. Comment `/specular run` to check it."
    assert pr_comment.not_run("def456", "no check was requested", [], None) == ("Not run", ask)
    assert pr_comment.not_run("def456", "no check was requested", [], "abc123") == (
        "Failed on an earlier commit",
        f"{ask} The failure of abc123 counts until a check passes.",
    )
    assert pr_comment.not_run("def456", "draft", [], None) == (
        "Not run",
        "Commit def456 was not checked because the PR is a draft.",
    )
    assert pr_comment.not_run("def456", "a newer commit is on the PR", [], None) is None


def test_a_warning_shows_what_to_review(tmp_path: Path) -> None:
    result = {"version": 1, "bugs": [bug(1, effect="warning")], "warnings": ["Model needs review.", "Other"] * 2}
    shown = text(checked("WARNING"), save(tmp_path, result))
    assert "**Possible new bugs, not reproduced by this check (1)**\n\n- `Bug 1`" in shown
    assert "New bugs (" not in shown
    assert "**To review (2)**\n\n- `Model needs review.`\n- `Other`\n\n" in shown


def test_a_reproduced_bug_that_does_not_fail_the_check_is_shown_as_reproduced(tmp_path: Path) -> None:
    test = {"name": "renew(2)", "old": "reproduced", "new": "reproduced"}
    older = bug(1, effect="warning", origin="PRE_EXISTING", test=test)
    shown = text(checked("WARNING"), save(tmp_path, {"version": 1, "bugs": [older]}))
    assert (
        "**Other bugs that do not fail the check (1)**\n\n"
        f"- `Bug 1` ({older['id']}): already in the code before this PR. Test: `renew(2)`\n"
    ) in shown
    assert "ossible new bugs" not in shown


def test_text_from_the_agent_cannot_mention_link_or_add_lines(tmp_path: Path) -> None:
    titles = ["@team see #1\n\n### <img src=x>", "a `b` ``c``", "`", "x" * 300, "[a](http://b) | c --> d"]
    result = {"version": 1, "bugs": [bug(number, title=title) for number, title in enumerate(titles)]}
    shown = [line for line in text(checked("FAIL"), save(tmp_path, result)).splitlines() if line.startswith("- ")]
    assert [line[2:].partition(" (BUG")[0] for line in shown] == [
        "`@team see #1 ### <img src=x>`",
        "``` a `b` ``c`` ```",
        "`` ` ``",
        "`" + "x" * 197 + "...`",
        "`[a](http://b) | c --> d`",
    ]


def test_a_long_list_is_cut_and_stays_below_the_limit_of_github(tmp_path: Path) -> None:
    long = {"title": "é" * 999, "test": {"name": "`" * 999, "old": "pass", "new": "reproduced"}}
    known = [bug(number, reported_before=True, effect="warning", **long) for number in range(100)]
    possible = [bug(number, effect="warning", **long) for number in range(200, 300)]
    bugs = [*(bug(number, **long) for number in range(100, 200)), *possible, *known]
    shown = text(checked("FAIL"), save(tmp_path, {"version": 1, "bugs": bugs}))
    assert shown.count("- 80 more in the report") == 3
    assert "**New bugs (100)**" in shown
    conflict = pr_comment.not_run("def456", "conflicts", ["é" * 999] * 100, "abc123")
    assert conflict is not None
    assert len(summary(*conflict, {"result": "Failed", "text": shown})) < 65536


def test_without_a_bug_list_the_report_is_named(tmp_path: Path) -> None:
    assert "The report lists the findings." in text(checked("FAIL"), tmp_path)
    assert "The report lists the findings." in text(checked("WARNING"))
    assert "report" not in text(checked("PASS"), tmp_path)


def test_an_unknown_version_of_the_bug_list_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CIError, match="unsupported version"):
        text(checked("FAIL"), save(tmp_path, {"version": 2, "bugs": []}))


def test_a_reused_result_shows_what_the_check_cost_then(tmp_path: Path) -> None:
    (tmp_path / "ci-result.json").write_text(json.dumps({"usage": USAGE}))
    row = {key: value for key, value in checked("PASS").items() if key != "usage"}
    assert text(row, tmp_path).endswith("This check: 2m 5s, $1.50, reused at no new cost.")


def test_a_check_that_stopped_before_its_first_cost_shows_none() -> None:
    row = {"complete": False, "failure": "disk_full", "usage": {"complete": False, "cost_usd": None}}
    assert text(row).endswith("The check stopped: the runner's disk is almost full. The Actions run shows what to do.")


@pytest.mark.parametrize(
    ("month", "limit", "shown"),
    [
        ({"complete": True, "cost_usd": 12.0}, None, "All checks this month: $12.00."),
        ({"complete": True, "cost_usd": 12.0}, 300.0, "All checks this month: $12.00 of $300.00."),
        ({"complete": False, "cost_usd": 12.0}, None, "All checks this month: $12.00 (incomplete)."),
    ],
)
def test_the_cost_of_the_month(month: dict[str, Any], limit: float | None, shown: str) -> None:
    assert text(checked("PASS"), None, month, limit).endswith(f"This check: 2m 5s, $1.50. {shown}")


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (None, "The check stopped on an error."),
        ({"failure": "error"}, "The check stopped on an error."),
        ({"failure": "interrupted"}, "The check was interrupted."),
        ({"failure": "disk_full"}, "The check stopped: the runner's disk is almost full."),
        (
            {"failure": "disk_full", "reason": "not started"},
            "The check did not start: the runner's disk is almost full.",
        ),
        ({"failure": "provider", "reason": "rate_limit"}, "The provider of the agent stopped the check (rate_limit)."),
        (
            {"failure": "cost_limit", "reason": "reached", "resume": "specular run"},
            "The check stopped: it reached the cost limit of a check. It can be resumed.",
        ),
        (
            {"failure": "cost_limit", "reason": "per_month, not started"},
            "The check did not start: the checks reached the cost limit of the month.",
        ),
    ],
)
def test_an_incomplete_check_says_why(row: dict[str, Any] | None, reason: str) -> None:
    row = row and {"status": "incomplete", "complete": False, **row}
    assert text(row) == (
        f"### Specular CI: Incomplete\n\nChecked commit: abc123\n\n{reason} The Actions run shows what to do."
    )


@pytest.mark.parametrize("failure", ["disk_full", "interrupted", "provider", "incomplete", "cost_limit"])
def test_an_incomplete_check_says_how_to_continue_it(failure: str) -> None:
    row = {"status": "incomplete", "complete": False, "failure": failure, "reason": "reached", "run_id": "run-1"}
    resumable = {**row, "resume": "specular run"}
    shown, over = text(resumable, retry_hint="Retry it"), text(row, retry_hint="Retry it")
    retry = failure != "cost_limit"
    assert (" Retry it to continue it, or to start a new check if " in shown) is retry
    assert shown.endswith(" It can be resumed. The Actions run shows what to do.") is not retry
    assert over.endswith(" It cannot be resumed. Retry it to start over, at the cost of a new check.") is retry
    # A check that did not start has no run, and a later commit needs another check.
    assert "Retry it" not in text({**row, "run_id": None}, retry_hint="Retry it") + text(row) + text(resumable)


FAKE_GH = """#!/usr/bin/env python3
import json, os, re, subprocess, sys
from pathlib import Path
store = Path(os.environ["STORE"])
state = json.loads(store.read_text())
comments = state["comments"]
args = sys.argv[1:]
(path,) = [arg.partition("?")[0] for arg in args if arg.startswith("repos/example/project/")]
path = path.removeprefix("repos/example/project/")
body = next((arg[5:] for arg in args if arg.startswith("body=")), None)
if body is None:
    data = {"pulls/7": {"state": "open", "head": {"sha": state["head"]}, "base": {"sha": "current"}}, "issues/7/comments": comments}[path]
elif "PATCH" in args:
    data = next(c for c in comments if path == f"issues/comments/{c['id']}")
    data["body"] = body
else:
    assert path == "issues/7/comments"
    number = len(comments) + 1
    user = {"login": "github-actions[bot]"}
    data = {"id": number, "html_url": f"https://pr#{number}", "user": user, "body": body}
    comments.append(data)
if "--jq" in args:
    query = ["jq", "-r", args[args.index("--jq") + 1]]
    print(subprocess.run(query, input=json.dumps(data), text=True, capture_output=True, check=True).stdout, end="")
store.write_text(json.dumps(state))
"""


class PullRequest:
    """PR 7 on a stand-in for GitHub, for the jobs of the template that comment on it."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.head = "abc123"
        self.comments: list[dict[str, Any]] = []
        command = folder / "gh"
        command.write_text(FAKE_GH)
        command.chmod(0o755)

    def add(self, body: str, login: str = "github-actions[bot]") -> None:
        number = len(self.comments) + 1
        url = f"https://pr#{number}"
        self.comments.append({"id": number, "html_url": url, "user": {"login": login}, "body": body})

    def job(self, name: str, *, event: str = "pull_request_target", run: str = "17", **environment: str) -> None:
        (step,) = yaml.safe_load((ROOT / "examples/ci/specular-ci.yml").read_text())["jobs"][name]["steps"]
        assert set(environment) <= set(step["env"])
        store = self.folder / "store.json"
        store.write_text(json.dumps({"head": self.head, "comments": self.comments}))
        environment = {
            **{variable: "" for variable in step["env"]},
            "PATH": f"{self.folder}:{os.environ['PATH']}",
            "STORE": str(store),
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_EVENT_NAME": event,
            "GITHUB_RUN_ID": run,
            "PR": "7",
            "HEAD": "abc123",
            "RUN": f"https://run/{run}",
            **environment,
        }
        result = subprocess.run(["bash", "-c", step["run"]], env=environment, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        self.comments = json.loads(store.read_text())["comments"]

    def bodies(self) -> list[str]:
        return [comment["body"] for comment in self.comments]


@pytest.fixture
def pr(tmp_path: Path) -> PullRequest:
    return PullRequest(tmp_path)


def test_the_job_starts_one_summary_and_updates_it(pr: PullRequest) -> None:
    first = "<!-- specular-ci 100 -->\n### Specular CI: Failed\n\n- `$(touch x) \"'` é"
    pr.job("comment", SUMMARY=first, LAST_RUN="17", REPORT="https://report")
    assert pr.bodies() == [first + "\n\n[Report](https://report) | [Actions run](https://run/17)"]
    pr.job("comment", run="18", SUMMARY="<!-- specular-ci 200 -->\n### Specular CI: Passed", LAST_RUN="18")
    assert pr.bodies() == ["<!-- specular-ci 200 -->\n### Specular CI: Passed\n\n[Actions run](https://run/18)"]


def test_the_job_answers_each_request_with_a_new_comment(pr: PullRequest) -> None:
    for run in ("17", "18", "18"):  # The last one is a re-run of the job.
        texts = {"SUMMARY": f"<!-- specular-ci {run} -->\nsummary {run}", "RESULT": f"result {run}"}
        pr.job("comment", event="issue_comment", run=run, LAST_RUN=run, REPORT="https://report", **texts)
    links = "[Report](https://report) | [Actions run](https://run/{})"
    again = "<!-- specular-ci-result 18 -->\nresult 18\n\n" + links.format(18)
    assert pr.bodies() == [
        "<!-- specular-ci-result 17 -->\nresult 17\n\n" + links.format(17),
        "<!-- specular-ci 18 -->\nsummary 18\n\n[Result](https://pr#4) | " + links.format(18),
        again,
        again,
    ]


@pytest.mark.parametrize("event", ["pull_request_target", "issue_comment"])
def test_the_summary_links_the_run_of_the_last_check(pr: PullRequest, event: str) -> None:
    pr.add("<!-- specular-ci-result 17 -->\nresult")
    pr.add("<!-- specular-ci 100 -->\nsummary")
    texts = {"SUMMARY": "<!-- specular-ci 200 -->\nconflict", "RESULT": "conflict"}
    pr.job("comment", event=event, run="18", LAST_RUN="17", REPORT="https://report", **texts)
    links = "[Result](https://pr#1) | [Actions run](https://run/17)"
    assert pr.bodies()[1] == f"<!-- specular-ci 200 -->\nconflict\n\n{links}"
    assert len(pr.bodies()) == (3 if event == "issue_comment" else 2)


def test_a_commit_that_was_not_checked_only_updates_a_summary(pr: PullRequest) -> None:
    pr.job("comment", SUMMARY="<!-- specular-ci 100 -->\nnot run")
    assert pr.bodies() == []
    # The job wrote it itself when a check was killed, so the runner does not know this check.
    pr.add("<!-- specular-ci 100 -->\nkilled")
    pr.job("comment", SUMMARY="<!-- specular-ci 200 -->\nnot run")
    assert pr.bodies() == ["<!-- specular-ci 200 -->\nnot run"]


def test_the_summary_is_about_a_later_commit_on_the_pr(pr: PullRequest) -> None:
    texts = {
        "SUMMARY": "<!-- specular-ci 200 -->\nabout abc123",
        "LATER": "<!-- specular-ci 200 -->\nabout LATER_HEAD, last check: LATER_HEAD",
        "RESULT": "result of abc123",
    }
    pr.head = "def456"
    pr.job("comment", event="issue_comment", LAST_RUN="17", **texts)
    result, summary = pr.bodies()
    assert result == "<!-- specular-ci-result 17 -->\nresult of abc123\n\n[Actions run](https://run/17)"
    links = "[Result](https://pr#1) | [Actions run](https://run/17)"
    assert summary == f"<!-- specular-ci 200 -->\nabout def456, last check: LATER_HEAD\n\n{links}"
    pr.job("comment", SUMMARY="<!-- specular-ci 300 -->\nabout abc123")
    assert pr.bodies() == [result, summary]


def test_the_job_does_not_replace_a_later_text(pr: PullRequest) -> None:
    pr.add("<!-- specular-ci 200 -->\nlater")
    pr.job("comment", SUMMARY="<!-- specular-ci 199 -->\nearlier", LAST_RUN="17")
    assert pr.bodies() == ["<!-- specular-ci 200 -->\nlater"]


def test_the_jobs_leave_other_comments_alone(pr: PullRequest) -> None:
    pr.add("<!-- specular-ci 1 -->\ncopied by a person", "alice")
    pr.add("Another workflow")
    pr.add("Quotes <!-- specular-ci 1 -->")
    before = pr.bodies()
    pr.job("comment-pending")
    assert pr.bodies() == before
    pr.job("comment", SUMMARY="<!-- specular-ci 100 -->\nnew", LAST_RUN="17")
    assert pr.bodies() == [*before, "<!-- specular-ci 100 -->\nnew\n\n[Actions run](https://run/17)"]


def test_a_check_that_was_killed_is_shown_as_incomplete(pr: PullRequest) -> None:
    pr.add("<!-- specular-ci 100 -->\n### Specular CI: Passed")
    pr.job("comment", event="issue_comment")
    incomplete = (
        "### Specular CI: Incomplete\n\nChecked commit: abc123\n\n"
        "The check did not finish. The Actions run shows why.\n\n{}[Actions run](https://run/17)"
    )
    summary, result = pr.bodies()
    marker, _, shown = summary.partition("\n")
    assert int(marker.split()[2]) > 100
    assert shown == incomplete.format("[Result](https://pr#2) | ")
    assert result == "<!-- specular-ci-result 17 -->\n" + incomplete.format("")
    pr.head = "def456"
    pr.job("comment", run="18")
    assert pr.bodies() == [summary, result]


def test_the_summary_is_pending_until_the_result(pr: PullRequest) -> None:
    pending = "### Specular CI: Pending\n\nWaiting for the result of commit {}. [Actions run](https://run/{})"
    pr.job("comment-pending")
    assert pr.bodies() == []
    pr.job("comment-pending", event="issue_comment")
    assert pr.bodies() == ["<!-- specular-ci 0 -->\n" + pending.format("abc123", 17)]
    title, body = pr_comment.check("abc123", checked("FAIL"), None, None, None, None)
    pr.job("comment", SUMMARY=pr_comment.summary(title, body), LAST_RUN="17")
    marker = pr.bodies()[0].partition("\n")[0]
    links = "[Actions run](https://run/17)"
    assert pr.bodies() == [f"{marker}\n### Specular CI: Failed\n\n{body}\n\n{links}"]
    last = f"\n\n#### Last check: Failed\n\n{body}\n\n{links}"
    pr.head = "def456"
    pr.job("comment-pending", run="18", HEAD="def456")
    pr.job("comment-pending", run="17", HEAD="abc123")  # Late, so it has nothing to add.
    assert pr.bodies() == [f"{marker}\n{pending.format('def456', 18)}{last}"]
    pr.head = "987fed"
    pr.job("comment-pending", run="19", HEAD="987fed")
    assert pr.bodies() == [f"{marker}\n{pending.format('987fed', 19)}{last}"]
    state = pr_comment.not_run("987fed", "no check was requested", [], "abc123")
    assert state is not None
    text = pr_comment.summary(*state, {"result": title, "text": body})
    pr.job("comment", run="19", HEAD="987fed", SUMMARY=text, LAST_RUN="17")
    assert pr.bodies() == [f"{text}\n\n{links}"]
    pr.head = "555aaa"
    pr.job("comment-pending", run="20", HEAD="555aaa")
    assert pr.bodies() == [f"{text.partition(chr(10))[0]}\n{pending.format('555aaa', 20)}{last}"]


def test_a_pending_summary_shows_only_a_check_as_the_last_one(pr: PullRequest) -> None:
    pr.add("<!-- specular-ci 100 -->\n### Specular CI: Not run\n\nCommit 987fed does not merge cleanly.")
    pr.job("comment-pending")
    pending = "Waiting for the result of commit abc123. [Actions run](https://run/17)"
    assert pr.bodies() == [f"<!-- specular-ci 100 -->\n### Specular CI: Pending\n\n{pending}"]


def test_only_feedback_for_the_current_target_updates_the_report(pr: PullRequest) -> None:
    pr.add("<!-- specular-ci 100 -->\nFailed")
    texts = {"SUMMARY": "<!-- specular-ci 200 -->\nPassed", "RESULT": "Passed", "LAST_RUN": "17"}
    pr.job("comment", event="issue_comment", FEEDBACK_BASE="old", **texts)
    assert pr.bodies() == ["<!-- specular-ci 100 -->\nFailed"]
    pr.job("comment", event="issue_comment", FEEDBACK_BASE="current", **texts)
    assert pr.bodies() == ["<!-- specular-ci 200 -->\nPassed\n\n[Actions run](https://run/17)"]


def test_only_the_comment_jobs_can_write() -> None:
    workflow = yaml.safe_load((ROOT / "examples/ci/specular-ci.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["check"]
    for name in ("comment-pending", "comment"):
        job = workflow["jobs"][name]
        assert job["permissions"] == {"pull-requests": "write"}
        assert job["runs-on"] == "ubuntu-latest"
        assert not any("uses" in step for step in job["steps"])
