from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from specular import pr_comment
from specular.ci_store import CIError

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "research/ci-evolution/workflow/ci-bugs.schema.json"
USAGE = {"complete": True, "runtime_seconds": 125.0, "cost_usd": 1.5}


def checked(verdict: str, **more: Any) -> dict[str, Any]:
    return {"status": "candidate checked", "complete": True, "verdict": verdict, "usage": USAGE, **more}


def save(run: Path, result: dict[str, Any]) -> Path:
    (run / "workflow").mkdir(parents=True, exist_ok=True)
    (run / "workflow/ci-bugs.json").write_text(json.dumps(result))
    return run


def text(row: dict[str, Any] | None, run: Path | None = None, month: Any = None, limit: float | None = None) -> str:
    marker, _, body = pr_comment.body("abc123", row, run, month, limit).partition("\n")
    assert marker.startswith("<!-- specular-ci ") and marker.split()[2].isdigit()
    return body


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


def test_a_conflict_is_shown_above_the_last_check() -> None:
    last = pr_comment.body("abc123", checked("FAIL"), None, None, None)
    shown = pr_comment.conflict("def456", ["a.go", "@team `x`"], last).partition("\n")[2]
    assert shown == (
        "### Specular CI: Not run\n\n"
        "Commit def456 does not merge cleanly into the target branch, so it was not checked."
        " Merge the target branch into the PR or rebase it first.\n\n"
        "Conflicts in:\n\n- `a.go`\n- `` @team `x` ``\n\n---\n\nThe last check:\n\n"
        + last.partition("\n")[2]
        + "\n\n---\n\nCommit def456, not checked:"
    )
    first = pr_comment.conflict("def456", [f"{number}.go" for number in range(23)], None)
    assert first.endswith("- `19.go`\n- 3 more")


def test_a_warning_shows_what_to_review(tmp_path: Path) -> None:
    result = {"version": 1, "bugs": [bug(1, effect="warning")], "warnings": ["Model needs review.", "Other"] * 2}
    shown = text(checked("WARNING"), save(tmp_path, result))
    assert "**Possible new bugs, not reproduced by this check (1)**\n\n- `Bug 1`" in shown
    assert "New bugs (" not in shown
    assert "**To review**\n\n- `Model needs review.`\n- `Other`\n\n" in shown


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
    assert len(shown) < 65536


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


FAKE_GH = """#!/usr/bin/env python3
import json, os, re, subprocess, sys
from pathlib import Path
store = Path(os.environ["STORE"])
comments = json.loads(store.read_text())
args = sys.argv[1:]
body = next((arg[5:] for arg in args if arg.startswith("body=")), None)
if any(arg.endswith("/pulls/7") for arg in args):
    print("open abc123 current")
elif body is None:
    query = args[args.index("--jq") + 1]
    print(subprocess.run(["jq", "-r", query], input=json.dumps(comments), text=True, capture_output=True, check=True).stdout, end="")
elif "PATCH" in args:
    number = int(re.search(r"issues/comments/(\\d+)$", " ".join(a for a in args if "comments/" in a))[1])
    next(c for c in comments if c["id"] == number)["body"] = body
else:
    assert any(arg.endswith("/issues/7/comments") for arg in args)
    comments.append({"id": len(comments) + 1, "user": {"login": "github-actions[bot]"}, "body": body})
store.write_text(json.dumps(comments))
"""


@pytest.fixture
def post(tmp_path: Path) -> Any:
    job = yaml.safe_load((ROOT / "examples/ci/specular-ci.yml").read_text())["jobs"]["comment"]
    (step,) = job["steps"]
    command = tmp_path / "bin/gh"
    command.parent.mkdir()
    command.write_text(FAKE_GH)
    command.chmod(0o755)
    store = tmp_path / "comments.json"
    store.write_text("[]")

    def run(
        comment: str, *, report: str = "", before: list[dict[str, Any]] | None = None, base: str = ""
    ) -> list[dict[str, Any]]:
        if before is not None:
            store.write_text(json.dumps(before))
        environment = {
            **{name: "" for name in step["env"]},
            "PATH": f"{command.parent}:{os.environ['PATH']}",
            "STORE": str(store),
            "GITHUB_REPOSITORY": "example/project",
            "PR": "7",
            "HEAD": "abc123",
            "FEEDBACK_BASE": base,
            "RUN": "https://run",
            "COMMENT": comment,
            "REPORT": report,
        }
        result = subprocess.run(["bash", "-c", step["run"]], env=environment, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        after: list[dict[str, Any]] = json.loads(store.read_text())
        return after

    return run


def comment(number: int, body: str, login: str = "github-actions[bot]") -> dict[str, Any]:
    return {"id": number, "user": {"login": login}, "body": body}


def test_the_job_posts_one_comment_and_updates_it(post: Any) -> None:
    first = "<!-- specular-ci 100 -->\n### Specular CI: Failed\n\n- `$(touch x) \"'` é"
    (posted,) = post(first, report="https://report")
    assert posted["body"] == first + "\n\n[Report](https://report) | [Actions run](https://run)"
    (updated,) = post("<!-- specular-ci 200 -->\n### Specular CI: Passed")
    assert updated["body"] == "<!-- specular-ci 200 -->\n### Specular CI: Passed\n\n[Actions run](https://run)"


def test_the_job_does_not_replace_a_later_check(post: Any) -> None:
    before = [comment(1, "<!-- specular-ci 200 -->\nlater")]
    assert post("<!-- specular-ci 199 -->\nearlier", before=before) == before


def test_the_job_leaves_other_comments_alone(post: Any) -> None:
    others = [
        comment(1, "<!-- specular-ci 1 -->\ncopied by a person", "alice"),
        comment(2, "Another workflow"),
        comment(3, "Quotes <!-- specular-ci 1 -->"),
    ]
    after = post("<!-- specular-ci 100 -->\nnew", before=others)
    assert after[:3] == others and len(after) == 4


def test_a_check_that_was_killed_is_shown_as_incomplete(post: Any) -> None:
    (posted,) = post("", before=[comment(1, "<!-- specular-ci 100 -->\n### Specular CI: Passed")])
    marker, _, body = posted["body"].partition("\n")
    assert int(marker.split()[2]) > 100
    assert body == (
        "### Specular CI: Incomplete\n\nChecked commit: abc123\n\n"
        "The check did not finish. The Actions run shows why.\n\n[Actions run](https://run)"
    )


def test_only_feedback_for_the_current_target_updates_the_report(post: Any) -> None:
    before = [comment(1, "<!-- specular-ci 100 -->\nFailed")]
    refreshed = "<!-- specular-ci 200 -->\nPassed"
    assert post(refreshed, before=before, base="old") == before
    updated = post(refreshed, before=before, base="current")
    assert len(updated) == 1 and updated[0]["body"].startswith(refreshed)


def test_only_the_comment_job_can_write() -> None:
    workflow = yaml.safe_load((ROOT / "examples/ci/specular-ci.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["check"]
    job = workflow["jobs"]["comment"]
    assert job["permissions"] == {"pull-requests": "write"}
    assert job["runs-on"] == "ubuntu-latest"
    assert not any("uses" in step for step in job["steps"])
