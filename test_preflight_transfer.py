"""Exercise the real restore and fallback paths with a deterministic GitHub CLI."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import preflight


def archive(member="payload"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as package:
        package.writestr(member, b"verified")
    return stream.getvalue()


class Transfer(unittest.TestCase):
    def restore(self, attempts, *, data=None, size=None, digest=None, approved=True, hit=False):
        content = archive() if data is None else data
        item = dict(id=77, workflow_run={"id": 14},
                    size_in_bytes=len(content) if size is None else size,
                    digest=digest or "sha256:" + hashlib.sha256(content).hexdigest())
        calls = []
        now = 10

        def transport(cmd, *, stdout, stderr, timeout, check):
            nonlocal now
            self.assertEqual(stderr, subprocess.DEVNULL)
            self.assertTrue(check)
            self.assertEqual(cmd[-1], "repos/org/project/actions/artifacts/77/zip")
            self.assertEqual(stdout.tell(), 0)
            self.assertNotIn(stdout.name, [path for path, _ in calls])
            elapsed, failure = attempts[len(calls)]
            calls.append((stdout.name, timeout))
            now += elapsed
            if failure:
                stdout.write(b"partial")
                raise failure
            stdout.write(content)

        log = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, MODE="restore", RUNNER_TEMP=tmp,
                                           ROLE="producer", GITHUB_OUTPUT=tmp + "/result", GITHUB_SHA="merge",
                                           GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY="org/project",
                                           GITHUB_EVENT_NAME="push"))
            stack.enter_context(patch.object(preflight, "candidate", return_value="head"))
            stack.enter_context(patch.object(preflight, "git", return_value="merge"))
            stack.enter_context(patch.object(preflight, "fingerprint", return_value="inputs"))
            locate = stack.enter_context(patch.object(preflight, "locate", return_value=item))
            if not approved:
                locate.side_effect = ValueError("sensitive")
            stack.enter_context(patch("time.monotonic", side_effect=lambda: now))
            run = stack.enter_context(patch.object(subprocess, "run", side_effect=transport))
            stack.enter_context(redirect_stdout(log))
            stack.enter_context(redirect_stderr(log))
            path = Path(tmp, "scurry/bundle/tests.tar.zst")
            path.parent.mkdir(parents=True)
            path.write_bytes(b"previous")
            preflight.main()
            locate.assert_called_once_with("head", merged=True)
            self.assertEqual(run.call_count, len(attempts), log.getvalue())
            self.assertEqual(Path(tmp, "result").read_text(), "hit=true\n" if hit else "hit=false\n", log.getvalue())
            self.assertEqual(path.read_bytes(), b"verified" if hit else b"previous")
            self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertNotIn("sensitive", log.getvalue())
        return [timeout for _, timeout in calls], log.getvalue()

    def test_timeout_and_cli_error_retry_the_approved_file_once(self):
        for elapsed, error in [(15, subprocess.TimeoutExpired("sensitive", 15)),
                               (3, subprocess.CalledProcessError(1, "sensitive"))]:
            with self.subTest(elapsed=elapsed):
                limits, log = self.restore([(elapsed, error), (1, None)], hit=True)
                self.assertEqual(limits, [15, 45 - elapsed])
                self.assertIn("Preflight archive", log)

    def test_two_timeouts_and_exhausted_budget_fall_back(self):
        error = subprocess.TimeoutExpired("sensitive", 15)
        limits, log = self.restore([(15, error), (30, error)])
        self.assertEqual(limits, [15, 30])
        self.assertIn("archive timed out", log)
        self.assertEqual(self.restore([(45, error)])[0], [15])

    def test_large_transfer_keeps_its_full_timeout(self):
        limit = 32 * 1024 ** 2
        error = subprocess.TimeoutExpired("sensitive", 45)
        self.assertEqual(self.restore([(45, error)], size=limit + 1)[0], [45])
        self.assertEqual(self.restore([(15, error), (30, error)], size=limit)[0], [15, 30])

    def test_only_transfer_failures_retry(self):
        self.restore([], approved=False)
        self.restore([(1, None)], hit=True)
        self.restore([(1, None)], digest="incorrect")
        self.restore([(1, None)], size=100)
        self.restore([(1, None)], data=archive("unexpected"))
        self.restore([(1, None)], data=b"malformed")

    def test_receipt_timeout_is_identified_without_logging_the_request(self):
        log = io.StringIO()
        with patch.dict(os.environ, GITHUB_REPOSITORY="org/project"), patch.object(
                subprocess, "check_output", side_effect=subprocess.TimeoutExpired("sensitive", 10)) as read, \
                redirect_stderr(log), self.assertRaises(subprocess.TimeoutExpired):
            preflight.check_receipt({"id": 12}, {"id": 77})
        read.assert_called_once()
        self.assertIn("receipt timed out", log.getvalue())
        self.assertNotIn("sensitive", log.getvalue())
