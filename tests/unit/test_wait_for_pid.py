"""Tests for scripts/infra/wait_for_pid.sh with and without GNU tail and timeout."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WAIT = REPO_ROOT / "scripts" / "infra" / "wait_for_pid.sh"
TOOLS = ("awk", "cat", "date", "grep", "head", "sed", "sleep", "tr")
BASH = shutil.which("bash") or "/bin/bash"

BSD_TAIL = """#!/bin/sh
for arg in "$@"; do
    case $arg in --pid*) echo "tail: unrecognized option '$arg'" >&2; exit 1 ;; esac
done
exec {tail} "$@"
"""

# Records its arguments; follows a pid the way GNU `tail --pid -f` does.
GNU_TAIL = """#!/bin/sh
echo "$*" >> {log}
case $1 in --pid=*) pid=${{1#--pid=}} ;; *) exec {tail} "$@" ;; esac
[ "$2" = "-f" ] || exit 0
while kill -0 "$pid" 2>/dev/null; do sleep 0.2; done
"""

GNU_TIMEOUT = """#!/bin/sh
echo "$*" >> {log}
shift
exec "$@"
"""


class TestWaitForPid(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            found = shutil.which(tool)
            assert found, tool
            (self.bin / tool).symlink_to(found)
        self.real_tail = shutil.which("tail")
        assert self.real_tail
        self.tail_log = self.root / "tail.log"
        self.timeout_log = self.root / "timeout.log"

    def tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(body.format(tail=self.real_tail, log=self.root / f"{name}.log"))
        path.chmod(0o755)

    def job(self, seconds: float) -> int:
        proc = subprocess.Popen(["sleep", str(seconds)])
        threading.Thread(target=proc.wait, daemon=True).start()
        self.addCleanup(proc.kill)
        return proc.pid

    def wait(self, *args: str) -> tuple[subprocess.CompletedProcess[str], float]:
        start = time.monotonic()
        result = subprocess.run(
            [BASH, str(WAIT), *args],
            capture_output=True,
            text=True,
            env={"PATH": str(self.bin)},
            timeout=60,
            check=False,
        )
        return result, time.monotonic() - start


class TestWithoutGnuTools(TestWaitForPid):
    """Stock macOS: BSD tail without --pid, and no timeout."""

    def setUp(self) -> None:
        super().setUp()
        self.tool("tail", BSD_TAIL)

    def test_waits_until_the_job_exits(self) -> None:
        for timeout in ("1m", "none", "0", "inf", "infinity", "1e3", "+5"):
            with self.subTest(timeout=timeout):
                result, elapsed = self.wait("--pid", str(self.job(2)), "--timeout", timeout, "--quiet")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertGreaterEqual(elapsed, 1.5)
                self.assertIn("exited after", result.stdout)

    def test_times_out_while_the_job_runs(self) -> None:
        for timeout, least in (("1", 1), ("1s", 1), ("1.5s", 2), ("0.02m", 2)):
            with self.subTest(timeout=timeout):
                result, elapsed = self.wait("--pid", str(self.job(30)), "--timeout", timeout, "--quiet")
                self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
                self.assertIn("OUTER TIMEOUT", result.stdout)
                self.assertGreaterEqual(elapsed, least)
                self.assertLess(elapsed, least + 3)

    def test_rejects_a_bad_timeout(self) -> None:
        for timeout in ("abc", "5x", "e3", "1e", "-5", "1 m", ".", "s", "0x10", ""):
            with self.subTest(timeout=timeout):
                result, _ = self.wait("--pid", str(self.job(30)), "--timeout", timeout)
                self.assertEqual(result.returncode, 2)
                self.assertIn("invalid timeout", result.stderr)

    def test_pid_file_and_log_summary(self) -> None:
        pid_file = self.root / "tlc.log.pid"
        log = self.root / "tlc.log"
        pid_file.write_text(f"{self.job(1)}\n")
        log.write_text("Model checking completed. No error has been found.\nFinished in 01s at (2026-12-16)\n")
        result, _ = self.wait("--pid-file", str(pid_file), "--timeout", "30s", "--log", str(log))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--- log summary", result.stdout)
        self.assertIn("Finished in 01s", result.stdout)

    def test_job_already_gone(self) -> None:
        pid = self.job(0)
        time.sleep(0.5)
        result, _ = self.wait("--pid", str(pid), "--quiet")
        self.assertEqual(result.returncode, 3)


class TestWithGnuTools(TestWaitForPid):
    """Linux: GNU tail --pid under GNU timeout."""

    def setUp(self) -> None:
        super().setUp()
        self.tool("tail", GNU_TAIL)

    def test_uses_tail_under_timeout(self) -> None:
        self.tool("timeout", GNU_TIMEOUT)
        pid = self.job(1)
        result, _ = self.wait("--pid", str(pid), "--timeout", "1m", "--quiet")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.timeout_log.read_text(), f"1m tail --pid={pid} -f /dev/null\n")

    def test_waits_without_timeout_when_none(self) -> None:
        pid = self.job(1)
        result, _ = self.wait("--pid", str(pid), "--timeout", "none", "--quiet")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"--pid={pid} -f /dev/null", self.tail_log.read_text())

    def test_falls_back_when_timeout_is_missing(self) -> None:
        pid = self.job(30)
        result, _ = self.wait("--pid", str(pid), "--timeout", "1s", "--quiet")
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertNotIn("-f /dev/null", self.tail_log.read_text())


@unittest.skipUnless(
    subprocess.run(["tail", "--pid=1", "-n", "0", "/dev/null"], capture_output=True, check=False).returncode == 0,
    "needs GNU tail",
)
class TestRealGnuTools(unittest.TestCase):
    def test_times_out_with_real_tools(self) -> None:
        proc = subprocess.Popen(["sleep", "30"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        result = subprocess.run(
            [BASH, str(WAIT), "--pid", str(proc.pid), "--timeout", "1s", "--quiet"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
