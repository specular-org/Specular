"""Offline checks for the summary of a period."""

import io
import json
import os
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import stats


def turn(start, usd=1.0, seconds=60.0, **extra):
    """A turn that started at a local time."""
    started = datetime.strptime(start, "%Y-%m-%d %H:%M").timestamp()
    return {"started": started, "seconds": seconds, "cost_usd": usd, "complete": usd is not None, **extra}


def bug(reported, reproduced=None, before=False, ignored=None):
    """What a run keeps about a bug, with local times."""
    times = {"reported": reported, "reproduced": reproduced, "ignored": ignored}
    dates = {name: datetime.strptime(at, "%Y-%m-%d %H:%M").timestamp() for name, at in times.items() if at}
    return {**dates, "reported_before": before}


class StatsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.zone("UTC")

    def zone(self, name):
        patcher = patch.dict(os.environ, TZ=name)
        patcher.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(patcher.stop)

    def write(self, name, *usage, status="completed", **extra):
        turns = [f"{index:02}-model" for index in range(1, len(usage) + 1)]
        recorded = {name: entry for name, entry in zip(turns, usage, strict=True) if entry is not None}
        state = {"status": status, "sessions": {}, "turns": turns, "usage": recorded, **extra}
        if "bugs" in extra:
            state.setdefault("ci", {"directory": "/ci/main"})
        (self.root / name).mkdir(parents=True)
        (self.root / name / "run.json").write_text(json.dumps(state))

    def main(self, *argv, folders=("",)):
        self.errors = io.StringIO()
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(self.errors):
            stats.main([*(str(self.root / folder) for folder in folders), *argv])
        return output.getvalue().splitlines()

    def refuse(self, message, *argv, folders=("",)):
        with self.assertRaises(SystemExit) as stop:
            self.main(*argv, folders=folders)
        self.assertEqual(stop.exception.code, 2)
        self.assertIn(message, self.errors.getvalue())

    def test_all_runs(self):
        self.write("a", turn("2026-12-01 10:00", 1.25, 3000), turn("2026-12-01 11:00", 0.5, 1500))
        self.write("b", turn("2026-11-01 10:00", 2.0, 2700), status="needs_review")
        self.write("c", turn("2026-10-01 10:00", 0.25, 0), status="completed")
        expected = ["Runs: 3 (2 completed, 1 needs_review)", "Time: 2h 00m", "Cost: $4.00", "Bugs found: unknown"]
        self.assertEqual(self.main(), expected)

    def test_both_days_belong_to_the_period(self):
        for zone in ("UTC", "Asia/Dhaka", "America/New_York"):
            with self.subTest(zone=zone):
                self.zone(zone)
                for index, start in enumerate(
                    ("2026-11-30 23:59", "2026-12-01 00:00", "2026-12-31 23:59", "2027-01-01 00:00")
                ):
                    self.write(f"{zone}/{index}", turn(start, 10**index))
                for argv, cost in (
                    (("--since", "2026-12-01", "--until", "2026-12-31"), 110),
                    (("--since", "2026-12-01"), 1110),
                    (("--until", "2026-12-31"), 111),
                    (("--since", "2026-12-31", "--until", "2026-12-31"), 100),
                    (("--since", "0001-01-01", "--until", "9999-12-31"), 1111),
                ):
                    self.assertEqual(self.main(*argv, folders=[zone])[2], f"Cost: ${cost}.00")

    def test_a_run_repaired_later_belongs_to_both_periods(self):
        self.write("a", turn("2026-11-30 10:00", 3, 600), turn("2026-12-02 10:00", 4, 1200))
        november = self.main("--until", "2026-11-30")
        december = self.main("--since", "2026-12-01")
        self.assertEqual(november[:3], ["Runs: 1 (1 completed)", "Time: 0h 10m", "Cost: $3.00"])
        self.assertEqual(december[:3], ["Runs: 1 (1 completed)", "Time: 0h 20m", "Cost: $4.00"])

    def test_missing_values_are_marked(self):
        self.write("a", turn("2026-12-01 10:00"), turn("2026-12-01 11:00", None, None), status="running 02-model")
        expected = ["Runs: 1 (1 running)", "Time: 0h 01m (incomplete)", "Cost: $1.00 (incomplete)"]
        self.assertEqual(self.main()[:3], expected)
        self.write("b", turn("2026-10-01 10:00", None))
        self.assertEqual(self.main("--until", "2026-10-31")[1:3], ["Time: 0h 01m", "Cost: unknown"])
        self.write("c", turn("2026-09-01 10:00", 0.5, complete=False))
        self.assertEqual(self.main("--until", "2026-09-30")[1:3], ["Time: 0h 01m", "Cost: $0.50 (incomplete)"])

    def test_turns_from_before_the_start_was_recorded(self):
        old = {"seconds": 60, "cost_usd": 1.0, "complete": True}
        self.write("a", None, old, turn("2026-12-01 10:00"))
        self.assertEqual(
            self.main()[:3], ["Runs: 1 (1 completed)", "Time: 0h 02m (incomplete)", "Cost: $2.00 (incomplete)"]
        )
        expected = ["Runs: 1 (1 completed)", "Time: 0h 01m", "Cost: $1.00", "Bugs found: unknown"]
        self.assertEqual(self.main("--since", "2026-12-01"), [*expected, "Turns without a start date, not counted: 2"])

    def test_nothing_in_the_period(self):
        self.write("a", turn("2026-12-01 10:00"))
        self.write("b", status="failed")
        expected = ["Runs: 0", "Time: 0h 00m", "Cost: $0.00", "Bugs found: 0"]
        self.assertEqual(self.main("--since", "2027-01-01"), expected)
        self.assertEqual(self.main()[0], "Runs: 1 (1 completed)")

    def test_cost_per_bug_includes_runs_without_a_bug(self):
        day = "2026-12-01 10:00"
        self.write("a", turn(day, 3), bugs={"BUG-1": bug(day, day), "BUG-2": bug(day, day), "BUG-3": bug(day)})
        self.write("b", turn(day, 2), bugs={})
        self.write("c", turn(day, 1), bugs={}, status="incomplete")
        self.assertEqual(
            self.main()[2:],
            ["Cost: $6.00", "Bugs found: 2", "Possible bugs, not reproduced: 1", "Cost per bug: $3.00"],
        )
        self.assertEqual(self.main(folders=["b"])[2:], ["Cost: $2.00", "Bugs found: 0"])

    def test_a_bug_counts_once_when_it_was_first_found(self):
        first, push, later = "2026-11-30 23:59", "2026-12-01 00:00", "2026-12-05 10:00"
        # Named so that the order of the folders is not the order of the runs.
        self.write("c", turn(first), bugs={"BUG-1": bug(first, first)})
        self.write("b", turn(push), bugs={"BUG-1": bug(push, push)})
        self.write("a", turn(later), bugs={"BUG-1": bug(later, later, before=True)})
        self.assertEqual(self.main()[3], "Bugs found: 1")
        self.assertEqual(
            self.main("--until", "2026-11-30")[2:], ["Cost: $1.00", "Bugs found: 1", "Cost per bug: $1.00"]
        )
        self.assertEqual(self.main("--since", "2026-12-01")[2:], ["Cost: $2.00", "Bugs found: 0"])
        self.assertEqual(self.main(folders=["a"])[3:], ["Bugs found: 0"])

    def test_a_bug_reproduced_later_counts_on_that_day(self):
        self.write("a", turn("2026-11-01 10:00"), bugs={"BUG-1": bug("2026-11-01 10:00")})
        self.assertEqual(self.main()[3:], ["Bugs found: 0", "Possible bugs, not reproduced: 1"])
        known = bug("2026-12-01 10:00", "2026-12-01 10:00", before=True)
        self.write("b", turn("2026-12-01 10:00"), bugs={"BUG-1": known})
        self.assertEqual(self.main("--until", "2026-11-30")[3:], ["Bugs found: 0"])
        self.assertEqual(self.main("--since", "2026-12-01")[3:], ["Bugs found: 1", "Cost per bug: $1.00"])

    def test_ignored_bugs_are_marked(self):
        day, later = "2026-12-01 10:00", "2027-01-05 10:00"
        self.write("a", turn(day, 6), bugs={"BUG-1": bug(day, day), "BUG-2": bug(day, day, ignored=later)})
        self.write("b", turn(day, 0), bugs={"BUG-3": bug(day), "BUG-4": bug(day, ignored=later)})
        found = ["Bugs found: 2 (1 ignored)", "Possible bugs, not reproduced: 2 (1 ignored)", "Cost per bug: $3.00"]
        self.assertEqual(self.main()[3:], found)
        self.assertEqual(self.main("--until", "2026-12-31")[3:], found)
        self.assertEqual(self.main("--since", "2027-01-01")[3:], ["Bugs found: 0"])
        self.write("c", turn(day, 0))
        self.assertEqual(self.main()[3], "Bugs found: 2 (1 ignored, incomplete)")

    def test_a_bug_ignored_in_any_run_stays_marked(self):
        day, ignored, push = "2026-12-01 10:00", "2026-12-01 12:00", "2026-12-02 10:00"
        self.write("b", turn(day), bugs={"BUG-1": bug(day, day, ignored=ignored)})
        self.write("a", turn(push), bugs={"BUG-1": bug(push, push, before=True)})
        self.assertEqual(self.main()[3], "Bugs found: 1 (1 ignored)")
        other = {"directory": "/ci/release"}
        self.write("c", turn(push), bugs={"BUG-1": bug(push, push)}, ci=other)
        self.assertEqual(self.main()[3], "Bugs found: 2 (1 ignored)")

    def test_ignoring_a_finding_before_a_test_reproduced_it(self):
        day, ignored, push = "2026-12-01 10:00", "2026-12-01 12:00", "2026-12-02 10:00"
        self.write("a", turn(day), bugs={"BUG-1": bug(day, ignored=ignored)})
        self.assertEqual(self.main()[3:], ["Bugs found: 0", "Possible bugs, not reproduced: 1 (1 ignored)"])
        self.write("b", turn(push), bugs={"BUG-1": bug(push, push, before=True)})
        self.assertEqual(self.main()[3], "Bugs found: 1")
        self.write("c", turn(push), bugs={"BUG-1": bug(push, push, before=True, ignored="2026-12-02 12:00")})
        self.assertEqual(self.main()[3], "Bugs found: 1 (1 ignored)")

    def test_histories_are_separate(self):
        day = "2026-12-01 10:00"
        for name in ("main", "release"):
            self.write(name, turn(day), bugs={"BUG-1": bug(day, day)}, ci={"directory": f"/ci/{name}"})
        self.assertEqual(self.main()[3], "Bugs found: 2")

    def test_runs_without_bug_records_are_marked(self):
        day = "2026-12-01 10:00"
        self.write("a", turn(day, 3), bugs={"BUG-1": bug(day, day)})
        self.write("b", turn(day, 1))
        expected = ["Cost: $4.00", "Bugs found: 1 (incomplete)", "Cost per bug: $4.00 (incomplete)"]
        self.assertEqual(self.main()[2:], expected)
        self.assertEqual(self.main(folders=["b"])[3:], ["Bugs found: unknown"])

    def test_cost_per_bug_needs_a_complete_cost(self):
        day = "2026-12-01 10:00"
        self.write("a", turn(day, None), bugs={"BUG-1": bug(day, day)})
        self.assertEqual(self.main()[3:], ["Bugs found: 1", "Cost per bug: unknown"])
        self.write("b", turn(day, 0.5), bugs={})
        self.assertEqual(self.main()[3:], ["Bugs found: 1", "Cost per bug: $0.50 (incomplete)"])

    def test_find_each_run_once(self):
        self.write("ci/runs/1/workflow", turn("2026-12-01 10:00"))
        self.write("ci/runs/1/workflow/inputs/copy", turn("2026-12-01 10:00"))
        self.write("ci/runs/2/workflow", turn("2026-12-01 10:00"))
        (self.root / "link").symlink_to(self.root / "ci")
        for folders in (["ci"], ["ci/runs/1/workflow", "ci/runs/2"], ["", "ci", "link", "ci/runs/1"]):
            self.assertEqual(self.main(folders=folders)[0], "Runs: 2 (2 completed)")

    def test_other_files_named_run_json(self):
        self.write("tool/runs/1", turn("2026-12-01 10:00"))
        for name, text in (("tool", '{"turns": 3, "status": "ok"}'), ("list", "[]"), ("cut", '{"turns": [')):
            (self.root / name).mkdir(exist_ok=True)
            (self.root / name / "run.json").write_text(text)
        self.assertEqual(self.main()[0], "Runs: 1 (1 completed)")
        self.assertRegex(self.errors.getvalue(), r"^Skipped: \S+/cut/run\.json: [^\n]+\n$")

    def test_refusals(self):
        self.refuse("No runs found")
        self.refuse("No folder", folders=["missing"])
        self.write("a", turn("2026-12-01 10:00"))
        self.refuse("--since is after --until", "--since", "2026-12-02", "--until", "2026-12-01")
        for text in ("yesterday", "2026-13-01", "2026-12-01T10:00", "20261201", ""):
            self.refuse("invalid day", f"--since={text}")


if __name__ == "__main__":
    unittest.main()
