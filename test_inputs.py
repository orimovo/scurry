"""Exercise filtered merges with real Git objects and simulated GitHub metadata."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import preflight


class Inputs(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        self.enterContext(patch.dict(os.environ, NONINPUTS="progress tests", MERGED="true",
                                     EARLY="true", DEFAULT_BRANCH="main", EXCLUDE=""))
        self.git("init", "-q")
        for folder in ("src", ".github", "tests", "progress"):
            Path(folder).mkdir()
            (Path(folder) / "file").write_text("base")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("branch", "pr")
        Path("src/file").write_text("PR")
        self.git("commit", "-qam", "PR")
        self.head = preflight.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "pr")

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "-c", "commit.gpgsign=false", *args], check=True)

    def merge(self, path):
        Path(path).write_text("other merge")
        self.git("add", ".")
        self.git("commit", "-qm", "main")
        self.git("merge", "-q", "--no-edit", self.head)

    def test_only_binary_can_ignore_test_changes(self):
        self.merge("tests/file")
        self.assertEqual(preflight.candidate("push", "refs/heads/main"), self.head)
        self.assertEqual(preflight.fingerprint("HEAD"), preflight.fingerprint(self.head))
        with patch.dict(os.environ, NONINPUTS="progress"):
            with self.assertRaisesRegex(ValueError, "merged inputs changed"):
                preflight.candidate("push", "refs/heads/main")

    def test_workflow_change_cannot_be_ignored(self):
        self.merge(".github/file")
        with self.assertRaisesRegex(ValueError, "merged inputs changed"):
            preflight.candidate("push", "refs/heads/main")
        for path in (".github", ".", "tests/../src", "src/*", "/etc"):
            with patch.dict(os.environ, NONINPUTS=path), self.assertRaises(ValueError):
                preflight.fingerprint("HEAD")

    def test_workflow_root_requires_complete_matching_inputs(self):
        self.merge("progress/file")
        entries = [dict(path=k, mode=m, type=t, sha=s)
                   for k, (m, t, s) in preflight.build_tree(self.head).items()]
        page = dict(sha="other", truncated=False, tree=entries)
        with patch.object(preflight, "api", return_value=page):
            self.assertTrue(preflight.workflow_matches("other"))
            for change in (dict(truncated=True), dict(sha="stale"), dict(tree=entries[:-1]),
                           dict(tree=entries * 2), dict(tree=[dict(entries[0], mode="120000"), *entries[1:]])):
                with patch.dict(page, change):
                    self.assertFalse(preflight.workflow_matches("other"))

    def test_policy_is_part_of_the_key(self):
        name = preflight.fingerprint("HEAD")
        with patch.dict(os.environ, NONINPUTS="progress tests unused"):
            self.assertNotEqual(name, preflight.fingerprint("HEAD"))
        with patch.object(subprocess, "check_output", return_value=b"120000 blob x\tsrc/link\0"):
            with self.assertRaises(ValueError):
                preflight.fingerprint("HEAD")
