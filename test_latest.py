"""Exercise the release workflow's actual selector against local release records."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("jq"), "jq runs on the Ubuntu release worker")
class Latest(unittest.TestCase):
    def select(self, releases):
        workflow = Path(__file__).with_name(".github").joinpath("workflows/latest.yml").read_text(encoding="utf-8")
        query = workflow.split("jq -er '", 1)[1].split("'", 1)[0]
        return subprocess.run(["jq", "-er", query], input=json.dumps(releases),
                              text=True, capture_output=True, check=True).stdout.strip()

    def test_publication_order_across_pages(self):
        def release(version, day, draft=False):
            return dict(tag_name=version, published_at=f"2026-12-{day:02}T12:00:00Z", id=day, draft=draft)
        pages = [[release("v2.0.0", 3, True), release("v3.0.0-rc.1", 4)],
                 [release("v1.1.0-beta.1", 2), release("v1.0.0", 1)]]
        self.assertEqual(self.select(pages), "v1.1.0-beta.1")
        pages[0].append(release("v1.1.0", 5))
        self.assertEqual(self.select(pages), "v1.1.0")
        with self.assertRaises(subprocess.CalledProcessError):
            self.select([[]])
