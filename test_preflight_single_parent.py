"""Exercise opt-in single-parent pushes with a local checkout and GitHub fixtures."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import preflight


class Inputs(unittest.TestCase):
    def test_action_and_reusable_workflow_require_explicit_opt_in(self):
        def read(file):
            source = Path(__file__).parent / file
            script = 'require "yaml"; require "json"; puts JSON.generate(YAML.safe_load(STDIN.read, aliases: true))'
            return json.loads(subprocess.check_output(["ruby", "-e", script], input=source.read_bytes()))

        action = read("action.yml")
        workflow = read(".github/workflows/run.yml")
        trigger = workflow.get("on") or workflow["true"]  # Ruby YAML 1.1 reads on as true.
        field = "preflight-single-parent"
        expression = "${{ inputs.preflight-single-parent }}"
        self.assertEqual(action["inputs"][field]["default"], "false")
        self.assertEqual(trigger["workflow_call"]["inputs"][field], dict(type="boolean", default=False))
        producer, = (s for s in workflow["jobs"]["producer"]["steps"] if s.get("with", {}).get("role") == "producer")
        self.assertEqual(producer["with"][field], expression)
        step, = (s for s in action["runs"]["steps"] if s.get("id") == "preflight")
        self.assertEqual(step["env"]["SINGLE_PARENT"], expression)
        self.assertIn("inputs.export-artifact != 'true' && inputs.reuse-from == ''", step["env"]["MERGED"])


class SingleParent(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        self.git("init", "-q")
        Path("source").write_text("base")
        self.git("add", "source")
        self.git("commit", "-qm", "base")
        base = preflight.git("rev-parse", "HEAD")
        Path("source").write_text("changed")
        self.git("commit", "-qam", "unrelated message without a PR number")
        sha = preflight.git("rev-parse", "HEAD")
        tree = preflight.git("rev-parse", "HEAD^{tree}")
        # Neither the PR head nor its ephemeral synthetic merge is in this checkout.
        head, synthetic = "a" * 40, "b" * 40
        self.enterContext(patch.dict(os.environ,
                                     GITHUB_SHA=sha, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main",
                                     GITHUB_REPOSITORY_ID="12", GITHUB_REPOSITORY="owner/project",
                                     GITHUB_EVENT_PATH="event.json", MERGED="true", EARLY="true",
                                     DEFAULT_BRANCH="main", SINGLE_PARENT="true", NONINPUTS="progress", EXCLUDE="site",
                                     RUNNER_OS="Linux", RUNNER_ARCH="X64", ImageVersion="1", BUILD_KEY="cli",
                                     MODE="restore", ROLE="preflight", FILE="cli", RUNNER_TEMP=temp.name,
                                     GITHUB_OUTPUT="output"))
        self.event = dict(repository=dict(id=12, default_branch="main"), ref="refs/heads/main",
                          before=base, after=sha, created=False, deleted=False, forced=False)
        self.pr = dict(number=42, state="closed", merged_at="2026-12-29T01:02:03Z",
                       closed_at="2026-12-29T01:02:03Z", merge_commit_sha=sha,
                       head=dict(sha=head, ref="topic", repo=dict(id=12)),
                       base=dict(sha=base, ref="main", repo=dict(id=12)))
        self.source = dict(sha=head, tree=dict(sha=tree))
        self.merge = dict(sha=synthetic, tree=dict(sha=tree), parents=[dict(sha=base), dict(sha=head)])
        self.run = dict(status="completed", conclusion="success", event="pull_request", head_sha=head,
                        head_branch="topic", repository=dict(id=12), head_repository=dict(id=12), id=2,
                        path=".github/workflows/prebuild.yml", pull_requests=[], run_attempt=1,
                        updated_at="2026-12-29T01:01:00Z", display_title="Scurry PR 42 at " + synthetic)
        self.job = dict(id=5, status="completed", conclusion="success", run_id=2, head_sha=head,
                        runner_name="runner", run_attempt=1, runner_group_id=0, runner_group_name="GitHub Actions")
        with zipfile.ZipFile("sample.zip", "w") as z:
            z.writestr("payload", b"verified")
        blob = Path("sample.zip").read_bytes()
        self.artifact = dict(id=77, name=preflight.runner_key(preflight.name(1), "runner"),
                             expired=False, size_in_bytes=len(blob), digest="sha256:" + hashlib.sha256(blob).hexdigest(),
                             workflow_run=dict(id=2, head_sha=head, repository_id=12, head_repository_id=12))
        self.path = f"commits/{sha}/pulls"
        self.metadata = {
            self.path: [self.pr],
            f"git/commits/{head}": self.source,
            f"git/commits/{synthetic}": self.merge,
            f"actions/runs?event=pull_request&head_sha={head}&per_page=50": dict(workflow_runs=[self.run]),
            "actions/runs/2/attempts/1/jobs?per_page=100": dict(total_count=1, jobs=[self.job]),
            "actions/runs/2/artifacts?per_page=100": dict(total_count=1, artifacts=[self.artifact]),
        }

        def download(folder, item):
            target = folder / "artifact.zip"
            target.write_bytes(blob)
            return target

        self.download = self.enterContext(patch.object(preflight, "download", side_effect=download))
        self.receipt = self.enterContext(patch.object(preflight, "check_receipt"))
        self.api = self.enterContext(patch.object(preflight, "api", side_effect=self.metadata.__getitem__))

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "-c", "commit.gpgsign=false", *args], check=True)

    def restore(self, success=False):
        Path("cli").unlink(missing_ok=True)
        Path("event.json").write_text(json.dumps(self.event))
        Path("output").write_text("")
        preflight.main()
        self.assertEqual(Path("output").read_text(), f"hit={str(success).lower()}\n")
        self.assertEqual(Path("cli").exists(), success)

    def test_exact_merge_with_deleted_branch_needs_no_fetch(self):
        self.restore(success=True)
        self.receipt.assert_called_once_with(self.job, self.artifact)
        self.assertEqual(Path("cli").read_bytes(), b"verified")

    def test_exact_merge_with_retained_branch(self):
        self.run["pull_requests"] = [self.pr]
        self.restore(success=True)
        self.receipt.assert_called_once_with(self.job, self.artifact)

    def test_retained_branch_requires_matching_head_and_base(self):
        for side in ("head", "base"):
            for field, value in (("sha", "c" * 40), ("ref", "other"), ("repo", dict(id=13))):
                with self.subTest(side=side, field=field):
                    ref = {**self.pr[side], field: value}
                    self.run["pull_requests"] = [{**self.pr, side: ref}]
                    self.restore()
        self.run["pull_requests"] = [dict(number=self.pr["number"])]
        self.restore()
        self.receipt.assert_not_called()
        self.download.assert_not_called()

    def test_optional_feature_and_push_evidence_are_required_before_lookup(self):
        for field, value in (("SINGLE_PARENT", None), ("SINGLE_PARENT", "false"),
                             ("MERGED", None), ("MERGED", "false"), ("EARLY", "false"),
                             ("DEFAULT_BRANCH", "other"), ("GITHUB_SHA", "0" * 40)):
            with self.subTest(field=field, value=value), patch.dict(os.environ):
                if value is None:
                    del os.environ[field]
                else:
                    os.environ[field] = value
                self.restore()
        for field, value in (("before", "1" * 40), ("after", "2" * 40), ("forced", True),
                             ("created", True), ("deleted", True),
                             ("repository", dict(id=17, default_branch="main")), ("ref", "refs/heads/other")):
            with self.subTest(field=field), patch.dict(self.event, {field: value}):
                self.restore()
        self.api.assert_not_called()
        self.download.assert_not_called()

    def test_inexact_or_ambiguous_sources_fall_back_before_download(self):
        for obj, change in [
            (self.metadata, {self.path: [self.pr, self.pr]}), (self.metadata, {self.path: []}),
            (self.pr, dict(merge_commit_sha="0" * 40)), (self.pr, dict(state="open")),
            (self.pr, dict(merged_at=None)), (self.pr, dict(closed_at=None)),
            (self.pr["base"], dict(sha="0" * 40)), (self.pr["base"], dict(ref="other")),
            (self.pr["head"], dict(sha="../invalid")), (self.pr["head"], dict(repo=dict(id=13))),
            (self.pr["head"], dict(sha=self.event["before"])), (self.pr["head"], dict(sha=self.event["after"])),
            (self.source, dict(sha="0" * 40)), (self.source, dict(tree=dict(sha="0" * 40))),
            (self.merge, dict(tree=dict(sha="0" * 40))), (self.merge["parents"][0], dict(sha="0" * 40)),
            (self.merge["parents"][1], dict(sha="0" * 40)), (self.run, dict(conclusion="failure")),
            (self.run, dict(updated_at="2026-12-29T01:02:04Z")), (self.run, dict(updated_at="")),
            (self.run, dict(pull_requests=[self.pr, self.pr])), (self.run, dict(pull_requests=[dict(number=13)])),
            (self.run, dict(status="in_progress", conclusion=None)), (self.run, dict(event="push")),
            (self.run, dict(display_title="wrong")), (self.run, dict(head_branch="stale")),
            (self.job, dict(runner_group_id=3)), (self.job, dict(run_attempt=2)), (self.artifact, dict(expired=True)),
        ]:
            with self.subTest(change=change), patch.dict(obj, change), \
                 patch.object(preflight, "workflow_matches", return_value=True) as filtered:
                self.restore()
                filtered.assert_not_called()
        self.receipt.side_effect = ValueError("missing producer receipt")
        self.restore()
        self.download.assert_not_called()
