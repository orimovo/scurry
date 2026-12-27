"""Exercise cross-repository provenance and atomic handoff without network access."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import reuse


REV = "a" * 40
REPO = "sample/tools"
WORKFLOW = ".github/workflows/build.yml"
SOURCE = f"{REPO}/{WORKFLOW}@{REV}"


class ReuseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "scurry-import"
        self.archive = self.root / "bundle/tests.tar.zst"
        self.archive.parent.mkdir(parents=True)
        self.output = self.base / "outputs"
        self.output.touch()
        env = patch.dict(os.environ, clear=True, SHARE_KEY="toolchain-v1", RUNNER_OS="Linux",
                         RUNNER_ARCH="X64", GITHUB_SHA=REV, GITHUB_RUN_ATTEMPT="3",
                         GITHUB_REPOSITORY_OWNER="sample", GITHUB_REPOSITORY_OWNER_ID="42",
                         GITHUB_OUTPUT=str(self.output), RUNNER_TEMP=str(self.base),
                         REUSE_FROM=SOURCE, GH_TOKEN="mock-only")
        env.start()
        self.addCleanup(env.stop)

        producer = self.base / "producer"
        (producer / "bundle").mkdir(parents=True)
        self.payload = b"binary content"
        (producer / "bundle/tests.tar.zst").write_bytes(self.payload)
        name = reuse.publish(producer)
        self.manifest = json.loads((producer / "export/manifest.json").read_text())
        self.metadata = dict(id=1, visibility="public", full_name=REPO, owner={"id": 42}, default_branch="main")
        self.run = dict(id=2, event="push", status="completed", conclusion="success",
                        path=WORKFLOW, head_sha=REV, head_branch="main", repository={"id": 1},
                        head_repository={"id": 1}, run_attempt=3)
        self.item = dict(id=7, name=name, expired=False, workflow_run=dict(
            id=2, head_sha=REV, repository_id=1, head_repository_id=1))
        self.artifacts = [self.item]
        self.pack((producer / "export/payload").read_bytes())

    def pack(self, data, member="payload"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("manifest.json", json.dumps(self.manifest))
            z.writestr(member, data)
        self.zip = buf.getvalue()
        self.item.update(size_in_bytes=len(self.zip),
                         digest="sha256:" + hashlib.sha256(self.zip).hexdigest())

    def restore(self, *, hit=False, download=False, lookup=True):
        def responses(cmd, **kwargs):
            self.assertEqual(cmd[:4], ["gh", "api", "--hostname", "github.com"])
            return json.dumps(next(records)).encode()

        def fetch(cmd, **kwargs):
            self.assertEqual(cmd, ["gh", "api", "--allow-escape-sequences", "--hostname", "github.com",
                                   f"repos/{REPO}/actions/artifacts/7/zip"])
            kwargs["stdout"].write(self.zip)

        records = iter([self.metadata, {"merge_base_commit":{"sha":REV}}, {"workflow_runs": [self.run]}, {"artifacts": self.artifacts}])
        log = io.StringIO()
        before = self.archive.read_bytes() if self.archive.exists() else None
        with patch.object(sys, "argv", ["reuse.py", "restore"]), redirect_stdout(log), \
                patch("reuse.subprocess.check_output", side_effect=responses) as api, \
                patch("reuse.subprocess.run", side_effect=fetch) as get:
            reuse.main()
        self.assertEqual(api.called, lookup)
        self.assertEqual(get.called, download)
        self.assertNotIn("mock-only", log.getvalue())
        self.assertEqual(self.output.read_text(), "hit=true\n" if hit else "", log.getvalue())
        if self.root.exists():
            self.assertEqual(list(self.root.iterdir()), [self.archive.parent])
        if hit or before is not None:
            self.assertEqual(self.archive.read_bytes(), self.payload if hit else before)
        else:
            self.assertFalse(self.archive.exists())

    def test_verified_round_trip(self):
        self.restore(hit=True, download=True)

    def test_missing_credentials_and_cross_org_do_not_call_github(self):
        with patch.dict(os.environ, GH_TOKEN=""):
            self.restore(lookup=False)
        with patch.dict(os.environ, REUSE_FROM=SOURCE.replace("sample/", "other/")):
            self.restore(lookup=False)

    def test_private_source(self):
        self.metadata["visibility"] = "private"
        self.restore()

    def test_wrong_owner_id(self):
        self.metadata["owner"]["id"] = 99
        self.restore()

    def test_untrusted_workflow(self):
        for field, value in (("event", "pull_request"), ("head_branch", "topic"),
                             ("head_sha", "b" * 40), ("head_repository", {"id": 3}),
                             ("path", ".github/workflows/other.yml"), ("conclusion", "failure")):
            with self.subTest(field=field), patch.dict(self.run, {field: value}):
                self.restore()

    def test_stale_or_ambiguous_artifact(self):
        with patch.dict(self.item, expired=True):
            self.restore()
        with patch.dict(self.item, name=self.item["name"][:-1] + "2"):
            self.restore()
        with patch.dict(self.item["workflow_run"], head_sha="b" * 40):
            self.restore()
        self.artifacts.append(dict(self.item, id=8))
        self.restore()

    def test_invalid_digests_cannot_replace_existing_payload(self):
        self.archive.write_bytes(b"untouched")
        with patch.dict(self.item, digest="sha256:" + "0" * 64):
            self.restore(download=True)
        self.pack(b"modified")
        self.restore(download=True)

    def test_manifest_revision_and_key(self):
        for field in ("revision", "key"):
            with self.subTest(field=field), patch.dict(self.manifest, {field: "wrong"}):
                self.pack(self.payload)
                self.restore(download=True)

    def test_unsafe_zip_members(self):
        self.pack(self.payload, "../escape")
        self.restore(download=True)
        link = zipfile.ZipInfo("payload")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.pack(self.payload, link)
        self.restore(download=True)


if __name__ == "__main__":
    unittest.main()
