"""The worker and standalone action use the same deadline and startup cadence."""
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import scurry
import wait_artifacts


class FastStart(unittest.TestCase):
    def schedule(self, standalone, *, fast="true", interval=30, timeout=66, errors=(), latency=0):
        env = dict(GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1",
                   NAMES="bundle", TIMEOUT=str(timeout), INTERVAL=str(interval), FAST_START=fast)
        now = 0
        polls = []

        def advance(delay):
            nonlocal now
            now += delay

        def missing(*args, **kwargs):
            polls.append(now)
            advance(latency)
            if len(polls) in errors:
                raise subprocess.TimeoutExpired("gh", 1)
            if standalone:
                return []
            return subprocess.CompletedProcess([], 0, '{"artifacts":[]}')

        with patch.dict(os.environ, env), patch("time.monotonic", side_effect=lambda: now), \
                patch("time.sleep", side_effect=advance), \
                patch("wait_artifacts.pages" if standalone else "scurry.subprocess.run", side_effect=missing), \
                self.assertRaises(TimeoutError):
            if standalone:
                wait_artifacts.wait(env)
            else:
                scurry.wait("bundle", timeout, interval)
        self.assertEqual(now, timeout)
        return polls

    def test_both_actions_opt_in_only_at_the_wait_step(self):
        for path in ("action.yml", "wait-artifacts/action.yml"):
            text = (Path(__file__).parent / path).read_text()
            self.assertRegex(text, r"(?m)^  fast-start:\n    description: .+\n    default: 'false'$")
            self.assertEqual(text.count("FAST_START: ${{ inputs.fast-start }}"), 1)

    def test_two_checks_then_same_backoff_as_before(self):
        for standalone in (True, False):
            base = self.schedule(standalone, fast="false", timeout=700)
            self.assertEqual(base[:3], [0, 30, 60])
            self.assertEqual(self.schedule(standalone, timeout=700), [0, 10, 20, *base[1:]])
            self.assertEqual(self.schedule(standalone, interval=45), [0, 10, 20, 45])
            self.assertEqual(self.schedule(standalone, interval=29), [0, 29, 58])

    def test_deadline_and_missed_ticks(self):
        for standalone in (True, False):
            self.assertEqual(self.schedule(standalone, timeout=20), [0, 10])
            self.assertEqual(self.schedule(standalone, timeout=43, latency=11), [0, 20, 31])
            self.assertEqual(self.schedule(standalone, timeout=38, latency=2), [0, 10, 20, 30])

    def test_errors_do_not_trigger_early_retries(self):
        for standalone in (True, False):
            self.assertEqual(self.schedule(standalone, errors=[1, 2]), [0, 30, 60])
            self.assertEqual(self.schedule(standalone, errors=[2]), [0, 10, 30, 60])
