"""Transfer named inputs between independent jobs of the same workflow attempt."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

import gh_read
import schedule
from wait_artifacts import check_producers, lines


def validate_names(names):
    if not isinstance(names, list) or any(
        not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", n) for n in names
    ):
        raise ValueError("requires must be a list of producer names")
    if len(names) != len(set(names)):
        raise ValueError("duplicate required producer")
    return names


def safe_path(name):
    if (any(p in ("", ".", "..") for p in name.split("/"))
            or "\\" in name or ":" in name or not name.isprintable()):
        raise ValueError(f"unsafe required path: {name!r}")
    return Path(name)


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular file: {path}")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def publish(root, name):
    validate_names([name])
    source = root / "output"
    if source.is_symlink() or not source.is_dir():
        raise ValueError("required output must be a directory")
    destination = root / "package"
    destination.mkdir()
    payload = destination / "payload"
    payload.mkdir()
    files = {}
    # Store blobs by digest so hidden names survive upload and identical files share storage.
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"symbolic links in required output: {path}")
        if path.is_dir():
            continue
        key = path.relative_to(source).as_posix()
        safe_path(key)
        sha = digest(path)
        if not (payload / sha).exists():
            shutil.copyfile(path, payload / sha)
        files[key] = {"sha256": sha, "executable": bool(path.stat().st_mode & 0o111)}
    if not files:
        raise ValueError("empty required output")
    (destination / "manifest.json").write_text(json.dumps({"producer": name, "files": files}))
    print(f"Packaged {len(files)} files for {name}")


def unpack(package, name, target):
    if (package / "producer-failed.txt").exists():
        raise RuntimeError(f"Required producer {name} failed")
    manifest = package / "manifest.json"
    payload = package / "payload"
    if manifest.is_symlink() or not manifest.is_file() or payload.is_symlink() or not payload.is_dir():
        raise ValueError("invalid required package")
    data = schedule.read(manifest)
    files = data["files"]
    if data["producer"] != name or not isinstance(files, dict) or not files:
        raise ValueError(f"unexpected manifest for {name}")
    target.mkdir()
    for path, info in files.items():
        output = target / safe_path(path)
        sha = info["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or type(info["executable"]) is not bool:
            raise ValueError(f"invalid manifest entry {path}")
        blob = payload / sha
        if digest(blob) != sha:
            raise ValueError(f"digest mismatch for {path}")
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(blob, output)
        output.chmod(0o755 if info["executable"] else 0o644)
    print(f"Verified {len(files)} files from {name}")


def wait(repo, run, expected, deadline, interval, producers=()):
    """Poll until every input is listed, and return them by name."""
    endpoint = f"repos/{repo}/actions/runs/{run}/artifacts?per_page=100"
    failures, said = 0, "nothing yet"
    check_jobs_at = time.monotonic() + 30
    while time.monotonic() < deadline:
        after = 0
        try:
            ready = gh_read.live(gh_read.pages(endpoint, deadline), run, expected.__contains__)
            missing = sorted(expected - ready.keys())
            if not missing:
                return {name: ready[name] for name in expected}
            said = "not listed: " + ", ".join(missing)
            if producers and time.monotonic() >= check_jobs_at:
                check_producers(repo, run, producers, deadline)
                check_jobs_at = time.monotonic() + 45
            failures = 0
        except gh_read.Transient as error:
            if time.monotonic() >= deadline and said != "nothing yet":
                break  # A request cut short by the limit says nothing new.
            failures += 1
            after, said = error.after, str(error)
            print(f"GitHub read failed ({failures}/{gh_read.ATTEMPTS}): {said}", flush=True)
            if failures >= gh_read.ATTEMPTS:
                break
        except TimeoutError:
            break
        pause = max(interval, gh_read.delay(failures, after)) if failures else interval
        time.sleep(max(0, min(pause, deadline - time.monotonic())))
    raise TimeoutError(f"required producer deadline expired. Awaited: {', '.join(sorted(expected))}. "
                       f"GitHub last said: {said}")


def fetch(root):
    names = validate_names(schedule.read(root / "config.json").get("requires", []))
    if not names:
        return
    base = (root / "name").read_text().strip()
    artifacts = {name: f"{base}-required-{name}" for name in names}
    repo, run = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    deadline = time.monotonic() + int(os.environ["TIMEOUT"])
    items = wait(repo, run, set(artifacts.values()), deadline, int(os.environ["INTERVAL"]),
                 lines(os.environ.get("PRODUCERS", "")))
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staged = Path(tmp) / "inputs"
        staged.mkdir()

        def download(name):
            package = Path(tempfile.mkdtemp(dir=tmp))
            gh_read.download(repo, items[artifacts[name]], package, deadline)
            unpack(package, name, staged / name)

        with ThreadPoolExecutor(max_workers=min(4, len(names))) as pool:
            list(pool.map(download, names))
        staged.rename(root / "inputs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("publish").add_argument("name")
    commands.add_parser("fetch")
    args = parser.parse_args()
    directory = Path(os.environ["RUNNER_TEMP"]) / "scurry"
    if args.operation == "publish":
        publish(directory, args.name)
    else:
        fetch(directory)
