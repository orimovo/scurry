import unittest
from unittest.mock import patch

from benchmarks.compare import fetch, measure


def job(name, start, end, conclusion="success"):
    return dict(name=name, conclusion=conclusion, started_at=f"2026-01-01T00:{start}:00Z",
                completed_at=f"2026-01-01T00:{end}:00Z")


class ComparisonTests(unittest.TestCase):
    def test_overlap_and_skips(self):
        jobs = [job("worker", "01", "04"), job("gate", "03", "05"), job("other", "00", "08", "skipped")]
        self.assertEqual(measure(jobs, "gate"), dict(elapsed_seconds=240, runner_minutes=5, passed=2, skipped=1))

    def test_missing_gate_and_incomplete_runs(self):
        for status in ("failure", None, "skipped", "cancelled"):
            with self.assertRaises(ValueError):
                measure([job("gate", "01", "02", status)], "gate")
        with self.assertRaises(ValueError):
            measure([job("worker", "01", "02")], "gate")

    def test_partial_rerun_and_incomplete_page(self):
        with patch("benchmarks.compare.subprocess.check_output", side_effect=[
                '[{"conclusion":"success","run_attempt":2}]',
                '[{"conclusion":"success","run_attempt":1}]',
                '[{"jobs":[],"total_count":1}]']):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    fetch("owner/project", 1, "gate")
