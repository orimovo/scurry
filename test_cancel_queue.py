"""A queue draft closure can retire only its own active CI push."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


SCRIPT = Path(__file__).parent / "cancel-queue/cancel.py"
spec = importlib.util.spec_from_file_location("cancel_queue", SCRIPT)
cancel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cancel)

REPO = dict(id=27, full_name="example/project")
BOT = dict(login="mergify[bot]", type="Bot")
BRANCH = "mergify/merge-queue/dewy-laurier-b792ec-775abffcd5"
SHA = "a" * 40
ENV = dict(GITHUB_EVENT_NAME="pull_request", GITHUB_REPOSITORY=REPO["full_name"],
           GITHUB_REPOSITORY_ID="27", WORKFLOW="ci.yml", DRY_RUN="false")
PR = dict(number=649, head=dict(repo=REPO, sha=SHA, ref=BRANCH), base=dict(repo=REPO, ref="main"),
          user=BOT, state="closed", draft=True, merged=False, merged_at=None,
          closed_at="2026-12-29T13:46:55Z", title="Ready ⚠️")
EVENT = dict(number=649, action="closed", repository=REPO, pull_request=PR)
RUN = dict(id=56, repository=REPO, head_repository=REPO, actor=BOT, event="push",
           head_branch=BRANCH, head_sha=SHA, status="in_progress", conclusion=None,
           path=".github/workflows/ci.yml", run_attempt=1, created_at="2026-12-29T13:45:12Z")


class ClosedQueue(unittest.TestCase):
    def test_only_closed_unmerged_same_repository_queue_drafts(self):
        with patch.object(cancel, "api") as api:
            for overrides in (dict(state="open"), dict(merged=True), dict(merged=None), dict(draft=False),
                              dict(merged_at=PR["closed_at"]), dict(user=dict(login="someone")),
                              dict(closed_at=None), dict(base=dict(PR["base"], ref="other")),
                              dict(base=dict(PR["base"], repo=dict(REPO, id=55)))):
                cancel.execute(dict(EVENT, pull_request=dict(PR, **overrides)), ENV)
            for changes in (dict(repo=None), dict(repo=dict(REPO, id=55)), dict(ref="main"),
                            dict(ref="mergify/merge-queue-old/x"), dict(ref="mergify/merge-queue/"),
                            dict(ref=BRANCH + "\nother"), dict(sha="abc"), dict(sha="z" * 40)):
                cancel.execute(dict(EVENT, pull_request=dict(PR, head=dict(PR["head"], **changes))), ENV)
            cancel.execute(dict(EVENT, action="opened"), ENV)
            cancel.execute(dict(EVENT, number=1), ENV)
            cancel.execute(dict(EVENT, number="../1", pull_request=dict(PR, number="../1")), ENV)
            cancel.execute(EVENT, dict(ENV, GITHUB_EVENT_NAME="pull_request_target"))
            cancel.execute(EVENT, dict(ENV, GITHUB_REPOSITORY_ID="28"))
            cancel.execute(EVENT, dict(ENV, GITHUB_REPOSITORY="owner/other"))
            api.assert_not_called()

    def test_recheck_identity_and_liveness_on_both_reads(self):
        for change in (dict(event="pull_request"), dict(head_repository=None), dict(actor=None),
                       dict(repository=dict(REPO, id=80)), dict(head_repository=dict(REPO, id=80)),
                       dict(head_sha="b" * 40), dict(head_branch=BRANCH + "2"),
                       dict(path=".github/workflows/other.yml"), dict(status="completed"),
                       dict(status="unknown"), dict(conclusion="cancelled"), dict(run_attempt=2), dict(run_attempt=True),
                       dict(created_at="2026-12-29T13:46:56Z"), dict(created_at="bad"), dict(id="../54")):
            changed = dict(RUN, **change)
            for listing, current in ((changed, RUN), (RUN, changed)):
                with self.subTest(change=change, listing=listing), patch.object(cancel, "api",
                        side_effect=[dict(total_count=1, workflow_runs=[listing]), current]) as api:
                    cancel.execute(EVENT, ENV)
                    self.assertEqual(api.call_count, 1 if listing is changed else 2)
        with patch.object(cancel, "api", side_effect=[dict(total_count=1, workflow_runs=[RUN]), dict(RUN, id=1)]):
            cancel.execute(EVENT, ENV)

    def test_partial_metadata_cannot_authorize_a_cancellation(self):
        for key in PR:
            if key == "title":
                continue
            pr = dict(PR)
            del pr[key]
            with self.subTest(key=key), patch.object(cancel, "api") as api:
                cancel.execute(dict(EVENT, pull_request=pr), ENV)
                api.assert_not_called()
        for key in RUN:
            run = dict(RUN)
            del run[key]
            with self.subTest(key=key), patch.object(cancel, "api",
                    side_effect=[dict(total_count=1, workflow_runs=[run])]):
                cancel.execute(EVENT, ENV)

    def test_reopened_reclosed_or_changed_draft_cannot_cancel(self):
        for change in (dict(number=650), dict(draft=False), dict(user=None), dict(merged=True),
                       dict(state="open"), dict(closed_at=None), dict(closed_at="2026-12-29T13:48:55Z"),
                       dict(base=dict(PR["base"], ref="feature")), dict(head=dict(PR["head"], repo=None)),
                       dict(head=dict(PR["head"], sha="b" * 40)), dict(head=dict(PR["head"], ref=BRANCH + "b"))):
            responses = [dict(total_count=1, workflow_runs=[RUN]), RUN, dict(PR, **change)]
            with self.subTest(change=change), patch.object(cancel, "api", side_effect=responses) as api:
                cancel.execute(EVENT, ENV)
                self.assertEqual(api.call_count, 3)

    def test_dry_run_by_default_and_exact_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "event.json")
            path.write_text(json.dumps(EVENT, ensure_ascii=False), encoding="utf-8")
            for name in ("ci.yml", "libraries.yml"):
                for value in (None, "", "False", "false"):
                    env = dict(ENV, WORKFLOW=name, GITHUB_EVENT_PATH=str(path), DRY_RUN=value)
                    if value is None:
                        del env["DRY_RUN"]
                    run = dict(RUN, status="queued", path=".github/workflows/" + name,
                               created_at=PR["closed_at"])
                    responses = [dict(total_count=1, workflow_runs=[run]), run, PR]
                    results = [subprocess.CompletedProcess([], 0, json.dumps(r).encode()) for r in responses]
                    results.append(subprocess.CompletedProcess([], 0, b""))
                    with patch.object(subprocess, "run", side_effect=results) as cli:
                        cancel.main(env)
                    calls = [c.args[0] for c in cli.call_args_list]
                    self.assertTrue(all(0 < c.kwargs["timeout"] <= 10 for c in cli.call_args_list))
                    query = urlsplit(calls[0][-1])
                    self.assertEqual(query.path, f"repos/example/project/actions/workflows/{name}/runs")
                    for key, v in (("event", "push"), ("head_sha", SHA), ("branch", BRANCH)):
                        self.assertEqual(parse_qs(query.query)[key], [v])
                    self.assertEqual(calls[2][-1], "repos/example/project/pulls/649")
                    self.assertIn("GET", calls[2])
                    posts = [c[-1] for c in calls if "POST" in c]
                    self.assertEqual(posts, ["repos/example/project/actions/runs/56/cancel"] if value == "false" else [])

    def test_untrusted_workflow_and_incomplete_list_cannot_cancel(self):
        for name in ("", "wrong/ci.yml", "../ci.yml", "ci.yml?branch=main", "ci.yml\n"):
            with patch.object(cancel, "api") as api, self.assertRaises(ValueError):
                cancel.execute(EVENT, dict(ENV, WORKFLOW=name))
            api.assert_not_called()
        with patch.object(cancel, "api", side_effect=[dict(total_count=200, workflow_runs=[RUN])]):
            with self.assertRaises(ValueError):
                cancel.execute(EVENT, ENV)

    def test_already_finished_at_cancel_is_benign(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"HTTP 409")):
            self.assertFalse(cancel.api("foo", post=True))
        for error in (b"HTTP 403", b"HTTP 500"):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", error)):
                with self.assertRaises(RuntimeError):
                    cancel.api("foo", post=True)
