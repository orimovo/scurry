"""Slow, late and refusing GitHub replies, served by a stand-in gh command."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import gh_read
import required
import scurry
import wait_artifacts

# Plays the replies of a script in order for each endpoint, repeating the last.
GH = """#!{python}
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FAKE_GH"])
endpoint = sys.argv[-2] if sys.argv[-1] == "--allow-escape-sequences" else sys.argv[-1]
with (root / "calls").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
script = json.loads((root / "script.json").read_text())
key = next(k for k in script if k in endpoint)
count = root / ("count" + str(list(script).index(key)))
used = int(count.read_text()) if count.exists() else 0
count.write_text(str(used + 1))
reply = script[key][min(used, len(script[key]) - 1)]
time.sleep(reply.get("sleep", 0))
status = reply.get("status", 200)
if reply.get("endless"):
    sys.stdout.buffer.write(b"HTTP/2.0 200 X\\r\\nServer: stand-in\\r\\n\\r\\n")
    while True:
        sys.stdout.buffer.write(bytes(65536))
if status:
    headers = dict(reply.get("headers", {{}}), Server="stand-in")
    head = "".join(f"{{k}}: {{v}}\\r\\n" for k, v in headers.items())
    sys.stdout.buffer.write(f"HTTP/2.0 {{status}} X\\n{{head}}\\r\\n".encode())
    body = (root / reply["file"]).read_bytes() if "file" in reply else json.dumps(reply.get("body", {{}})).encode()
    sys.stdout.buffer.write(body)
if status != 200:
    print("gh:", reply.get("said", f"HTTP {{status}}"), file=sys.stderr)
    sys.exit(1)
"""


def zipped(members):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return stream.getvalue()


def artifact(name, ident=7, data=b""):
    return dict(id=ident, name=name, expired=False, workflow_run={"id": 11},
                size_in_bytes=len(data), digest="sha256:" + hashlib.sha256(data).hexdigest())


def listed(*items):
    return {"body": {"total_count": len(items), "artifacts": items}}


def jobs(status, conclusion=None):
    job = dict(name="build / release", run_id=11, status=status, conclusion=conclusion)
    return {"body": {"total_count": 1, "jobs": [job]}}


@unittest.skipIf(os.name == "nt", "the stand-in is a POSIX script")
class Reads(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "gh").write_text(GH.format(python=sys.executable))
        (self.root / "gh").chmod(0o755)
        self.pauses = []
        for patcher in (patch.dict(os.environ, FAKE_GH=folder.name,
                                   PATH=folder.name + os.pathsep + os.environ["PATH"]),
                        patch("gh_read.time.sleep", side_effect=self.pauses.append)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def serve(self, **script):
        keys = {"jobs": "/jobs", "list": "/artifacts?", "zip": "/zip"}
        (self.root / "script.json").write_text(json.dumps({keys[k]: v for k, v in script.items()}))

    def calls(self, part):
        lines = (self.root / "calls").read_text().splitlines()
        calls = [json.loads(line) for line in lines]
        for call in calls:  # Retries must never repeat a write.
            self.assertEqual(call[call.index("--method") + 1], "GET")
        return sum(any(part in arg for arg in call) for call in calls)

    def fetch(self):
        deadline = gh_read.time.monotonic() + 60
        items = gh_read.find("o/r", "11", ["bundle"], deadline)
        gh_read.download("o/r", items["bundle"], self.root / "out", deadline)

    def payload(self, data=None):
        data = data or zipped({"sub/file": "content"})
        (self.root / "a.zip").write_bytes(data)
        return artifact("bundle", data=data)

    def wait(self, **env):
        env = dict(dict(GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="2",
                        NAMES="bundle", PRODUCERS="release", TIMEOUT="60", INTERVAL="1"), **env)
        with patch("wait_artifacts.time.sleep"):
            wait_artifacts.wait(env)

    def test_artifact_listed_and_readable_late(self):
        item = self.payload()
        missing = {"status": 404, "said": "Not Found (HTTP 404)"}
        self.serve(list=[listed(), listed(), listed(item)], zip=[missing, {"file": "a.zip"}])
        self.fetch()
        self.assertEqual((self.root / "out/sub/file").read_text(), "content")
        self.assertEqual((self.calls("/artifacts?"), self.calls("/zip")), (3, 2))
        self.assertEqual(self.pauses, [2, 4, 2])

    def test_never_listed_ends_and_names_it(self):
        self.serve(list=[listed()])
        with self.assertRaisesRegex(TimeoutError, "bundle.*not listed yet"):
            self.fetch()
        self.assertEqual(self.calls("/artifacts?"), gh_read.ATTEMPTS)

    def test_slow_job_lookups_are_tried_again(self):
        slow = dict(jobs("completed", "success"), sleep=30)
        self.serve(jobs=[slow] * 4 + [jobs("completed", "success")], list=[listed(artifact("bundle"))])
        with patch.object(gh_read, "CALL", 1):
            self.wait()
        self.assertEqual(self.calls("/jobs"), 5)

    def test_hung_lookup_ends_at_the_limit_with_the_last_reply(self):
        self.serve(jobs=[dict(jobs("queued"), sleep=30)])
        started = gh_read.time.monotonic()
        with self.assertRaisesRegex(TimeoutError, "Awaited: bundle.*no complete reply"):
            self.wait(TIMEOUT="2")
        self.assertLess(gh_read.time.monotonic() - started, 15)

    def test_limit_names_the_awaited_artifact_and_producer_state(self):
        self.serve(jobs=[jobs("in_progress")])
        with self.assertRaisesRegex(TimeoutError, "Awaited: bundle.*build / release: in_progress"):
            self.wait(TIMEOUT="1")

    def test_unsuccessful_producer_ends_at_once(self):
        for conclusion in ("failure", "cancelled", "skipped"):
            with self.subTest(conclusion=conclusion):
                self.serve(jobs=[jobs("completed", conclusion)])
                with self.assertRaisesRegex(RuntimeError, "release.*" + conclusion):
                    self.wait()

    def test_server_errors_broken_connections_and_rate_limits_are_retried(self):
        self.serve(list=[{"status": 502}, {"status": 0, "said": "connection reset"},
                         {"status": 429, "headers": {"Retry-After": "40"}},
                         {"status": 403, "said": "You have exceeded a secondary rate limit (HTTP 403)",
                          "headers": {"Retry-After": "20"}},
                         listed(self.payload())], zip=[{"status": 503}, {"file": "a.zip"}])
        self.fetch()
        self.assertEqual(self.pauses, [2, 4, 40, 20, 2])

    def test_retry_after_beyond_the_limit_ends_without_another_request(self):
        self.serve(list=[{"status": 429, "headers": {"Retry-After": "3600"}}])
        with self.assertRaisesRegex(TimeoutError, "429"):
            self.fetch()
        self.assertEqual((self.calls("/artifacts?"), self.pauses), (1, []))

    def test_refusals_are_not_retried(self):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                (self.root / "calls").unlink(missing_ok=True)
                (self.root / "count0").unlink(missing_ok=True)
                self.serve(list=[{"status": status, "said": f"refused (HTTP {status})"}])
                with self.assertRaisesRegex(RuntimeError, f"refused.*{status}"):
                    self.fetch()
                with self.assertRaisesRegex(RuntimeError, "refused"):
                    self.wait(PRODUCERS="", GITHUB_RUN_ATTEMPT="1")
                self.assertEqual((self.calls("/artifacts?"), self.pauses), (2, []))

    def test_wrong_digest_or_size_is_not_fetched_again(self):
        item = self.payload()
        for field, value in (("digest", "sha256:" + "0" * 64), ("size_in_bytes", 1), ("digest", None)):
            with self.subTest(field=field, value=value):
                (self.root / "calls").unlink(missing_ok=True)
                self.serve(list=[listed(dict(item, **{field: value}))], zip=[{"file": "a.zip"}])
                with self.assertRaisesRegex(ValueError, "digest"):
                    self.fetch()
                self.assertLessEqual(self.calls("/zip"), 1)
                self.assertFalse((self.root / "out/sub").exists())

    def test_unsafe_members_and_ambiguous_names_are_rejected(self):
        for name in ("../escape", "/absolute", "a/../../b"):
            with self.subTest(name=name):
                self.serve(list=[listed(self.payload(zipped({name: "x"})))], zip=[{"file": "a.zip"}])
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    self.fetch()
        self.serve(list=[listed(artifact("bundle", 1), artifact("bundle", 2))])
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.fetch()

    def test_bundle_and_required_waits_stop_for_an_unsuccessful_producer(self):
        env = dict(GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="11", PRODUCERS="release")
        for conclusion in ("failure", "cancelled", "skipped"):
            self.serve(list=[listed()], jobs=[jobs("completed", conclusion)])
            for label in ("bundle", "required"):
                now = [0]

                def advance(seconds):
                    now[0] += seconds

                with self.subTest(conclusion=conclusion, wait=label), patch.dict(os.environ, env), \
                        patch("time.monotonic", side_effect=lambda: now[0]), \
                        patch("time.sleep", side_effect=advance), \
                        self.assertRaisesRegex(RuntimeError, "release.*" + conclusion):
                    if label == "bundle":
                        scurry.wait("bundle", 600, 10)
                    else:
                        required.wait("o/r", "11", {"bundle"}, 600, 10, {"release"})
                self.assertLess(now[0], 60)

    def test_throttled_and_failing_downloads_and_job_lookups(self):
        limited = {"status": 429, "headers": {"Retry-After": "45"}}
        self.serve(list=[listed(self.payload())], zip=[limited, {"status": 500}, {"status": 504}, {"file": "a.zip"}],
                   jobs=[{"status": 500}, limited, jobs("completed", "success")])
        self.fetch()
        self.assertEqual((self.pauses, self.calls("/zip")), ([45, 4, 8], 4))
        data = gh_read.repeat("jobs", gh_read.time.monotonic() + 60, lambda: gh_read.pages(
            "repos/o/r/actions/runs/11/jobs?per_page=100", gh_read.time.monotonic() + 60))
        self.assertEqual(data[0]["jobs"][0]["conclusion"], "success")
        self.assertEqual(self.pauses[3:], [2, 45])

    def test_large_archive_arrives_whole(self):
        content = os.urandom(1024 * 1024) * 64
        self.serve(list=[listed(self.payload(zipped({"tests.tar.zst": content})))], zip=[{"file": "a.zip"}])
        self.fetch()
        self.assertEqual((self.root / "out/tests.tar.zst").read_bytes(), content)

    def test_error_text_drops_query_strings(self):
        address = "https://store.example/a/b.zip?se=2027&sig=SECRET%3D&sv=1"
        for said in (f'Get "{address}": dial tcp: no such host', "x" * 260 + " " + address):
            with self.subTest(said=said[:20]):
                (self.root / "calls").unlink(missing_ok=True)
                (self.root / "count1").unlink(missing_ok=True)
                self.serve(list=[listed(self.payload())], zip=[{"status": 0, "said": said}])
                log = io.StringIO()
                with redirect_stdout(log), self.assertRaises(TimeoutError) as raised:
                    self.fetch()
                text = log.getvalue() + str(raised.exception)
                self.assertIn("https://store", text)
                for part in ("sig=", "SECRET", "?se"):
                    self.assertNotIn(part, text)

    def test_download_stops_once_it_passes_the_listed_size(self):
        self.serve(list=[listed(self.payload())], zip=[{"endless": True}])
        with self.assertRaisesRegex(ValueError, "larger than listed"):
            self.fetch()
        self.assertEqual((self.calls("/zip"), self.pauses), (1, []))

    def test_duplicates_nobody_asked_for_do_not_matter(self):
        self.serve(list=[listed(artifact("bundle"), artifact("log", 1), artifact("log", 2))])
        self.wait(PRODUCERS="", GITHUB_RUN_ATTEMPT="1")
        items = gh_read.find("o/r", "11", ["bundle"], gh_read.time.monotonic() + 60)
        self.assertEqual(list(items), ["bundle"])

    def test_every_page_is_read(self):
        pages = [{"body": {"total_count": 2, "artifacts": [artifact(n, i)]}} for i, n in enumerate(("a", "b"))]
        self.serve(list=pages)
        items = gh_read.find("o/r", "11", ["a", "b"], gh_read.time.monotonic() + 60)
        self.assertEqual(sorted(items), ["a", "b"])
        self.assertEqual(self.calls("page=2"), 1)


if __name__ == "__main__":
    unittest.main()
