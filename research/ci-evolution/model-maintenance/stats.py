"""Summarize the runs, time, cost and bugs of a period."""

import argparse
import json
import math
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import cost


def warn(error):
    print(f"Skipped: {error}", file=sys.stderr)


def find(folders):
    """The state of every run in the folders. Each run counts once."""
    runs = {}
    for folder in folders:
        for path, names, files in os.walk(folder.resolve(), onerror=warn):
            if "run.json" not in files:
                continue
            file = Path(path, "run.json")
            try:
                state = json.loads(file.read_text())
            except (OSError, ValueError) as error:
                warn(f"{file}: {error}")
                continue
            # Other tools write a run.json too.
            if isinstance(state, dict) and {"turns", "usage", "status"} <= state.keys():
                runs[path] = state
                names.clear()
    return list(runs.values())


def find_bugs(runs):
    """When each bug was found, if a test reproduced it, and if it was then ignored. Once per bug history."""
    reports, found = {}, []
    for state in runs:
        for name, bug in state.get("bugs", {}).items():
            reports.setdefault((state["ci"]["directory"], name), []).append(bug)
    for bugs in reports.values():
        first = min(bugs, key=lambda bug: bug["reported"])
        # Otherwise the run that found it is not in the folders.
        if not first["reported_before"]:
            reproduced = [bug["reproduced"] for bug in bugs if "reproduced" in bug]
            started = min(reproduced, default=first["reported"])
            ignored = any(bug.get("ignored", 0) >= started for bug in bugs)
            found.append((started, bool(reproduced), ignored))
    return found


def summarize(runs, since=None, until=None):
    """Add up the turns that started in the period. A run belongs to it if it has such a turn."""

    def within(started):
        day = datetime.fromtimestamp(started).date()
        return (since or day) <= day <= (until or day)

    statuses, counted, undated, recorded = Counter(), [], 0, []
    for state in runs:
        inside = []
        for usage in cost.turns(state):
            if since or until:
                if "started" not in usage:
                    undated += 1
                    continue
                if not within(usage["started"]):
                    continue
            inside.append(usage)
        if inside:
            statuses[state["status"].split()[0]] += 1
            counted += inside
            recorded.append("bugs" in state)
    times = [usage.get("seconds") for usage in counted]
    bugs, ignored = Counter(), Counter()
    for started, reproduced, dismissed in find_bugs(runs):
        if within(started):
            bugs[reproduced] += 1
            ignored[reproduced] += dismissed
    return {
        "runs": dict(statuses),
        "seconds": math.fsum(time for time in times if time is not None),
        "time_complete": None not in times,
        "cost": cost.add(counted) if counted else {"usd": 0, "complete": True},
        "undated": undated,
        "bugs": bugs[True] if any(recorded) or not recorded else None,
        "bugs_complete": all(recorded),
        "ignored": ignored[True],
        "unconfirmed": bugs[False],
        "unconfirmed_ignored": ignored[False],
    }


def bug_count(count, ignored, complete=True):
    notes = [f"{ignored} ignored"] if ignored else []
    if not complete:
        notes.append("incomplete")
    return f"{count} ({', '.join(notes)})" if notes else str(count)


def describe(summary):
    runs = summary["runs"]
    minutes = round(summary["seconds"] / 60)
    statuses = ", ".join(f"{count} {status}" for status, count in sorted(runs.items()))
    lines = [
        f"Runs: {sum(runs.values())}" + (f" ({statuses})" if runs else ""),
        f"Time: {minutes // 60}h {minutes % 60:02}m" + ("" if summary["time_complete"] else " (incomplete)"),
        cost.describe(summary["cost"]),
    ]
    if (bugs := summary["bugs"]) is None:
        lines.append("Bugs found: unknown")
    else:
        lines.append(f"Bugs found: {bug_count(bugs, summary['ignored'], summary['bugs_complete'])}")
    if summary["unconfirmed"]:
        possible = bug_count(summary["unconfirmed"], summary["unconfirmed_ignored"])
        lines.append(f"Possible bugs, not reproduced: {possible}")
    if bugs:
        usd, complete = summary["cost"]["usd"], summary["cost"]["complete"] and summary["bugs_complete"]
        share = {"usd": None if usd is None else usd / bugs, "complete": complete}
        lines.append(cost.describe(share).replace("Cost", "Cost per bug", 1))
    if summary["undated"]:
        lines.append(f"Turns without a start date, not counted: {summary['undated']}")
    return "\n".join(lines)


def day(text):
    return datetime.strptime(text, "%Y-%m-%d").date()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs="+", help="Runs, or folders that contain runs")
    parser.add_argument("--since", type=day, metavar="YYYY-MM-DD", help="First day of the period")
    parser.add_argument("--until", type=day, metavar="YYYY-MM-DD", help="Last day of the period")
    args = parser.parse_args(argv)
    if args.since and args.until and args.since > args.until:
        parser.error("--since is after --until")
    for folder in args.folders:
        if not folder.is_dir():
            parser.error(f"No folder {folder}")
    runs = find(args.folders)
    if not runs:
        parser.error("No runs found")
    print(describe(summarize(runs, args.since, args.until)))


if __name__ == "__main__":
    main()
