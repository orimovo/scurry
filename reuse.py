"""Opt-in exchange of a single runnable payload between repositories on GitHub.com."""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from urllib.parse import quote

def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


MAX_BYTES = 512 * 1024 * 1024
SOURCE = re.compile(r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/\.github/workflows/([\w.-]+\.ya?ml)@([a-f0-9]{40})")


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def identity():
    key = os.environ["SHARE_KEY"]
    if not key.strip():
        raise ValueError("missing build identity")
    parts = ["v1", os.environ["RUNNER_OS"], os.environ["RUNNER_ARCH"], key]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


FILE_EVENTS = {"push", "workflow_dispatch", "schedule"}


def artifact_name(attempt, standalone):
    prefix = "scurry-file" if standalone else "scurry-export"
    return f"{prefix}-{identity()}-{int(attempt)}"


def publish(root, archive=None):
    standalone = archive is not None
    if not standalone:
        archive = root / "bundle/tests.tar.zst"
    if archive.is_symlink() or not archive.is_file() or not 0 < archive.stat().st_size <= MAX_BYTES:
        raise ValueError("invalid payload")
    directory = root / "export"
    directory.mkdir()
    shutil.copyfile(archive, directory / "payload")
    (directory / "manifest.json").write_text(json.dumps({
        "key": identity(), "sha256": digest(archive), "revision": os.environ["GITHUB_SHA"]
    }))
    return artifact_name(os.environ["GITHUB_RUN_ATTEMPT"], standalone)


def api(endpoint):
    raw = subprocess.check_output(["gh", "api", "--hostname", "github.com", endpoint],
                                  stderr=subprocess.DEVNULL, timeout=10)
    return json.loads(raw)


def verify_receipt(prefix, run, job_name, item):
    rid, attempt = int(run["id"]), int(run["run_attempt"])
    page = api(f"{prefix}/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100")
    job, = [j for j in page["jobs"] if j["name"] == job_name]
    if not (len(page["jobs"]) == page["total_count"] and job["run_id"] == rid
            and job["run_attempt"] == attempt and job["head_sha"] == run["head_sha"]
            and job["status"] == "completed" and job["conclusion"] == "success"
            and job["runner_group_id"] == 0 and job["runner_group_name"] == "GitHub Actions"):
        raise ValueError("untrusted producer job")
    endpoint = f"{prefix}/actions/jobs/{int(job['id'])}/logs"
    log = subprocess.check_output(["gh", "api", "--allow-escape-sequences", "--hostname", "github.com", endpoint],
                                  stderr=subprocess.DEVNULL, timeout=15)
    pattern = rb"(?m)^\d{4}-\d\d-\d\dT[0-9:.]+Z Scurry exchange " + re.escape(item["name"].encode())
    if re.findall(pattern + rb" artifact (\d+)\r?$", log) != [str(int(item["id"])).encode()]:
        raise ValueError("missing upload receipt")


def locate(source, job_name=None):
    match = SOURCE.fullmatch(source)
    if not match:
        raise ValueError("expected owner/repository/.github/workflows/file.yml@commit")
    repo, workflow, rev = match.groups()
    owner = os.environ["GITHUB_REPOSITORY_OWNER"]
    if repo.split("/")[0].lower() != owner.lower():
        raise ValueError("source belongs to a different account")
    prefix = "repos/" + repo
    metadata = api(prefix)
    if (metadata["visibility"] != "public" or metadata["full_name"].lower() != repo.lower()
            or str(metadata["owner"]["id"]) != os.environ["GITHUB_REPOSITORY_OWNER_ID"]):
        raise ValueError("repository identity mismatch")
    branch = quote(metadata["default_branch"], safe="")
    comparison = api(f"{prefix}/compare/{rev}...{branch}?per_page=1")
    if comparison["merge_base_commit"]["sha"] != rev:
        raise ValueError("revision outside default branch")
    standalone = job_name is not None
    events = FILE_EVENTS if standalone else {"push"}
    query = "" if standalone else "event=push&"
    runs = api(f"{prefix}/actions/workflows/{workflow}/runs?{query}status=success&head_sha={rev}&per_page=10")
    for run in runs["workflow_runs"]:
        if not (run["event"] in events and run["status"] == "completed" and run["conclusion"] == "success"
                and run["path"] == ".github/workflows/" + workflow
                and run["head_sha"] == rev and run["head_branch"] == metadata["default_branch"]
                and run["repository"]["id"] == run["head_repository"]["id"] == metadata["id"]):
            continue
        name = artifact_name(run["run_attempt"], standalone)
        artifacts = api(f"{prefix}/actions/runs/{run['id']}/artifacts?name={name}")["artifacts"]
        candidates = [item for item in artifacts if item["name"] == name and not item["expired"]]
        if len(candidates) != 1:
            continue
        item = candidates[0]
        provenance = item["workflow_run"]
        if (provenance["id"] != run["id"] or provenance["head_sha"] != rev
                or provenance["repository_id"] != metadata["id"]
                or provenance["head_repository_id"] != metadata["id"]
                or not 0 < item["size_in_bytes"] <= MAX_BYTES + 65536
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", item["digest"])):
            raise ValueError("invalid artifact metadata")
        if standalone:
            verify_receipt(prefix, run, job_name, item)
        return f"{prefix}/actions/artifacts/{item['id']}/zip", item, rev
    raise ValueError("no matching completed build")


def unpack(path, item, revision, destination):
    if path.stat().st_size != item["size_in_bytes"] or "sha256:" + digest(path) != item["digest"]:
        raise ValueError("archive digest mismatch")
    with zipfile.ZipFile(path) as bundle:
        if sorted(bundle.namelist()) != ["manifest.json", "payload"]:
            raise ValueError("unexpected artifact members")
        for entry in bundle.infolist():
            if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
                raise ValueError("invalid member type")
        if bundle.getinfo("manifest.json").file_size > 4096 or not 0 < bundle.getinfo("payload").file_size <= MAX_BYTES:
            raise ValueError("invalid artifact size")
        manifest = json.loads(bundle.read("manifest.json"), object_pairs_hook=unique_object)
        if manifest["key"] != identity() or manifest["revision"] != revision:
            raise ValueError("manifest identity mismatch")
        with bundle.open("payload") as src, destination.open("xb") as out:
            shutil.copyfileobj(src, out)
        if digest(destination) != manifest["sha256"]:
            raise ValueError("payload digest mismatch")


def restore(root, source, job_name=None, destination=None):
    # Never extract paths from the zip. Commit a verified file atomically.
    with tempfile.TemporaryDirectory(dir=root) as folder:
        endpoint, item, revision = locate(source, job_name)
        path = Path(folder) / "artifact.zip"
        with path.open("wb") as stream:
            subprocess.run(["gh", "api", "--allow-escape-sequences", "--hostname", "github.com", endpoint],
                           stdout=stream, stderr=subprocess.DEVNULL, check=True, timeout=45)
        payload = path.with_name("payload")
        unpack(path, item, revision, payload)
        if destination is None:
            payload.replace(root / "bundle/tests.tar.zst")
        else:
            # Same filesystem. Never replace an existing consumer file.
            os.link(payload, destination)


def workspace_file(value):
    relative = Path(value)
    if (not relative.parts or PureWindowsPath(value).anchor or ".." in relative.parts
            or ":" in value or any(c in value for c in "\r\n\0")):
        raise ValueError("expected a workspace file")
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve(strict=True)
    path = root / relative
    if path.is_symlink() or path.parent.resolve(strict=True) != path.parent:
        raise ValueError("linked path")
    return path


def exchange():
    mode = os.environ["MODE"]
    if mode == "save":
        if (os.environ["GITHUB_EVENT_NAME"] not in FILE_EVENTS or not os.environ["DEFAULT_BRANCH"]
                or os.environ["GITHUB_REF"] != "refs/heads/" + os.environ["DEFAULT_BRANCH"]):
            raise ValueError("expected a default branch build")
        path = workspace_file(os.environ["FILE_PATH"])
        if path.stat().st_nlink != 1:
            raise ValueError("linked file")
        root = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
        name = publish(root, path)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print("name=" + name, "folder=" + str(root / "export"), sep="\n", file=out)
        return
    if mode != "restore":
        raise SystemExit("Expected save or restore")
    try:
        job = os.environ["SOURCE_JOB"]
        if not os.environ.get("GH_TOKEN") or not job.strip():
            raise ValueError("missing reader or source job")
        path = workspace_file(os.environ["FILE_PATH"])
        if path.exists():
            raise ValueError("destination already exists")
        restore(path.parent, os.environ["REUSE_FROM"], job, path)
    except Exception as error:
        print(f"Scurry file unavailable ({type(error).__name__}).")
        return
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("hit=true", file=out)


def main():
    if sys.argv[1] == "exchange":
        return exchange()
    root = Path(os.environ["RUNNER_TEMP"]) / "scurry"
    if sys.argv[1] == "publish":
        name = publish(root)
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("name=" + name, file=out)
        return
    if sys.argv[1] != "restore":
        raise SystemExit("Expected publish or restore")
    try:
        if not os.environ.get("GH_TOKEN"):
            raise ValueError("no reader credential")
        root = root.with_name("scurry-import")
        (root / "bundle").mkdir(parents=True, exist_ok=True)
        restore(root, os.environ["REUSE_FROM"])
    except Exception as error:
        # The optional transport must never make a required local build fail.
        # Do not log signed URLs, tokens or untrusted API response contents.
        print(f"Shared artifact unavailable ({type(error).__name__}). Building locally.")
        return
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print("hit=true", file=out)
    print("Verified shared payload. Discovering tests locally.")


if __name__ == "__main__":
    main()
