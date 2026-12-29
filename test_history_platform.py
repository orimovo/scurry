"""Portable timing caches must not change archives, tools or the default cache."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import scurry


class HistoryPlatform(unittest.TestCase):
    def test_config_and_input_are_validated_before_use(self):
        suite = {"history-key": "mac", "history": "seed.json", "history-platform": "macOS-ARM64"}
        self.assertEqual(scurry.config(json.dumps(suite), ""), suite)
        self.assertEqual(scurry.config(json.dumps(suite), "", "", "Linux-X64")["history-platform"],
                         "Linux-X64")
        with self.assertRaisesRegex(ValueError, "history-key"):
            scurry.config("{}", "", "", "macOS-ARM64")
        for bad in ("macos-ARM64", "Windows-X64", "Linux", "../../cache", "Linux-X64:other",
                    "Linux-X64\nkey=bad", "${{ env.TOKEN }}", 1, None):
            with self.subTest(value=bad):
                with self.assertRaisesRegex(ValueError, "history-platform"):
                    scurry.config(json.dumps(suite), "", "", bad)
                with self.assertRaisesRegex(ValueError, "history-platform"):
                    scurry.config(json.dumps({**suite, "history-platform": bad}), "", "", "Linux-X64")

    def test_portable_path_and_key_match_across_runners_and_refuse_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            self.addCleanup(os.chdir, os.getcwd())
            os.chdir(workspace)
            config = json.dumps({"build": "true", "history-key": "mac"})
            def setup(role, platform, name):
                temp = workspace / name
                temp.mkdir()
                output = temp / "out"
                with patch.dict(os.environ, RUNNER_TEMP=str(temp), GITHUB_OUTPUT=str(output),
                                INLINE=config, FILE="", GROUP="tests", GITHUB_RUN_ATTEMPT="1",
                                ROLE=role, TIMEOUT="30", INTERVAL="5", INDEX="0", WORKERS="",
                                RUNNER_OS="macOS" if role == "producer" else "Linux",
                                HISTORY_PLATFORM=platform), patch("sys.argv", ["scurry.py", "setup"]):
                    scurry.main()
                return dict(line.split("=", 1) for line in output.read_text().splitlines())

            for role in ("producer", "verify"):
                outputs = setup(role, "macOS-ARM64", role)
                self.assertEqual(outputs["history-platform"], "macOS-ARM64")
                self.assertEqual(outputs["history-file"], ".scurry-history.json")
            plain = setup("producer", "", "plain")
            self.assertFalse(plain.get("history-file"))
            self.assertFalse(plain.get("history-platform"))
            path = workspace / ".scurry-history.json"
            path.write_text("user file")
            with self.assertRaisesRegex(ValueError, "reserved"):
                setup("producer", "macOS-ARM64", "collision")
            self.assertEqual(path.read_text(), "user file")
            path.unlink()
            path.symlink_to("missing")
            with self.assertRaisesRegex(ValueError, "reserved"):
                setup("verify", "macOS-ARM64", "link")
            self.assertTrue(path.is_symlink())

    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("action.yml")
        script = 'require "yaml"; require "json"; puts JSON.generate(YAML.safe_load(STDIN.read))'
        action = json.loads(subprocess.check_output(["ruby", "-e", script], input=source.read_bytes()))
        cls.steps = action["runs"]["steps"]

    def test_only_timing_steps_use_the_portable_path_and_namespace(self):
        caches = [s for s in self.steps if s.get("uses", "").startswith("actions/cache/")]
        restore, save = [s for s in caches if "history-platform" in s["with"]["key"]]
        self.assertIn("actions/cache/restore@", restore["uses"])
        self.assertIn("actions/cache/save@", save["uses"])
        self.assertEqual(restore["with"]["key"], save["with"]["key"])
        self.assertEqual(restore["with"]["path"], save["with"]["path"])
        self.assertIn("history-file", restore["with"]["path"])
        self.assertIn("runner.temp", restore["with"]["path"])
        self.assertIn("history-platform", restore["with"]["restore-keys"])
        self.assertIn("github.event_name != 'pull_request'", save["if"])
        self.assertIn("github.event_name != 'pull_request_target'", save["if"])

    def test_transfer_moves_only_the_timing_file_and_fails_on_collisions(self):
        stage = next(s for s in self.steps if s.get("id") == "stage-history")
        cleanup = next(s for s in self.steps if "steps.stage-history.outcome" in s.get("if", ""))
        consume = next(s for s in self.steps if "mv .scurry-history.json" in s.get("run", ""))
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            path = workspace / ".scurry-history.json"
            snapshot = workspace / "scurry/history.json"
            snapshot.parent.mkdir()
            snapshot.write_text('{"example":[4]}')

            def invoke(step):
                return subprocess.run(["bash", "-euo", "pipefail", "-c", step["run"]],
                                      cwd=workspace, env=dict(os.environ, RUNNER_TEMP=folder),
                                      capture_output=True).returncode

            self.assertEqual(invoke(stage), 0)
            self.assertEqual(path.read_bytes(), snapshot.read_bytes())
            self.assertNotEqual(invoke(stage), 0)
            self.assertEqual(invoke(cleanup), 0)
            self.assertFalse(path.exists())
            self.assertEqual(invoke(consume), 0)
            path.symlink_to(snapshot)
            self.assertNotEqual(invoke(consume), 0)
            self.assertNotEqual(invoke(stage), 0)
            path.unlink()
            path.write_text('{"example":[4,2]}')
            self.assertEqual(invoke(consume), 0)
            self.assertFalse(path.exists())
            self.assertEqual(json.loads(snapshot.read_text()), {"example": [4, 2]})
