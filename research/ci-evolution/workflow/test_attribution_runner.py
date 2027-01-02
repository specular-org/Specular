"""Offline process and wire-format checks for attribution helpers."""

import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from attribution_runner import invoke


class AttributionRunnerTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tool = Path(folder.name) / "private helper; no shell"

    def helper(self, body):
        self.tool.write_text(f"#!{sys.executable}\nimport os, sys, time\nfrom pathlib import Path\n{body}\n")
        self.tool.chmod(0o700)
        return self.tool

    def test_one_request_on_stdin_and_no_arguments(self):
        helper = self.helper(
            "import json\nassert len(sys.argv) == 1\n"
            "print('private' * 100000, file=sys.stderr)\n"
            "print(json.dumps({'size': len(json.load(sys.stdin)['data']), 'ok': '✓'}))"
        )
        result = invoke(helper, {"data": "x" * 200000}, time.monotonic() + 3)
        self.assertEqual(result, {"size": 200000, "ok": "✓"})

    def test_only_one_strict_json_object(self):
        for raw in (
            b"",
            b"[]",
            b"{} {}",
            b'{"private":{"k":1,"k":2}}',
            b'{"k":"\xff"}',
            rb'{"k":"\ud800"}',
            b'{"k":NaN}',
            b'{"k":1e999}',
            b'{"k":' + b"[" * 2000 + b"]" * 2000 + b"}",
        ):
            with self.subTest(raw=raw[:30]), self.assertRaises(ValueError) as error:
                invoke(self.helper(f"sys.stdout.buffer.write({raw!r})"), {}, time.monotonic() + 3)
            self.assertNotIn("private", str(error.exception))

    def test_output_limit_includes_whitespace_and_stops_a_live_writer(self):
        body = "sys.stdout.buffer.write(b'{}'.ljust(65536))"
        self.assertEqual(invoke(self.helper(body), {}, time.monotonic() + 3), {})
        helper = self.helper(body + "\nprint(' ', end='', flush=True)\ntime.sleep(5)")
        with self.assertRaisesRegex(ValueError, "large|limit"):
            invoke(helper, {}, time.monotonic() + 3)

    def test_failures_do_not_echo_paths_or_diagnostics(self):
        missing = self.tool.with_suffix(".missing")
        for path in (Path("private"), missing, self.helper("print('{}')\nsys.exit('private')")):
            with self.subTest(path=path), self.assertRaises(ValueError) as error:
                invoke(path, {}, time.monotonic() + 3)
            self.assertNotIn("private", str(error.exception))

    def test_invalid_request_or_deadline_prevents_launch(self):
        marker = self.tool.with_suffix(".started")
        helper = self.helper(f"Path({str(marker)!r}).touch()")
        with self.assertRaisesRegex(ValueError, "request"):
            invoke(helper, {"bad": float("nan")}, time.monotonic() + 3)
        for deadline in (time.monotonic() - 1, float("inf"), None):
            with self.subTest(deadline=deadline), self.assertRaisesRegex(ValueError, "time|deadline"):
                invoke(helper, {}, deadline)
        self.assertFalse(marker.exists())

    def test_deadline_covers_wait_after_stdout_closes(self):
        start = time.monotonic()
        with self.assertRaisesRegex(ValueError, "time"):
            invoke(self.helper("os.close(1)\ntime.sleep(5)"), {}, start + 0.3)
        self.assertLess(time.monotonic() - start, 2)

    def test_timeout_kills_grandchild_holding_stdout_after_helper_exit(self):
        marker = self.tool.with_suffix(".alive")
        helper = self.helper(
            f"if os.fork(): os._exit(0)\nmarker = Path({str(marker)!r})\n"
            "marker.touch()\ntime.sleep(0.7)\nmarker.unlink()"
        )
        with self.assertRaisesRegex(ValueError, "time"):
            invoke(helper, {}, time.monotonic() + 0.4)
        self.assertTrue(marker.exists())
        time.sleep(0.75)
        self.assertTrue(marker.exists())

    def test_exit_does_not_leave_background_job(self):
        marker = self.tool.with_suffix(".late")
        helper = self.helper(
            "if os.fork():\n    print('{}')\n    sys.exit(0)\n"
            f"os.close(1)\ntime.sleep(0.25)\nPath({str(marker)!r}).touch()"
        )
        self.assertEqual(invoke(helper, {}, time.monotonic() + 2), {})
        time.sleep(0.4)
        self.assertFalse(marker.exists())
