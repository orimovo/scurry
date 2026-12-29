"""Standalone transfer from a successful hosted producer, without a live token."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import reuse
from test_reuse import REPO, REV, SOURCE, WORKFLOW


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "host.tar"
        self.out = self.root / "result"
        env = patch.dict(os.environ, clear=True, RUNNER_TEMP=temp.name, GITHUB_WORKSPACE=temp.name,
                         MODE="save", FILE_PATH="host.tar", GITHUB_OUTPUT=str(self.out),
                         GITHUB_EVENT_NAME="schedule", DEFAULT_BRANCH="main", GITHUB_REF="refs/heads/main",
                         RUNNER_OS="Linux", RUNNER_ARCH="X64", SHARE_KEY="build-v1", GITHUB_SHA=REV,
                         GITHUB_RUN_ATTEMPT="2", GITHUB_REPOSITORY_OWNER="sample", GITHUB_REPOSITORY_OWNER_ID="4")
        env.start()
        self.addCleanup(env.stop)
        self.file.write_bytes(b"test bundle")
        reuse.exchange()
        name, folder = [line.split("=", 1)[1] for line in self.out.read_text().splitlines()]
        self.assertTrue(name.startswith("scurry-file-"))
        self.assertTrue(name.endswith("-2"))
        self.out.write_text("")
        self.file.unlink()
        archive = self.root / "archive.zip"
        with zipfile.ZipFile(archive, "w") as z:
            for path in Path(folder).iterdir():
                z.write(path, path.name)
        self.zip = archive.read_bytes()
        os.environ.update(MODE="restore", SOURCE_JOB="compiler", GH_TOKEN="fake-reader", REUSE_FROM=SOURCE)
        self.source = dict(id=1, visibility="public", full_name=REPO, owner=dict(id=4), default_branch="main")
        self.run = dict(id=7, head_sha=REV, run_attempt=2, event="schedule", path=WORKFLOW,
                        head_branch="main", status="completed", conclusion="success",
                        repository=dict(id=1), head_repository=dict(id=1))
        self.item = dict(id=8, name=name, expired=False, digest="sha256:" + reuse.digest(archive),
                         size_in_bytes=len(self.zip), workflow_run=dict(id=7, head_sha=REV, repository_id=1,
                                                                       head_repository_id=1))
        self.job = dict(id=12, name="compiler", run_id=7, run_attempt=2, head_sha=REV, runner_group_id=0,
                        runner_group_name="GitHub Actions", status="completed", conclusion="success")
        self.receipt = f"2026-01-01T00:00:00Z Scurry exchange {name} artifact 8\r\n".encode()

    def restore(self, hit=False):
        pages = [self.source, {"merge_base_commit": {"sha": REV}}, {"workflow_runs": [self.run]},
                 {"artifacts": [self.item]}, {"total_count": 1, "jobs": [self.job]}]
        self.out.write_text("")
        def fetch(cmd, **kw):
            kw["stdout"].write(self.zip)
        with patch("reuse.api", side_effect=pages) as api, \
                patch("reuse.subprocess.check_output", return_value=self.receipt) as logs, \
                patch("reuse.subprocess.run", side_effect=fetch), redirect_stdout(io.StringIO()) as output:
            reuse.exchange()
        self.assertNotIn("fake-reader", output.getvalue())
        self.assertEqual(self.out.read_text(), "hit=true\n" if hit else "", output.getvalue())
        if hit:
            self.assertTrue(api.call_args.args[0].endswith("runs/7/attempts/2/jobs?per_page=100"))
            self.assertTrue(logs.call_args.args[0][-1].endswith("/jobs/12/logs"))
            self.assertEqual(self.file.read_bytes(), b"test bundle")
            self.file.unlink()
        else:
            self.assertFalse(self.file.exists())

    def test_allowed_events_and_attempt(self):
        for event in ("push", "workflow_dispatch", "schedule"):
            with patch.dict(self.run, event=event):
                self.restore(hit=True)
        for event in ("pull_request", "pull_request_target", "workflow_run"):
            with patch.dict(self.run, event=event):
                self.restore()

    def test_job_and_unique_receipt(self):
        for field, value in (("run_attempt", 1), ("run_id", 5), ("head_sha", "b" * 40), ("name", "other"),
                             ("runner_group_id", 77), ("runner_group_name", "self-hosted"), ("conclusion", "failure")):
            with self.subTest(field=field), patch.dict(self.job, {field: value}):
                self.restore()
        for log in (b"", self.receipt * 2, self.receipt.replace(b"artifact 8", b"artifact 9")):
            with patch.object(self, "receipt", log):
                self.restore()

    def test_no_fallback_to_test_archive_or_another_target(self):
        for field in ("RUNNER_ARCH", "RUNNER_OS", "SHARE_KEY", "SOURCE_JOB"):
            with self.subTest(field=field), patch.dict(os.environ, {field: "other"}):
                self.restore()
        with patch.dict(self.item, name=self.item["name"].replace("scurry-file", "scurry-export")):
            self.restore()
        with patch.dict(self.item, digest="sha256:" + "0" * 64):
            self.restore()

    def test_workspace_paths_and_save_policy(self):
        for path in ("../other", "/tmp/file", "D:/other", "file:stream", "", "file\nother"):
            with self.assertRaises(ValueError):
                reuse.workspace_file(path)
        self.file.write_bytes(b"keep this")
        with patch.dict(os.environ, MODE="save", GITHUB_EVENT_NAME="pull_request"), self.assertRaises(ValueError):
            reuse.exchange()
        with patch.dict(os.environ, MODE="save", GITHUB_REF="refs/heads/dev"), self.assertRaises(ValueError):
            reuse.exchange()
        with patch("reuse.api") as api, redirect_stdout(io.StringIO()):
            reuse.exchange()
            api.assert_not_called()
        self.assertEqual(self.file.read_bytes(), b"keep this")
        if os.name != "nt":
            (self.root / "link").symlink_to(self.root)
            with self.assertRaises(ValueError):
                reuse.workspace_file("link/host.tar")
