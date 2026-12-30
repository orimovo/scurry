"""Read workflow state and artifacts through gh, with a time limit on every call.

Only GET requests, so trying again never repeats a write.
"""
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile

ATTEMPTS = 8  # Consecutive failures, or missing listings, before giving up.
CALL = 25     # Seconds for one metadata request.


class Transient(Exception):
    """A read that can succeed later."""

    def __init__(self, message, after=0):
        super().__init__(message)
        self.after = after


def delay(failures, after=0):
    return max(min(30, 2 ** failures), after)


def left(deadline, waiting_for="GitHub"):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError(f"Scurry deadline expired while waiting for {waiting_for}")
    return seconds


def classify(status, headers, said, missing_ok):
    """Return the exception for a failed request. Refusals are not Transient."""
    after = 0
    if headers.get("retry-after", "").isdigit():
        after = int(headers["retry-after"])
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    limited = status == 429 or status == 403 and (after or exhausted or "rate limit" in said.lower())
    if limited and not after and exhausted and headers.get("x-ratelimit-reset", "").isdigit():
        after = max(0, int(headers["x-ratelimit-reset"]) - int(time.time())) + 1
    if limited or status is None or status < 400 or status == 408 or status >= 500 \
            or status == 404 and missing_ok:
        return Transient(said, after)
    return RuntimeError("GitHub refused the request: " + said)


def response(stream):
    """Split `gh api -i` output, leaving the stream at the start of the body."""
    head = stream.read(65536)
    end = head.find(b"\r\n\r\n")
    if not head.startswith(b"HTTP/") or end < 0:
        stream.seek(0)
        return None, {}
    status, *lines = head[:end].decode("latin-1").splitlines()
    stream.seek(end + 4)
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}
    return int(status.split()[1]), headers


def brief(text):
    """Error text fit for a log: addresses without their query, then shortened."""
    return re.sub(r"""(https?://[^\s"'?]*)\?[^\s"']*""", r"\1", text).strip()[:300]


def run(cmd, stream, timeout, limit=None):
    """subprocess.run into a stream, stopping as soon as the output passes limit bytes."""
    expired = threading.Event()
    with tempfile.TemporaryFile() as errors, \
            subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors) as child:
        def stop():
            expired.set()
            child.kill()

        timer = threading.Timer(timeout, stop)
        timer.start()
        try:
            written = 0
            while block := child.stdout.read(1024 * 1024):
                written += len(block)
                if limit is not None and written > limit:
                    raise ValueError("artifact is larger than listed, so its digest cannot match")
                stream.write(block)
            child.wait()
        finally:
            timer.cancel()
            child.kill()  # Does nothing once the process has been waited for.
        if expired.is_set():
            raise subprocess.TimeoutExpired(cmd, timeout)
        errors.seek(0)
        return subprocess.CompletedProcess(cmd, child.returncode, stderr=errors.read())


def get(endpoint, timeout, stream, *, missing_ok=False, binary=False, limit=None):
    """Write one response to an empty stream and leave it positioned at the body."""
    cmd = ["gh", "api", "--hostname", "github.com", "--method", "GET", "-i", endpoint]
    escape = ["--allow-escape-sequences"] if binary else []
    try:
        result = run(cmd + escape, stream, timeout, limit)
        if escape and result.returncode and b"unknown flag" in result.stderr:
            # Older gh writes binary output without being asked.
            stream.seek(0)
            stream.truncate()
            result = run(cmd, stream, timeout, limit)
    except subprocess.TimeoutExpired:
        raise Transient(f"no complete reply within {timeout:.0f}s") from None
    stream.seek(0)
    status, headers = response(stream)
    if result.returncode:
        said = brief(result.stderr.decode(errors="replace")) or f"gh exit {result.returncode}"
        # Exit 4 is gh's own "no credential", which waiting cannot cure.
        if result.returncode == 4:
            raise RuntimeError("GitHub refused the request: " + said)
        raise classify(status, headers, said, missing_ok)


def page(endpoint, timeout):
    with tempfile.TemporaryFile() as stream:
        get(endpoint, timeout, stream)
        try:
            return json.loads(stream.read())
        except ValueError:
            raise Transient("incomplete JSON reply") from None


def pages(endpoint, deadline):
    """All pages of a listing that has total_count and one list."""
    found, count = [], 0
    joiner = "&" if "?" in endpoint else "?"
    while True:
        data = page(f"{endpoint}{joiner}page={len(found) + 1}", min(CALL, left(deadline)))
        found.append(data)
        size = next((len(v) for v in data.values() if isinstance(v, list)), 0)
        count += size
        if not size or count >= data.get("total_count", 0):
            return found


def repeat(what, deadline, attempt):
    """Run a read until it succeeds, is refused, or runs out of attempts or time."""
    for failures in range(1, ATTEMPTS + 1):
        try:
            return attempt()
        except Transient as error:
            pause = delay(failures, error.after)
            if failures == ATTEMPTS or pause >= deadline - time.monotonic():
                raise TimeoutError(f"Gave up on {what} after {failures} tries. GitHub last said: {error}") from None
            print(f"{what}: {error}. Trying again in {pause}s.", flush=True)
            time.sleep(pause)


def live(listing, run, wanted):
    """Wanted, unexpired artifacts of this run by name. Two under one name are ambiguous."""
    named = {}
    for data in listing:
        for item in data["artifacts"]:
            if wanted(item["name"]) and not item["expired"] and item["workflow_run"]["id"] == int(run):
                if named.setdefault(item["name"], item)["id"] != item["id"]:
                    raise ValueError("ambiguous artifact name, use attempt-specific inputs")
    return named


def find(repo, run, names, deadline, *, prefix=None):
    """List until every name is there. With a prefix, return all artifacts under it."""
    query = f"&name={names[0]}" if len(names) == 1 and not prefix else ""
    endpoint = f"repos/{repo}/actions/runs/{run}/artifacts?per_page=100{query}"

    def attempt():
        named = live(pages(endpoint, deadline), run,
                     lambda name: name in names or bool(prefix) and name.startswith(prefix))
        missing = sorted(set(names) - named.keys())
        if missing:
            raise Transient("not listed yet: " + ", ".join(missing))
        return named

    return repeat("artifact " + (prefix or ", ".join(names)), deadline, attempt)


def drop_head(stream):
    """Move the body to the start of its own file, so it is never on disk twice."""
    source, target = stream.tell(), 0
    while True:
        stream.seek(source)
        block = stream.read(1024 * 1024)
        if not block:
            break
        stream.seek(target)
        stream.write(block)
        source, target = source + len(block), target + len(block)
    stream.truncate(target)


def unzip(path, destination):
    with zipfile.ZipFile(path) as archive:
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            parts = entry.filename.split("/")
            if (any(p in ("", ".", "..") for p in parts) or "\\" in entry.filename or ":" in entry.filename
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise ValueError("unsafe artifact member")
            target = destination.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)


def download(repo, item, destination, deadline):
    """Fetch one artifact, check its size and digest, then extract it."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or ""):
        raise ValueError("artifact has no SHA-256 digest")
    endpoint = f"repos/{repo}/actions/artifacts/{int(item['id'])}/zip"
    most = item["size_in_bytes"] + 65536  # The reply headers come first.
    # Two minutes, or longer for an archive that needs it at 1 MiB/s.
    limit = max(120, item["size_in_bytes"] // 1024 ** 2)
    Path(destination).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination) as folder:
        archive = Path(folder) / "artifact.zip"

        def attempt():
            with archive.open("w+b") as out:
                get(endpoint, min(limit, left(deadline, item["name"])), out, missing_ok=True,
                    binary=True, limit=most)
                drop_head(out)

        repeat("download of " + item["name"], deadline, attempt)
        # A wrong size or digest is never fetched again.
        with archive.open("rb") as stream:
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        if archive.stat().st_size != item["size_in_bytes"] or digest != item["digest"]:
            raise ValueError(f"digest mismatch for artifact {item['name']}")
        unzip(archive, Path(destination))
