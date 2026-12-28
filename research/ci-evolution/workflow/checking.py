"""Install a private TLC workspace and assess the evidence of the TLC review."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from watch.history import history, report

HERE = Path(__file__).resolve().parent
WATCH = HERE / "watch"
JDK_HELP = "Put java, javac and jar from the same JDK (21 or later) on PATH."


def java_version(tool):
    try:
        result = subprocess.run([tool, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError as error:
        raise ValueError(f"Cannot run {tool}: {error}. {JDK_HELP}") from error
    match = re.search(r"^(?:openjdk|java|javac)\s+(\d+)", result.stdout, re.MULTILINE)
    if result.returncode or not match:
        raise ValueError(f"Cannot determine the version of {tool}. {JDK_HELP}")
    return int(match[1])


def install(work, jar):
    if not jar or not Path(jar).is_file():
        raise ValueError("The TLC review needs TLA2TOOLS pointing to the tested tla2tools.jar")
    version = java_version("java")
    compiler = java_version("javac")
    if version < 21 or version != compiler:
        raise ValueError(f"Found java {version} and javac {compiler}. {JDK_HELP}")
    observer = "CheckObserverClassFile" if version >= 24 else "CheckObserver"
    exports = [] if version >= 24 else ["--add-exports", "java.base/jdk.internal.org.objectweb.asm=ALL-UNNAMED"]
    tools = work / "tools"
    tools.mkdir()
    (work / ".runs").mkdir()
    for name in ("tlc", "observer.py", "history.py", "TOOLS.md"):
        shutil.copy2(WATCH / name, work / name)
    target = tools / "tla2tools.jar"
    shutil.copyfile(jar, target)
    if modules := os.getenv("TLC_COMMUNITY_MODULES"):
        shutil.copyfile(modules, tools / "CommunityModules-deps.jar")
    classes = tools / "classes"
    classes.mkdir()
    manifest = tools / "agent.mf"
    manifest.write_text(f"Premain-Class: {observer}\n\n")
    sources = [WATCH / f"{name}.java" for name in (observer, "WatchEvents", "ConfigList")]
    log = tools / "build.log"
    try:
        with log.open("w") as stream:
            for cmd in (
                ["javac", *exports, "-cp", target, "-d", classes, *sources],
                ["jar", "cfm", tools / "check-observer.jar", manifest, "-C", classes, "."],
            ):
                subprocess.run(cmd, stdout=stream, stderr=subprocess.STDOUT, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        detail = log.read_text(errors="replace").strip()[:1500] if log.is_file() else ""
        raise ValueError(
            f"Cannot build the TLC observer with JDK {version} and {jar}. {JDK_HELP}\n{detail or error}"
        ) from error
    (tools / "jdk-version").write_text(str(version))
    return hashlib.sha256(target.read_bytes()).hexdigest()


def check_runtime(work):
    """Never replace the observer or its evidence in an interrupted workspace."""
    marker = work / "tools/jdk-version"
    version = java_version("java")
    # Workspaces created before the marker used the internal ASM package, removed in JDK 25.
    built = int(marker.read_text()) if marker.is_file() else 21
    if version < built or (version >= 25 and built < 24):
        raise ValueError("The TLC observer was built for a different JDK. Restore it or resume with --fresh-context.")


def inventory(work):
    """List what each configuration enables. Repeated at the end, because the review may edit the suite."""
    tools = work / "tools"
    configs = sorted((work / "spec").glob("*.cfg"))
    found = {}
    if configs:
        # Use the same TLC parser as the run. Keep PROPERTY outside the state monitor.
        cp = os.pathsep.join([str(tools / "classes"), str(tools / "tla2tools.jar")])
        proc = subprocess.run(
            ["java", f"-Djava.io.tmpdir={tools}", "-cp", cp, "ConfigList"],
            input="".join(str(p.resolve()) + "\n" for p in configs),
            capture_output=True,
            text=True,
            check=True,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("CFG\t"):
                _, path, invs, props = line.split("\t")
                found[Path(path).name] = {
                    "invariants": list(filter(None, invs.split(","))),
                    "properties": list(filter(None, props.split(","))),
                }
        for path in configs:
            found.setdefault(path.name, {"error": "TLC configuration was not parsed"})
    (work / "obligations.json").write_text(json.dumps(found, indent=2) + "\n")


def finalize(work, text):
    logs = work / ".runs"
    summary = history(logs)
    report(logs, summary)
    calls = summary["calls"]
    groups = summary["groups"]
    supplied = json.loads((work / "obligations.json").read_text())
    required = {
        name for entry in supplied.values() for role in ("invariants", "properties") for name in entry.get(role, [])
    }
    review = []
    if any(entry.get("error") for entry in supplied.values()):
        review.append("Unparsed supplied configuration")
    if (text.strip().splitlines() or [""])[0].strip("#* `\t") != "CHECKED":
        review.append("Reviewer did not report CHECKED")
    if not calls:
        review.append("No TLC calls")
    if not groups:
        review.append("No measured state scenarios")
    if any(not c["result"] for c in calls):
        review.append("Incomplete invocation")
    if summary["missing_invariants"]:
        review.append("No candidate evidence for supplied invariants")
    missing = summary["missing_groups"]
    failed = [
        f"{i}/{g['label']}"
        for i, g in enumerate(groups, 1)
        if any(r["failed"] and not r["invalid"] and r["candidate"] for r in g["runs"])
    ]
    # Some candidate suites ship predicates but no configuration. Keep failures
    # actually measured by a watch even when the supplied inventory is empty.
    watched = {n for g in groups for r in g["runs"] if r["candidate"] and not r["invalid"] for n in r["failed"]}
    declared = {
        n
        for c in calls
        if c["candidate"]
        for n in c["result"].get("violations", {})
        if n in required or n == "__temporal__"
    }
    violations = sorted(watched | declared)
    if missing:
        review.append("Scenarios missing joint evidence")
    if failed or violations:
        review.append("Property violations need review")
    return dict(
        incomplete=any(not c["result"] for c in calls)
        or not any(
            c["candidate"]
            and not c["evidence"].get("invalid")
            and not c["result"].get("error")
            and not c["result"].get("timeout")
            for c in calls
        ),
        calls=len(calls),
        seconds=round(sum(c["result"].get("seconds", 0) for c in calls), 3),
        definitions=len(groups),
        missing=missing,
        failed=failed,
        violations=violations,
        missing_invariants=summary["missing_invariants"],
        review=review,
    )
