"""Exercise the command adapter configs using real test engines in scratch copies."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scurry import config
from schedule import plan, verify


class LanguageExamples(unittest.TestCase):
    def exercise(self, language, filename, before, after):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = Path("examples") / language
            example = shutil.copytree(Path(__file__).parent / path, root / path)
            cfg = config("", example / "scurry.yml")
            env = dict(os.environ, SCURRY_ARCHIVE=str(root / "payload"),
                       SCURRY_INVENTORY=str(root / "inventory.json"),
                       SCURRY_PLAN=str(root / "plan.json"))

            def run(op, check=True):
                return subprocess.run(["bash", "-euo", "pipefail", "-c", cfg[op]],
                                      cwd=root, env=env, check=check, capture_output=True)

            run("build")
            run("discover")
            inventory = json.loads(Path(env["SCURRY_INVENTORY"]).read_text())
            self.assertEqual(len(inventory), 2)
            options = root / "config.json"
            options.write_text("{}")
            shards = plan(options, inventory, cfg["workers"])
            Path(env["SCURRY_PLAN"]).write_text(json.dumps(shards))
            results = root / "results"
            results.mkdir()
            for index in range(cfg["workers"]):
                env.update(SCURRY_INDEX=str(index), SCURRY_RESULT=str(results / f"{index}.json"))
                run("execute")
            self.assertEqual(verify(inventory, shards, results).keys(), inventory.keys())

            # Break the second assignment only. A failed assertion must not produce timings.
            source = example / "tests" / filename
            self.assertIn(before, source.read_text())
            source.write_text(source.read_text().replace(before, after))
            report = root / "failed.json"
            env.update(SCURRY_RESULT=str(report))
            failure = run("execute", check=False)
            self.assertNotEqual(failure.returncode, 0)
            self.assertFalse(report.exists())

    def test_python_unittest_cases(self):
        self.exercise("python", "test_text.py", '["a", "b"]', '["incorrect"]')

    def test_node_test_files(self):
        self.exercise("node", "text.test.mjs", "['a', 'b']", "['incorrect']")


if __name__ == "__main__":
    unittest.main()
