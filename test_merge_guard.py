"""Direct merge readiness and writes, using offline GitHub responses."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, call

from merge_guard import check

BASE, HEAD, MERGE = "a" * 40, "b" * 40, "c" * 40
REPO = "owner/repo"


class Guard(unittest.TestCase):
    def setUp(self):
        repo = dict(id=7, full_name=REPO, default_branch="main")
        self.pr = dict(number=4, state="open", base=dict(ref="main", repo=repo, sha=BASE),
                       head=dict(ref="topic", repo=repo, sha=HEAD))
        self.compare = dict(base_commit=dict(sha=BASE), merge_base_commit=dict(sha=BASE))
        self.run = dict(status="completed", conclusion="success", head_branch="topic",
                        path=".github/workflows/prebuild.yml", event="pull_request",
                        repository=repo, head_repository=repo, head_sha=HEAD,
                        pull_requests=[dict(number=4)], display_title="Scurry PR 4 at " + MERGE)
        self.merge = dict(sha=MERGE, parents=[dict(sha=BASE), dict(sha=HEAD)], tree=dict(sha="same"))
        self.source = dict(sha=HEAD, tree=dict(sha="same"))

    def status(self, update=False, after=None):
        read = Mock(side_effect=[self.pr, self.compare, dict(workflow_runs=[self.run]),
                                 self.merge, self.source, after or self.pr])
        result = check(REPO, 4, update, read)[0]
        self.assertTrue(all(len(c.args) == 1 for c in read.call_args_list))
        return result

    def test_ready_reads_only_and_rechecks_main_and_head(self):
        self.assertEqual(self.status(True), 0)
        for side in ("head", "base"):
            changed = deepcopy(self.pr)
            changed[side]["sha"] = "d" * 40
            self.assertEqual(self.status(True, changed), 3)

    def test_only_opted_in_stale_branch_gets_a_compare_and_swap(self):
        self.compare["merge_base_commit"]["sha"] = "old"
        self.assertEqual(self.status(), 3)
        requester = Mock(side_effect=[self.pr, self.compare, self.pr, {}])
        self.assertEqual(check(REPO, 4, True, requester)[0], 6)
        self.assertEqual(requester.call_args_list[-1], call("repos/owner/repo/pulls/4/update-branch",
                         "--method", "PUT", "-f", "expected_head_sha=" + HEAD))
        changed = deepcopy(self.pr)
        changed["head"]["sha"] = "d" * 40
        requester = Mock(side_effect=[self.pr, self.compare, changed])
        self.assertEqual(check(REPO, 4, True, requester)[0], 3)
        self.assertEqual(requester.call_count, 3)

    def test_rejects_fork_closed_pr_and_wrong_base_before_writing(self):
        for change in (dict(head=dict(ref="fork", repo=dict(id=8))),
                       dict(state="closed"), dict(base=dict(ref="release", repo=self.pr["base"]["repo"]))):
            requester = Mock(return_value=dict(self.pr, **change))
            with self.assertRaises(ValueError):
                check(REPO, 4, True, requester)
            requester.assert_called_once_with("repos/owner/repo/pulls/4")

    def test_only_exact_success_is_ready(self):
        for key, value in (("display_title", "Scurry PR 5 at " + MERGE),
                           ("head_sha", BASE), ("head_repository", dict(id=8)),
                           ("pull_requests", []), ("event", "push")):
            with self.subTest(key=key), unittest.mock.patch.dict(self.run, {key: value}):
                with self.assertRaises(ValueError):
                    self.status(True)
        for key, value, status in (("status", "queued", 4), ("path", "other", 4),
                                   ("conclusion", "failure", 5)):
            with unittest.mock.patch.dict(self.run, {key: value}):
                self.assertEqual(self.status(True), status)
        self.merge["parents"].reverse()
        self.assertEqual(self.status(True), 3)
        self.merge["parents"].reverse()
        self.source["tree"]["sha"] = "changed"
        self.assertEqual(self.status(True), 3)
