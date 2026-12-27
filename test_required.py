import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import required


class RequiredTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "output"
        self.output.mkdir()
        self.package = self.root / "package"

    def test_empty_unsafe_and_symlink_rejected(self):
        for names in ("abc", [".."], ["a", "a"], ["a/b"], [False]):
            with self.assertRaises(ValueError):
                required.validate_names(names)
        for key in ("../bad", "/root", "foo//bar", "a/./b", "C:\\test", "x\n"):
            with self.assertRaises(ValueError):
                required.safe_path(key)
        with self.assertRaisesRegex(ValueError, "empty"):
            required.publish(self.root, "tools")
        shutil.rmtree(self.package)
        (self.output / "link").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "symbolic"):
            required.publish(self.root, "tools")

    def test_files_survive_upload_without_execute_bits_or_hidden_names(self):
        (self.output / "bin").mkdir()
        binary = self.output / "bin" / "program"
        binary.write_bytes(b"same")
        binary.chmod(0o755)
        (self.output / ".data").write_bytes(b"same")
        required.publish(self.root, "tools")
        self.assertEqual(len(list((self.package / "payload").iterdir())), 1)
        destination = self.root / "restored"
        required.unpack(self.package, "tools", destination)
        self.assertTrue(os.access(destination / "bin/program", os.X_OK))
        self.assertFalse(os.access(destination / ".data", os.X_OK))
        self.assertEqual((destination / ".data").read_bytes(), b"same")

    def test_wrong_producer_tampering_and_failure_marker(self):
        (self.output / "test").write_bytes(b"ok")
        required.publish(self.root, "tools")
        with self.assertRaisesRegex(ValueError, "manifest"):
            required.unpack(self.package, "wrong", self.root / "unpack")
        next((self.package / "payload").iterdir()).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "digest"):
            required.unpack(self.package, "tools", self.root / "unpack")
        (self.package / "producer-failed.txt").touch()
        with self.assertRaisesRegex(RuntimeError, "failed"):
            required.unpack(self.package, "tools", self.root / "unpack")

    def test_expiry_and_empty_dependencies(self):
        with self.assertRaises(TimeoutError):
            required.wait("org/repo", "123", {"one"}, 0, 2)
        (self.root / "config.json").write_text("{}")
        required.fetch(self.root)
        self.assertFalse((self.root / "inputs").exists())

    @patch.dict(os.environ, GITHUB_RUN_ID="456", GITHUB_REPOSITORY="org/repo",
                INTERVAL="2", TIMEOUT="60")
    @patch("required.time.sleep")
    @patch("required.subprocess.check_output")
    @patch("required.subprocess.run")
    def test_uses_current_run_and_stages_both_packages(self, run, lookup, sleep):
        names = ["tool", "fixture"]
        (self.root / "config.json").write_text(json.dumps({"requires": names}))
        (self.root / "name").write_text("scurry-linux-3")
        artifacts = {}
        for name in names:
            (self.output / "value").write_text(name)
            required.publish(self.root, name)
            artifacts[f"scurry-linux-3-required-{name}"] = self.package.rename(self.root / name)

        def response(expired):
            return json.dumps([{"artifacts": [{"name": k, "expired": expired} for k in artifacts]}])
        lookup.side_effect = [response(True), response(False)]
        def download(args, **kwargs):
            self.assertEqual(args[:6], ["gh", "run", "download", "456", "--repo", "org/repo"])
            shutil.copytree(artifacts[args[7]], args[-1], dirs_exist_ok=True)
        run.side_effect = download
        required.fetch(self.root)
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(2)
        for name in names:
            self.assertEqual((self.root / "inputs" / name / "value").read_text(), name)


if __name__ == "__main__":
    unittest.main()
