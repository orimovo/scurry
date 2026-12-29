"""Check the actual composite steps, including the Bash receipt on a retry."""
import json
from pathlib import Path
import subprocess
import unittest


class Uploads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("action.yml")
        script = 'require "yaml"; require "json"; puts JSON.generate(YAML.safe_load(STDIN.read))'
        action = json.loads(subprocess.check_output(["ruby", "-e", script], input=source.read_bytes()))
        cls.steps = action["runs"]["steps"]
        cls.by_id = {step["id"]: step for step in cls.steps if "id" in step}

    def test_handoffs_retry_failure_once_with_identical_immutable_inputs(self):
        for name in ("upload-required", "upload-preflight", "publish", "upload-result"):
            with self.subTest(name=name):
                first = self.by_id[name]
                retry = self.steps[self.steps.index(first) + 1]
                self.assertTrue(first["continue-on-error"])
                self.assertEqual(retry["id"], "retry-" + name)
                self.assertEqual(retry["if"], f"steps.{name}.outcome == 'failure'")
                self.assertNotIn("continue-on-error", retry)
                self.assertEqual(retry["uses"], first["uses"])
                self.assertEqual(retry["with"], first["with"])
                self.assertEqual(retry["with"]["if-no-files-found"], "error")
                self.assertNotIn("overwrite", retry["with"])

    def test_successful_retry_does_not_publish_a_failure_marker(self):
        condition = self.by_id["notify"]["if"]
        for name in ("publish", "retry-publish"):
            self.assertIn(f"steps.{name}.outcome != 'success'", condition)

    def test_early_receipt_is_from_the_successful_attempt_only(self):
        receipt = next(s for s in self.steps if "Scurry uploaded artifact" in s.get("run", ""))
        self.assertIn("inputs.preflight-early == 'true'", receipt["if"])
        for name in ("upload-preflight", "retry-upload-preflight"):
            self.assertIn(f"steps.{name}.outcome == 'success'", receipt["if"])
        self.assertEqual(receipt["env"]["RECEIPT"],
                         "${{ steps.upload-preflight.outcome == 'success' && "
                         "steps.upload-preflight.outputs.artifact-id || "
                         "steps.retry-upload-preflight.outputs.artifact-id }}")
        for value in ("", "0", "abc", "33\n44", "42"):
            result = subprocess.run(["bash", "-e", "-c", receipt["run"]],
                                    env={"RECEIPT": value}, capture_output=True, text=True)
            if value == "42":
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "Scurry uploaded artifact 42\n")
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
