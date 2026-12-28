"""Test the cleanup allowlist and re-run races without making any delete calls."""
import unittest
from unittest.mock import patch

from cleanup import remove as cleanup

RULES = cleanup.rules("ci.yml: linux-host", "libraries.yml: host-linux-x64-{sha}\nbranch.yml: service-tests-{n}")
RUN = dict(id=8, path=".github/workflows/ci.yml", status="completed", conclusion="success",
           head_branch="topic", event="workflow_dispatch", run_attempt=1, head_sha="rev",
           repository={"id": 2}, head_repository={"id": 2})


def item(name, **changes):
    origin = dict(repository_id=2, head_repository_id=2, id=8, head_sha="rev")
    origin.update(changes)
    return dict(id=14, name=name, workflow_run=origin, expired=False, size_in_bytes=50)


class Cleanup(unittest.TestCase):
    def collect(self, run, *responses):
        with patch.object(cleanup, "pages", side_effect=responses):
            return list(cleanup.candidates(run, 2, "owner", RULES, "prebuild.yml", "cancel-closed.yml"))

    def test_only_completed_transfers_from_this_run(self):
        for workflow, name in (("ci.yml", "scurry-linux-host-1"), ("libraries.yml", "host-linux-x64-" + "a"*40),
                               ("branch.yml", "service-tests-2")):
            run = dict(RUN, path=".github/workflows/" + workflow)
            artifacts = [item(name), item(name, id=7), item(name, head_repository_id=9), item(name, head_sha="other"),
                         item("native-linux-x64"), item("release-catalog"), item("scurry-linux-host-1-timings"),
                         item("logs"), dict(item(name), expired=True)]
            snapshot = [dict(artifacts=artifacts)]
            self.assertEqual(self.collect(run, snapshot, [run]), [(14, 50)])
            for current in (dict(run, run_attempt=2), dict(run, status="queued")):
                self.assertEqual(self.collect(run, snapshot, [current]), [])

    def test_preserve_failed_jobs_and_release_runs(self):
        for change in (dict(head_repository={"id": 3}), dict(status="in_progress"), dict(conclusion="failure"),
                       dict(path=".github/workflows/release.yml")):
            self.assertEqual(self.collect(dict(RUN, **change)), [])

    def test_keep_live_head_until_superseded_or_closed(self):
        run = dict(RUN, path=".github/workflows/prebuild.yml", event="pull_request")
        history = [dict(workflow_runs=[run])]
        snapshot = [dict(artifacts=[item("scurry-preflight-" + "f"*64 + "-1"), item("release-catalog")])]
        self.assertEqual(self.collect(run, history, [[dict(head=dict(sha="rev"))]]), [])
        for live in ([], [dict(head=dict(sha="new"))]):
            self.assertEqual(self.collect(run, history, [live], snapshot, [run]), [(14, 50)])


    def test_keep_merged_preflight_until_exact_main_success(self):
        seed = dict(RUN, path=".github/workflows/prebuild.yml", event="pull_request")
        closed = dict(seed, path=".github/workflows/cancel-closed.yml")
        main = dict(RUN, head_branch="main", head_sha="merge", event="push")
        pr = dict(head=dict(sha="rev", ref="topic", repo=dict(id=2)), base=dict(ref="main"),
                  state="closed", merged_at="timestamp", merge_commit_sha="merge")
        history = [dict(workflow_runs=[seed, dict(seed, head_sha="different")])]
        snapshot = [dict(artifacts=[item("scurry-preflight-" + "f"*64 + "-1"), item("release-catalog")])]

        def collect(run, *responses):
            with patch.object(cleanup, "pages", side_effect=responses):
                return list(cleanup.candidates(run, 2, "owner", {}, "prebuild.yml", "cancel-closed.yml", "ci.yml"))

        for trigger in (seed, closed):
            self.assertEqual(collect(trigger, [dict(workflow_runs=[seed])], [[pr]]), [])
        self.assertEqual(collect(dict(main, conclusion="failure")), [])
        self.assertEqual(collect(main, [[dict(pr, merge_commit_sha="other")]]), [])
        self.assertEqual(collect(main, [[pr]], history, [[pr, dict(pr, state="open")]]), [])
        self.assertEqual(collect(main, [[pr]], history, [[pr]], snapshot, [seed]), [(14, 50)])

    def test_only_literal_groups_and_placeholders(self):
        for value in ("ci.yml: *", "ci.yml: test-{anything}", "missing", "../other.yml: hello"):
            with self.assertRaises(ValueError):
                cleanup.rules("", value)
        for value in ("ci.yml: *", "ci.yml: x|y"):
            with self.assertRaises(ValueError):
                cleanup.rules(value, "")
        snapshot = [dict(artifacts=[item("scurry-linux-host-1-result-0")]),
                    dict(artifacts=[item("scurry-linux-host-1-result-1"), item("scurry-linux-host-2-timings")])]
        self.assertEqual(self.collect(RUN, snapshot, [RUN]), [(14, 50), (14, 50)])

    def test_preview_and_explicit_delete(self):
        repo = dict(id=2, full_name="owner/project", default_branch="trunk", owner=dict(login="owner"))
        event = dict(action="completed", repository=repo, workflow_run=RUN)
        env = dict(GITHUB_EVENT_NAME="workflow_run", GITHUB_REF="refs/heads/trunk",
                   GITHUB_REPOSITORY="owner/project", GROUPS_CONFIG="ci.yml: linux-host",
                   ARTIFACTS_CONFIG="ci.yml: scurry-preflight-{sha}-1 scurry-linux-host-1-timings",
                   PREFLIGHT_FILE="", CLOSED_FILE="", DRY_RUN="true")
        snapshot = [dict(artifacts=[item("scurry-linux-host-1"), item("scurry-linux-host-1-timings"),
                                    item("scurry-preflight-" + "a"*40 + "-1")])]
        with patch.object(cleanup.subprocess, "run") as call:
            call.return_value.returncode = 0
            for mode in ("true", "", "false"):
                with patch.object(cleanup, "pages", side_effect=[snapshot, [RUN]]):
                    self.assertIn("1 artifacts", cleanup.execute(event, dict(env, DRY_RUN=mode)))
                if mode != "false":
                    call.assert_not_called()
            call.assert_called_once_with(["gh", "api", "--method", "DELETE",
                                          "repos/owner/project/actions/artifacts/14"], capture_output=True)
            for change in (dict(GITHUB_REF="refs/heads/topic"), dict(GITHUB_EVENT_NAME="push"),
                           dict(GITHUB_REPOSITORY="other/project"), dict(CLOSED_FILE="close.yml")):
                with self.assertRaises(ValueError):
                    cleanup.execute(event, dict(env, **change))


if __name__ == "__main__":
    unittest.main()
