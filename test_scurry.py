"""Configuration, artifact discovery and a local two-worker handoff."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import scurry


class Configuration(unittest.TestCase):
    def test_inline_and_file_match_for_yaml_and_json(self):
        expected = {"workers": 4, "build": "echo hello"}
        with tempfile.TemporaryDirectory() as directory:
            for text in ('workers: 4\nbuild: echo hello\n', json.dumps(expected)):
                path = Path(directory) / "config"
                path.write_text(text)
                self.assertEqual(scurry.config(text, ""), expected)
                self.assertEqual(scurry.config("", path), expected)

    def test_history_override_keeps_file_defaults_and_validates_both_keys(self):
        cfg = {"history-key": "base", "workers": 2}
        inline = json.dumps(cfg)
        self.assertEqual(scurry.config(inline, "", ""), cfg)
        self.assertEqual(scurry.config("{}", "", "suite-batch"), {"history-key": "suite-batch"})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config"
            path.write_text(inline)
            self.assertEqual(scurry.config("", path, "suite.v2_batch-1"),
                             {"history-key": "suite.v2_batch-1", "workers": 2})
        for invalid in ("other:key", "foo\nworkers=10", " ", "x" * 101, "test/a", 1):
            with self.subTest(key=invalid):
                with self.assertRaisesRegex(ValueError, "history-key"):
                    scurry.config(inline, "", invalid)
                with self.assertRaisesRegex(ValueError, "history-key"):
                    scurry.config(json.dumps({"history-key": invalid}), "", "override")

    def test_history_override_refuses_a_static_snapshot(self):
        cfg = {"history": "timings.json", "history-key": "existing"}
        self.assertEqual(scurry.config(json.dumps(cfg), ""), cfg)
        with self.assertRaisesRegex(ValueError, "history"):
            scurry.config(json.dumps(cfg), "", "other")

    def test_one_source_and_strict_options(self):
        for inline, file in [("", ""), ("{}", "cfg"), ('{"workers":1,"workers":2}', ""),
                             ('{"workers":false}', ""), ('{"workers":257}', ""),
                             ('{"adapter":"command"}', ""), ('{"typo":1}', ""),
                             ('{"strategy":"unknown"}', "")]:
            with self.subTest(inline=inline, file=file), self.assertRaises(ValueError):
                scurry.config(inline, file)


@patch.dict(os.environ, GITHUB_REPOSITORY="test/project", GITHUB_RUN_ID="42")
class Polling(unittest.TestCase):
    @patch("scurry.time.sleep")
    @patch("scurry.subprocess.run")
    def test_only_current_unexpired_artifact(self, run, sleep):
        def response(*artifacts):
            return subprocess.CompletedProcess([], 0, json.dumps({"artifacts": artifacts}))

        run.side_effect = [subprocess.CompletedProcess([], 1, "", "unavailable"),
                           response({"name": "bundle-2", "expired": True},
                                    {"name": "bundle-1", "expired": False}),
                           response({"name": "bundle-2", "expired": False})]
        scurry.wait("bundle-2", 60, 5)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("repos/test/project/actions/runs/42/artifacts?name=bundle-2",
                      run.call_args.args[0])

    @patch("scurry.time.sleep")
    @patch("scurry.subprocess.run")
    def test_repeated_api_errors_abort(self, run, sleep):
        run.return_value = subprocess.CompletedProcess([], 1, "", "forbidden")
        with self.assertRaisesRegex(RuntimeError, "forbidden"):
            scurry.wait("bundle", 60, 5)
        self.assertEqual(run.call_count, 3)

    @patch("scurry.time.sleep")
    @patch("scurry.subprocess.run")
    def test_api_timeout_retries_inside_deadline(self, run, sleep):
        run.side_effect = [subprocess.TimeoutExpired(["gh"], 4),
                           subprocess.CompletedProcess([], 0, '{"artifacts":[{"name":"ok","expired":false}]}')]
        scurry.wait("ok", 5, 2)
        self.assertLessEqual(run.call_args.kwargs["timeout"], 5)
        sleep.assert_called_once_with(2)

    @patch("scurry.time.monotonic", side_effect=[0, 1, 4, 5])
    @patch("scurry.time.sleep")
    @patch("scurry.subprocess.run")
    def test_deadline_caps_sleep(self, run, sleep, clock):
        run.return_value = subprocess.CompletedProcess([], 0, '{"artifacts":[]}')
        with self.assertRaises(TimeoutError):
            scurry.wait("bundle", 5, 10)
        sleep.assert_called_once_with(1)


class CommandAdapter(unittest.TestCase):
    def test_failed_producer_stops_worker_before_running_a_command(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "scurry" / "bundle"
            bundle.mkdir(parents=True)
            (bundle / "producer-failed.txt").touch()
            for op in ("run", "verify"):
                result = subprocess.run([sys.executable, "-B", scurry.__file__, op],
                                        env=dict(os.environ, RUNNER_TEMP=directory),
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Producer failed", result.stderr)

    def test_isolated_producer_workers_and_verifier(self):
        config = {
            "workers": 2,
            "adapter": "command",
            "prepare": 'touch "$RUNNER_TEMP/ready"',
            "build": 'echo payload > "$SCURRY_ARCHIVE"',
            "discover": """echo '{"alpha":{},"beta":{}}' > "$SCURRY_INVENTORY" """,
            "execute": """test "$(cat "$SCURRY_ARCHIVE")" = payload
python3 - <<'PYTHON'
import json, os
with open(os.environ["SCURRY_PLAN"]) as plan:
    shard = json.load(plan)[int(os.environ["SCURRY_INDEX"])]
with open(os.environ["SCURRY_RESULT"], "w") as output:
    json.dump({test: 0.5 for test in shard}, output)
PYTHON""",
        }
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)

            def step(role, op, index=0):
                folder = base / f"{role}-{index}"
                folder.mkdir(exist_ok=True)
                env = dict(os.environ, RUNNER_TEMP=str(folder), INLINE=json.dumps(config),
                           HISTORY_KEY="suite-batched" if role in ("producer", "verify") else "",
                           FILE="", GROUP="unit", GITHUB_RUN_ATTEMPT="2", ROLE=role,
                           WORKERS="", INDEX=str(index), TIMEOUT="30", INTERVAL="5",
                           GITHUB_OUTPUT=str(folder / "outputs"),
                           GITHUB_STEP_SUMMARY=str(folder / "summary"))
                subprocess.run([sys.executable, "-B", scurry.__file__, op],
                               env=env, cwd=folder, check=True)
                return folder / "scurry"

            matrix = step("matrix", "setup")
            self.assertFalse((matrix.parent / "ready").exists())
            self.assertIn("matrix=[0, 1]", (matrix.parent / "outputs").read_text())
            workers = [step("worker", "setup", i) for i in range(2)]
            producer = step("producer", "setup")
            step("producer", "build")
            step("producer", "plan")
            verifier = step("verify", "setup")
            self.assertFalse((verifier.parent / "ready").exists())
            for active in (producer, verifier):
                self.assertIn("history=suite-batched\n", (active.parent / "outputs").read_text())
            results = verifier / "results"
            results.mkdir()
            for destination in [*workers, verifier]:
                shutil.copytree(producer / "bundle", destination / "bundle", dirs_exist_ok=True)
            for i, worker in enumerate(workers):
                self.assertTrue((worker.parent / "ready").exists())
                self.assertIn("name=scurry-unit-2", (worker.parent / "outputs").read_text())
                step("worker", "run", i)
                shutil.copy(worker / f"{i}.json", results)
            step("verify", "verify")
            self.assertEqual(json.loads((verifier / "timings.json").read_text()),
                             {"alpha": 0.5, "beta": 0.5})
            self.assertEqual(json.loads((verifier / "history.json").read_text()),
                             {"alpha": [0.5], "beta": [0.5]})
            self.assertIn("Verified 2", (verifier.parent / "summary").read_text())


if __name__ == "__main__":
    unittest.main()
