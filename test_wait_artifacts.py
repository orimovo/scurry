import unittest
from unittest.mock import patch

import gh_read
import wait_artifacts as w


ENV = dict(GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="1",
           NAMES="cli\n  libs\n", TIMEOUT="90", INTERVAL="5")
CLI = dict(id=10, name="cli", expired=False, workflow_run={"id": 11})
LIB = dict(CLI, id=11, name="libs")
READY = [dict(artifacts=[CLI]), dict(artifacts=[LIB])]


class Worker(unittest.TestCase):
    def test_duplicate_live_artifacts_do_not_select_a_random_attempt(self):
        ambiguous = [dict(artifacts=[CLI, LIB, dict(LIB, id=22)])]
        with patch.object(w, "pages", return_value=ambiguous), self.assertRaises(ValueError):
            w.wait(ENV)

    def test_first_attempt_stops_after_failed_upload_even_with_pending_sibling(self):
        job = dict(name="companions / intel", run_id=11, status="completed", conclusion="failure")
        now = [0]

        def advance(seconds):
            now[0] += seconds

        def poll(url, deadline):
            if "/jobs?" in url:
                return [dict(jobs=[dict(job, run_id=22), job])]
            return [dict(artifacts=[CLI])]
        with patch.object(w.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(w.time, "sleep", side_effect=advance), \
                patch.object(w, "pages", side_effect=poll), self.assertRaisesRegex(RuntimeError, "intel"):
            w.wait(dict(ENV, PRODUCERS="arm\nintel"))
        self.assertLess(now[0], 90)

    def test_first_attempt_consumes_files_while_producer_still_tests(self):
        with patch.object(w, "pages", return_value=READY) as read:
            w.wait(dict(ENV, PRODUCERS="build"))
            self.assertEqual(read.call_count, 1)

    @patch.object(w.time, "sleep")
    def test_only_live_exact_names_in_run_across_pages(self, sleep):
        for wrong in [dict(LIB, expired=True), dict(LIB, name="libs-1"), dict(LIB, workflow_run={"id": 12})]:
            with patch.object(w, "pages", side_effect=[[dict(artifacts=[CLI, wrong])], READY]) as read:
                w.wait(dict(ENV, PRODUCERS="build"))
                self.assertEqual(read.call_count, 2)
                self.assertEqual(read.call_args.args[0], "repos/o/r/actions/runs/11/artifacts?per_page=100")

    @patch.object(w.time, "sleep")
    def test_retry_waits_for_latest_producer_before_transfer(self, sleep):
        job = dict(name="build / release", run_id=11, status="completed", conclusion="success")
        env = dict(ENV, GITHUB_RUN_ATTEMPT="2", PRODUCERS="release")
        with patch.object(w, "pages", side_effect=[[dict(jobs=[dict(job, status="queued")])],
                                                  [dict(jobs=[job])], READY]) as read:
            w.wait(env)
            self.assertIn("filter=latest", read.call_args_list[0].args[0])
            self.assertEqual(read.call_count, 3)
        for reason in ("failure", "cancelled", "skipped"):
            with self.assertRaises(RuntimeError):
                w.finished([dict(job, conclusion=reason)], {"release"})
        with self.assertRaises(ValueError):
            w.finished([job, job], {"release"})

    @patch.object(w.time, "sleep")
    def test_deadline_and_api_failures(self, sleep):
        error = gh_read.Transient("no complete reply within 25s")
        with patch.object(w, "pages", side_effect=[error, READY]):
            w.wait(ENV)
        with patch.object(w, "pages", side_effect=error) as read, \
                self.assertRaisesRegex(TimeoutError, "cli, libs.*within 25s"):
            w.wait(ENV)
        self.assertEqual(read.call_count, gh_read.ATTEMPTS)
        with patch.object(w.time, "monotonic", side_effect=[1, 92]), self.assertRaises(TimeoutError):
            w.wait(ENV)
        for bad in (dict(NAMES=" "), dict(NAMES="x\nx"), dict(TIMEOUT="0"), dict(INTERVAL="-1")):
            with self.assertRaises(ValueError):
                w.wait(dict(ENV, **bad))

    def test_responsive_then_backs_off_on_long_builds(self):
        now = [0]
        pauses = []

        def advance(delay):
            pauses.append(delay)
            now[0] += delay

        with patch.object(w.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(w.time, "sleep", side_effect=advance), \
                patch.object(w, "pages", side_effect=[[]] * 21 + [READY]):
            w.wait(dict(ENV, TIMEOUT="600"))
        self.assertEqual(pauses[:5], [5] * 5)
        self.assertEqual(pauses[5:18], [12] * 13)
        self.assertGreater(pauses[18], 12)
        self.assertLessEqual(max(pauses), 45)
