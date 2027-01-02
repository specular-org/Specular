"""Exercise the optional shortlist against real, local Git histories."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from attribution_git import rank

BUG = {"witness": {"file": "service.py", "symbol": "handle"}, "title": "Queue overflow", "detail": "Dropped lease"}


class GitRankingTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        self.init("sha1")

    def init(self, algorithm):
        self.git("init", "-q", "-b", "main", f"--object-format={algorithm}")
        self.git("config", "user.email", "local@example.org")
        self.git("config", "user.name", "Test")
        self.base = self.commit("handle(0)")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def commit(self, text, path="service.py"):
        (self.repo / path).write_text(text + "\n")
        self.git("add", "--", path)
        self.git("commit", "-qm", "handle queue lease")
        return self.git("rev-parse", "HEAD")

    def test_only_changed_lines_in_the_exact_file_count(self):
        hit = self.commit("handle(1)")
        weak = self.commit("handle(1)\nqueue_handler()")
        end = self.commit("handle(2)", "other.py")
        self.assertEqual(rank(self.repo, self.base, end, BUG), [hit])
        self.assertEqual(rank(self.repo, hit, weak, BUG), [])
        for path in ("*.py", ":(glob)*.py", "../service.py", "/service.py", ".", None):
            with self.subTest(path=path):
                self.assertEqual(rank(self.repo, self.base, end, {"witness": {"file": path, "symbol": "handle"}}), [])

    def test_symbol_outranks_text_and_only_three_leads_survive(self):
        hits = [self.commit(f"handle({n})") for n in range(1, 5)]
        end = self.commit("handle(4)\nqueue = lease")
        self.assertEqual(rank(self.repo, self.base, end, BUG), list(reversed(hits[-3:])))
        file_only = {**BUG, "witness": {"file": "service.py"}}
        self.assertEqual(rank(self.repo, self.base, end, file_only), [end])
        self.assertEqual(rank(self.repo, self.base, end, {**BUG, "witness": {}}), [])

    def test_sha256_rejects_a_40_digit_prefix(self):
        self.repo = self.repo / "sha256"
        self.repo.mkdir()
        self.init("sha256")
        end = self.commit("handle(1)")
        self.assertEqual(len(end), 64)
        self.assertEqual(rank(self.repo, self.base, end, BUG), [end])
        self.assertEqual(rank(self.repo, self.base, end[:40], BUG), [])
        self.assertEqual(rank(self.repo, self.base[:40], end, BUG), [])

    def test_merge_is_compared_to_its_first_parent_and_side_branch_is_excluded(self):
        self.git("checkout", "-qb", "side")
        side = self.commit("handle(1)")
        self.git("checkout", "-q", "main")
        main = self.commit("nothing", "other.py")
        self.git("merge", "-qm", "merge side", "side")
        merge = self.git("rev-parse", "HEAD")
        self.assertEqual(rank(self.repo, self.base, merge, BUG), [merge])
        self.assertEqual(rank(self.repo, side, merge, BUG), [])
        self.assertEqual(rank(self.repo, main, side, BUG), [])

    def test_only_full_commit_ids_in_an_available_history(self):
        end = self.commit("handle(1)")
        self.git("tag", "-am", "tag", "release")
        tag = self.git("rev-parse", "release")
        blob = self.git("rev-parse", "HEAD:service.py")
        for rev in ("HEAD", "--all", end[:12], end + "^{}", "0" * 40, tag, blob, None):
            with self.subTest(rev=rev):
                self.assertEqual(rank(self.repo, self.base, rev, BUG), [])
                self.assertEqual(rank(self.repo, rev, end, BUG), [])
        self.assertEqual(rank(self.repo / "missing", self.base, end, BUG), [])
        self.assertEqual(rank(self.repo, end, self.base, BUG), [])

    def test_reject_incomplete_window_instead_of_ranking_a_suffix(self):
        for _ in range(49):
            self.git("commit", "--allow-empty", "-qm", "empty")
        fiftieth = self.commit("handle(50)")
        self.assertEqual(rank(self.repo, self.base, fiftieth, BUG), [fiftieth])
        self.assertEqual(rank(self.repo, self.base, self.commit("handle(51)"), BUG), [])

    def test_missing_blob_does_not_fetch_even_from_a_working_local_remote(self):
        end = self.commit("handle(1)")
        self.git("clone", "-q", "--bare", "--no-hardlinks", ".", "upstream")
        self.git("remote", "add", "origin", (self.repo / "upstream").as_uri())
        self.git("config", "remote.origin.promisor", "true")
        self.git("config", "core.repositoryformatversion", "1")
        self.git("config", "extensions.partialclone", "origin")
        blob = self.git("rev-parse", "HEAD:service.py")
        loose = self.repo / ".git" / "objects" / blob[:2] / blob[2:]
        loose.rename(self.repo / "missing")
        self.assertEqual(rank(self.repo, self.base, end, BUG), [])
        self.assertFalse(loose.exists())

    def test_unsupported_reports_abstain(self):
        end = self.commit("handle(1)")
        for witness in (None, [], {}, {"file": "service.py"}, {"file": "service.py", "symbol": []}):
            with self.subTest(witness=witness):
                self.assertEqual(rank(self.repo, self.base, end, {"witness": witness}), [])

    def test_never_invoke_configured_diff_helpers(self):
        (self.repo / ".gitattributes").write_text("service.py diff=custom\n")
        self.git("config", "diff.custom.textconv", "touch ran-helper")
        self.git("config", "diff.custom.command", "touch ran-helper")
        end = self.commit("handle(1)")
        self.assertEqual(rank(self.repo, self.base, end, BUG), [end])
        self.assertFalse((self.repo / "ran-helper").exists())

    def test_oversized_diff_abstains_instead_of_returning_partial_results(self):
        self.commit("handle(1)\n" + "x" * 2_000_000)
        end = self.commit("handle(2)")
        self.assertEqual(rank(self.repo, self.base, end, BUG), [])

    def test_read_timeout_is_not_fatal(self):
        end = self.commit("handle(1)")
        with patch("attribution_git.select.select", return_value=([], [], [])):
            self.assertEqual(rank(self.repo, self.base, end, BUG), [])

    def test_do_not_start_git_after_deadline(self):
        end = self.commit("handle(1)")
        with patch("attribution_git.subprocess.Popen", side_effect=AssertionError("started Git")):
            self.assertEqual(rank(self.repo, self.base, end, BUG, deadline=0), [])

    def test_only_use_bounded_report_text(self):
        end = self.commit("queue = lease", "other.py")
        bug = {"witness": {"file": "other.py"}, "detail": "x " * 4096 + "queue lease"}
        self.assertEqual(rank(self.repo, self.base, end, bug), [])
