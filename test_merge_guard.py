"""Direct merge readiness and writes, using offline GitHub responses."""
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

    def refs(self, head=HEAD, base=BASE):
        return [self.pr, dict(ref="refs/heads/topic", object=dict(type="commit", sha=head)),
                dict(ref="refs/heads/main", object=dict(type="commit", sha=base))]

    def status(self, update=False, after=None):
        read = Mock(side_effect=[*self.refs(), self.compare, dict(workflow_runs=[self.run]),
                                 self.merge, self.source, *(after or self.refs())])
        result = check(REPO, 4, update, read)[0]
        self.assertTrue(all(len(c.args) == 1 for c in read.call_args_list))
        return result

    def test_ready_reads_only_and_rechecks_main_and_head(self):
        self.assertEqual(self.status(True), 0)
        self.assertEqual(self.status(True, self.refs(head="d" * 40)), 3)
        self.assertEqual(self.status(True, self.refs(base="d" * 40)), 3)

    def test_cached_pr_base_cannot_mask_a_new_main_commit(self):
        def request(path):
            return {
                "repos/owner/repo/pulls/4": self.pr,
                "repos/owner/repo/git/ref/heads/topic": self.refs()[1],
                "repos/owner/repo/git/ref/heads/main": self.refs(base=MERGE)[2],
                f"repos/owner/repo/compare/{MERGE}...{HEAD}?per_page=1":
                    dict(base_commit=dict(sha=MERGE), merge_base_commit=dict(sha=BASE)),
                f"repos/owner/repo/compare/{BASE}...{HEAD}?per_page=1": self.compare,
                f"repos/owner/repo/actions/runs?event=pull_request&head_sha={HEAD}&per_page=50":
                    dict(workflow_runs=[self.run]),
                f"repos/owner/repo/git/commits/{MERGE}": self.merge,
                f"repos/owner/repo/git/commits/{HEAD}": self.source,
            }[path]
        self.assertEqual(check(REPO, 4, request=request)[0], 3)

    def test_superseded_head_does_not_update(self):
        read = Mock(side_effect=self.refs(head="d" * 40))
        self.assertEqual(check(REPO, 4, True, read)[0], 3)
        self.assertTrue(all(len(c.args) == 1 for c in read.call_args_list))

    def test_only_opted_in_stale_branch_gets_a_compare_and_swap(self):
        self.compare["merge_base_commit"]["sha"] = "old"
        self.assertEqual(self.status(), 3)
        requester = Mock(side_effect=[*self.refs(), self.compare, *self.refs(), {}])
        self.assertEqual(check(REPO, 4, True, requester)[0], 6)
        self.assertEqual(requester.call_args_list[-1], call("repos/owner/repo/pulls/4/update-branch",
                         "--method", "PUT", "-f", "expected_head_sha=" + HEAD))
        requester = Mock(side_effect=[*self.refs(), self.compare, *self.refs(head="d" * 40)])
        self.assertEqual(check(REPO, 4, True, requester)[0], 3)
        self.assertTrue(all(len(c.args) == 1 for c in requester.call_args_list))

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
