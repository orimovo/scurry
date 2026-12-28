"""Verify exact PR identity, queue ancestry and host integrity without GitHub credentials."""
import hashlib
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
import zipfile

import preflight


class Hosts(unittest.TestCase):
    def test_only_queue_parent_or_branch_dispatch(self):
        with patch.object(preflight, "git", return_value="base latest"):
            self.assertEqual(preflight.candidate("push", "refs/heads/mergify/merge-queue/item"), "latest")
        for event, ref in [("push", "refs/heads/main"), ("workflow_dispatch", "refs/heads/main"),
                           ("push", "refs/heads/topic"), ("pull_request", "refs/pull/1/merge")]:
            with self.assertRaises(ValueError):
                preflight.candidate(event, ref)

    def test_main_requires_opt_in_and_unfiltered_identical_tree(self):
        def candidate(*values, **changes):
            settings = dict(MERGED="true", EARLY="true", EXCLUDE="translations", DEFAULT_BRANCH="main")
            with patch.dict(os.environ, {**settings, **changes}), patch.object(
                    preflight, "git", side_effect=values):
                return preflight.candidate("push", "refs/heads/main")
        self.assertEqual(candidate("base head", "same", "same"), "head")
        for changes in (dict(MERGED="false"), dict(EARLY="false"), dict(DEFAULT_BRANCH="trunk")):
            with self.assertRaises(ValueError):
                candidate(**changes)
        for parents in ("base", "base head", "base head extra"):
            with self.assertRaises(ValueError):
                candidate(parents, "tree", "different")

    def test_merged_pr_can_have_deleted_branch_but_needs_full_provenance(self):
        synthetic = "a" * 40
        pr = dict(number=7, state="closed", merged_at="2026-12-28T01:02:03Z", merge_commit_sha="merge",
                  head=dict(sha="head", ref="topic", repo=dict(id=1)), base=dict(ref="main", repo=dict(id=1)))
        run = dict(status="completed", conclusion="success", event="pull_request", head_sha="head",
                   head_branch="topic", repository=dict(id=1), head_repository=dict(id=1), id=2,
                   path=".github/workflows/prebuild.yml", pull_requests=[], run_attempt=1,
                   updated_at="2026-12-28T01:01:00Z", display_title="Scurry PR 7 at " + synthetic)
        merge = dict(sha=synthetic, tree=dict(sha="approved"), parents=[dict(sha="base"), dict(sha="head")])
        job = dict(id=5, status="completed", conclusion="success", run_id=2, head_sha="head",
                   runner_name="runner", run_attempt=1, runner_group_id=0, runner_group_name="GitHub Actions")
        artifact = dict(id=77, name=preflight.runner_key("key-1", "runner"), expired=False, size_in_bytes=32,
                        workflow_run=dict(id=2, head_sha="head", repository_id=1, head_repository_id=1))
        metadata = {
            "actions/runs?event=pull_request&head_sha=head&per_page=50": dict(workflow_runs=[run]),
            "commits/merge/pulls": [pr],
            "git/commits/" + synthetic: merge,
            "actions/runs/2/attempts/1/jobs?per_page=100": dict(total_count=1, jobs=[job]),
            "actions/runs/2/artifacts?per_page=100": dict(total_count=1, artifacts=[artifact]),
        }
        joined = Barrier(2)

        def lookup(path):
            if path.startswith(("actions/runs?", "commits/")):
                joined.wait(timeout=3)
            return metadata[path]

        with patch.dict(os.environ, GITHUB_REPOSITORY_ID="1", GITHUB_SHA="merge", EARLY="true"), \
                patch.object(preflight, "api", side_effect=lookup), \
                patch.object(preflight, "git", return_value="approved"), \
                patch.object(preflight, "name", return_value="key-1"), \
                patch.object(preflight, "check_receipt") as receipt:
            self.assertEqual(preflight.locate("head", merged=True), artifact)
            receipt.assert_called_once_with(job, artifact)
            for obj, changes in [
                (pr, dict(merged_at=None)), (pr, dict(merge_commit_sha="stale")),
                (pr["head"], dict(repo=dict(id=9))), (pr["base"], dict(ref="other")),
                (run, dict(pull_requests=[dict(number=9)])), (pr, dict(number=8)),
                (run, dict(updated_at="2026-12-28T01:03:00Z")), (run, dict(conclusion="failure")),
                (run, dict(status="in_progress", conclusion=None)), (run, dict(display_title="bad")),
                (merge, dict(tree=dict(sha="changed"))), (merge["parents"][1], dict(sha="other")),
                (job, dict(runner_group_id=4)), (job, dict(run_attempt=2)),
                (artifact, dict(name="another-key")), (metadata, {"commits/merge/pulls": [pr, pr]}),
            ]:
                with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(ValueError):
                    preflight.locate("head", merged=True)
            receipt.side_effect = ValueError("missing receipt")
            with self.assertRaisesRegex(ValueError, "missing receipt"):
                preflight.locate("head", merged=True)

    def test_changed_tree_never_downloads(self):
        with patch.object(preflight, "candidate", return_value="head"), patch.object(
                preflight, "git", side_effect=["sha", "a", "b"]), patch.object(preflight, "locate") as lookup, patch.dict(
                    os.environ, GITHUB_SHA="sha", GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/mergify/merge-queue/q"):
            with self.assertRaises(ValueError):
                preflight.restore(Path("unused"))
            lookup.assert_not_called()

    def test_only_completed_matching_same_repo_latest_run(self):
        pr = dict(head=dict(sha="head", ref="branch", repo=dict(id=1)), base=dict(ref="main", repo=dict(id=1)))
        run = dict(status="completed", conclusion="success", event="pull_request", head_sha="head",
                   head_branch="branch", repository=dict(id=1), head_repository=dict(id=1), id=2,
                   path=".github/workflows/prebuild.yml", pull_requests=[pr], run_attempt=1)
        artifact = dict(name="key", expired=False, size_in_bytes=32,
                        workflow_run=dict(id=2, head_sha="head", repository_id=1, head_repository_id=1))
        branch = dict(sha="head")
        def locate():
            responses = [dict(workflow_runs=[run]), dict(object=branch), dict(artifacts=[artifact])]
            with patch.dict(os.environ, GITHUB_REPOSITORY_ID="1"), patch.object(
                    preflight, "api", side_effect=responses), patch.object(preflight, "name", return_value="key"):
                return preflight.locate("head")
        self.assertEqual(locate(), artifact)
        for item, key, value in [(run, "conclusion", "failure"), (run, "event", "push"),
                                 (run, "head_repository", {"id": 9}), (branch, "sha", "newer"),
                                 (artifact, "expired", True), (artifact, "name", "other"),
                                 (artifact["workflow_run"], "id", 8)]:
            with patch.dict(item, {key: value}), self.assertRaises(ValueError):
                locate()

    def test_running_run_requires_exact_successful_upload(self):
        pr = dict(head=dict(sha="head", ref="branch", repo=dict(id=1)), base=dict(ref="main", repo=dict(id=1)))
        run = dict(status="in_progress", conclusion=None, event="pull_request", head_sha="head",
                   head_branch="branch", repository=dict(id=1), head_repository=dict(id=1), id=2,
                   path=".github/workflows/prebuild.yml", pull_requests=[pr], run_attempt=1)
        job = dict(id=5, status="completed", conclusion="success", run_id=2, head_sha="head",
                   runner_name="runner", run_attempt=1)
        artifact = dict(id=77, name=preflight.runner_key("key-1", "runner"), expired=False, size_in_bytes=32,
                        workflow_run=dict(id=2, head_sha="head", repository_id=1, head_repository_id=1))

        def locate(receipt=b"77", early="true"):
            def responses(path):
                if path.startswith("actions/runs?"):
                    return dict(workflow_runs=[run])
                if path.startswith("git/ref/"):
                    return dict(object=dict(sha="head"))
                if path == "actions/runs/2/attempts/1/jobs?per_page=100":
                    return dict(total_count=1, jobs=[job])
                self.assertEqual(path, "actions/runs/2/artifacts?per_page=100")
                return dict(total_count=1, artifacts=[artifact])
            with patch.dict(os.environ, GITHUB_REPOSITORY_ID="1", GITHUB_REPOSITORY="org/project", EARLY=early), \
                    patch.object(preflight, "api", side_effect=responses), \
                    patch.object(preflight, "name", return_value="key-1"), \
                    patch.object(preflight.subprocess, "check_output",
                                 return_value=b"2026-12-27T19:56:17.6195233Z Scurry uploaded artifact " + receipt + b"\r\n"):
                return preflight.locate("head")

        self.assertEqual(locate(), artifact)
        with self.assertRaises(ValueError):
            locate(b"777")
        with self.assertRaises(ValueError):
            locate(early="false")
        for item, key, value in [(job, "conclusion", "failure"), (job, "status", "in_progress"),
                                 (job, "run_attempt", 2), (job, "runner_name", "other"),
                                 (job, "head_sha", "old"), (job, "run_id", 9), (artifact, "expired", True),
                                 (run, "status", "completed"), (run, "conclusion", "cancelled")]:
            with patch.dict(item, {key: value}), self.assertRaises(ValueError):
                locate()
        with patch.dict(run, status="completed", conclusion="success"):
            self.assertEqual(locate(), artifact)

    def test_integrity_and_member_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "artifact.zip"
            for member in ("../payload", "payload"):
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr(member, b"fixture")
                item = dict(size_in_bytes=path.stat().st_size, digest="invalid")
                dest = root / "file"
                with self.assertRaises(ValueError):
                    preflight.unpack(path, item, dest)
                item["digest"] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                if member == "payload":
                    preflight.unpack(path, item, dest)
                    self.assertEqual(dest.read_bytes(), b"fixture")
                else:
                    with self.assertRaises(ValueError):
                        preflight.unpack(path, item, dest)
                    self.assertFalse(dest.exists())

    def test_literal_path_and_platform_binding(self):
        with patch.dict(os.environ, EXCLUDE="site/locales", ImageVersion="1", RUNNER_OS="Linux",
                        RUNNER_ARCH="X64", BUILD_KEY="rust"), patch.object(
                            preflight.subprocess, "check_output") as listing:
            listing.return_value = b"a\tsite/locales/a\x00b\tsite/locales2/a\x00"
            original = preflight.name(1)
            listing.return_value = b"c\tsite/locales/a\x00b\tsite/locales2/a\x00"
            self.assertEqual(preflight.name(1), original)
            for key in ("ImageVersion", "RUNNER_ARCH", "RUNNER_OS", "BUILD_KEY"):
                with patch.dict(os.environ, {key: "changed"}):
                    self.assertNotEqual(preflight.name(1), original)
            listing.return_value = b"c\tsite/locales/a\x00d\tsite/locales2/a\x00"
            self.assertNotEqual(preflight.name(1), original)

    def test_retry_only_transient_metadata_timeout_once(self):
        timeout = preflight.subprocess.TimeoutExpired("gh", 8)
        with patch.dict(os.environ, GITHUB_REPOSITORY="org/project"), patch.object(
                preflight.subprocess, "check_output", side_effect=[timeout, b'{"id":1}']) as read:
            self.assertEqual(preflight.api("actions/runs/1"), {"id": 1})
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args_list[0].args, read.call_args_list[1].args)
        for error, count in [(timeout, 2), (preflight.subprocess.CalledProcessError(1, "gh"), 1)]:
            with patch.dict(os.environ, GITHUB_REPOSITORY="org/project"), patch.object(
                    preflight.subprocess, "check_output", side_effect=error) as read:
                with self.assertRaises(type(error)):
                    preflight.api("actions/runs/1")
                self.assertEqual(read.call_count, count)

    def test_failed_lookup_requests_local_build(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, MODE="restore",
                ROLE="producer", RUNNER_TEMP=temp, GITHUB_OUTPUT=temp + "/result"), patch.object(
                    preflight, "restore", side_effect=TimeoutError):
            preflight.main()
            self.assertEqual(Path(temp, "result").read_text(), "hit=false\n")

    def test_save_reads_utf8_event_on_windows(self):
        # U+FE0F includes a byte undefined in the Windows-1252 code page.
        read = Path.read_text

        def windows_text(path, encoding=None):
            return read(path, encoding=encoding or "cp1252")

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request",
                GITHUB_EVENT_PATH=temp + "/event", GITHUB_REPOSITORY_ID="1", RUNNER_TEMP=temp,
                GITHUB_RUN_ATTEMPT="1", EARLY="false"), patch.object(preflight, "git", return_value="head"), patch.object(
                    preflight, "name", return_value="key"), patch.object(Path, "read_text", windows_text):
            pr = dict(body="Warning \u26a0\ufe0f", base=dict(ref="main", repo=dict(id=1)),
                      head=dict(sha="head", repo=dict(id=1)))
            Path(temp, "event").write_text(preflight.json.dumps(dict(pull_request=pr), ensure_ascii=False),
                                           encoding="utf-8")
            source = Path(temp, "input")
            source.write_bytes(b"data")
            self.assertEqual(preflight.save(source), "name=key")

    def test_save_requires_same_repo_head(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request",
                GITHUB_EVENT_PATH=temp + "/event", GITHUB_REPOSITORY_ID="1", RUNNER_TEMP=temp,
                GITHUB_RUN_ATTEMPT="1"), patch.object(preflight, "git", return_value="head"), patch.object(
                    preflight, "name", return_value="key"):
            source = Path(temp, "input")
            source.write_bytes(b"data")
            for repo, sha in [(2, "head"), (1, "other"), (1, "head")]:
                pr = dict(base=dict(ref="main", repo=dict(id=1)), head=dict(sha=sha, repo=dict(id=repo)))
                Path(temp, "event").write_text(preflight.json.dumps(dict(pull_request=pr)))
                if repo == 1 and sha == "head":
                    self.assertEqual(preflight.save(source), "name=key")
                    self.assertEqual(Path(temp, "key/payload").read_bytes(), b"data")
                else:
                    with self.assertRaises(ValueError):
                        preflight.save(source)
