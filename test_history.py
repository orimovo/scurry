import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import history
import schedule


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "bundle").mkdir()

    def test_successful_runs_roll_forward_and_prune(self):
        cfg = {"window": 3}
        for t in [5, 1, 2, 30]:
            history.predict(self.root, cfg)
            history.learn(self.root, cfg, {"a": t, "removed": 1})
        self.assertEqual(schedule.read(history.predict(self.root, cfg))["a"], 2)
        self.assertEqual(schedule.read(history.predict(self.root, dict(cfg, statistic="mean")))["a"], 11)
        history.learn(self.root, cfg, {"a": 4, "new": 0})
        self.assertEqual(history.samples(self.root / "history.json"), {"a": [2, 30, 4], "new": [0]})

    def test_broken_history_is_cold_and_snapshot_only_fills_gaps(self):
        seed = self.root / "seed.json"
        seed.write_text('{"a": 2, "b": 6}')
        cfg = {"history": str(seed)}
        path = self.root / "history.json"
        for invalid in ["null", '{"a":[true]}', '{"a":[-1]}', '{"a":[NaN]}']:
            path.write_text(invalid)
            self.assertEqual(schedule.read(history.predict(self.root, cfg)), {"a": 2, "b": 6})
        path.write_text(json.dumps({"a": [9, 10]}))
        self.assertEqual(schedule.read(history.predict(self.root, cfg)), {"a": 9.5, "b": 6})
