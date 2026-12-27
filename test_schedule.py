import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import schedule


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.results = self.root / "results"
        self.results.mkdir()
        self.inventory = dict.fromkeys(["a", "b", "c", "d"])
        self.config = self.root / "config.json"
        self.config.write_text('{"history":"times.json","strategy":"duration"}')
        (self.root / "times.json").write_text('{"a":1,"b":4,"c":2,"d":1}')

    def test_round_trip(self):
        (self.root / "inventory.json").write_text(json.dumps(self.inventory))
        script = Path(schedule.__file__).resolve()
        subprocess.run([sys.executable, script, "plan", "config.json", "inventory.json",
                        "2", "plan.json"], cwd=self.root, check=True)
        self.assertEqual(schedule.read(self.root / "plan.json"), [["b"], ["c", "a", "d"]])
        (self.results / "0.json").write_text('{"b":4.2}')
        (self.results / "1.json").write_text('{"c":0,"a":1,"d":2}')
        subprocess.run([sys.executable, script, "verify", "inventory.json", "plan.json",
                        "results", "out.json"], cwd=self.root, check=True)
        self.assertEqual(schedule.read(self.root / "out.json"), {"a": 1, "b": 4.2, "c": 0, "d": 2})

    def test_stable_balancing(self):
        for config in ['{"strategy":"count"}', '{}', '{"history":"zero.json"}']:
            self.config.write_text(config)
            (self.root / "zero.json").write_text('{"a":0,"b":0,"c":0,"d":0}')
            self.assertEqual(schedule.plan(self.config, dict.fromkeys("dcba"), 2),
                             [["a", "c"], ["b", "d"]])

    def test_partial_history(self):
        (self.root / "times.json").write_text('{"a":1,"b":4,"c":2,"old":999}')
        self.assertEqual(schedule.plan(self.config, self.inventory, 2), [["b", "a"], ["c", "d"]])

    def test_exclusive_costs_all_worker_slots(self):
        config = {"history": "times.json", "exclusive": ["c"]}
        for slots, expected in [(1, [["b"], ["c", "a", "d"]]),
                                (4, [["c"], ["b", "a", "d"]])]:
            self.config.write_text(json.dumps(dict(config, slots=slots)))
            self.assertEqual(schedule.plan(self.config, self.inventory, 2), expected)

    def test_invalid_slot_and_exclusive_settings(self):
        for field, values in [
            ("slots", [0, -1, 1.5, True, "4"]),
            ("exclusive", ["a", [42], ["unlisted"], ["a", "a"], None]),
        ]:
            for value in values:
                self.config.write_text(json.dumps({field: value}))
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    schedule.plan(self.config, self.inventory, 2)

    def test_bad_config(self):
        for count in [0, -1, 5]:
            with self.assertRaises(ValueError):
                schedule.plan(self.config, self.inventory, count)
        self.config.write_text('{"strategy":"random"}')
        with self.assertRaises(ValueError):
            schedule.plan(self.config, self.inventory, 2)

    def test_bad_timing(self):
        path = self.results / "0.json"
        for value in ["true", "-1", "null", "NaN", "Infinity", '"0"', "1e999", "[]"]:
            path.write_text('{"a":' + value + '}')
            with self.assertRaises(ValueError):
                schedule.read_times(path)
        path.write_text('{"a":1,"a":2}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            schedule.read_times(path)

    def test_invalid_coverage(self):
        for plan in [[], [["a", "a"]], [["x"]], [["a"]], [[], list("abcd")]]:
            with self.assertRaises(ValueError):
                schedule.verify(self.inventory, plan, self.results)
        plan = [["a", "b"], ["c", "d"]]
        (self.results / "0.json").write_text('{"a":1,"b":1}')
        with self.assertRaisesRegex(ValueError, "files"):
            schedule.verify(self.inventory, plan, self.results)
        (self.results / "1.json").write_text('{"c":1,"d":1}')
        with self.assertRaisesRegex(ValueError, "shard"):
            schedule.verify(self.inventory, list(reversed(plan)), self.results)
        (self.results / "2.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "files"):
            schedule.verify(self.inventory, plan, self.results)


if __name__ == "__main__":
    unittest.main()
