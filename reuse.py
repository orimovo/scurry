"""Opt-in exchange of a single runnable payload between repositories on GitHub.com."""
import hashlib
import json
import os
from pathlib import Path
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


def publish(root):
    archive = root / "bundle/tests.tar.zst"
    if archive.is_symlink() or not archive.is_file() or not 0 < archive.stat().st_size <= MAX_BYTES:
        raise ValueError("invalid payload")
    directory = root / "export"
    directory.mkdir()
    shutil.copyfile(archive, directory / "payload")
    (directory / "manifest.json").write_text(json.dumps({
        "key": identity(), "sha256": digest(archive), "revision": os.environ["GITHUB_SHA"]
    }))
    return f"scurry-export-{identity()}-{os.environ['GITHUB_RUN_ATTEMPT']}"


def api(endpoint):
    raw = subprocess.check_output(["gh", "api", "--hostname", "github.com", endpoint],
                                  stderr=subprocess.DEVNULL, timeout=10)
    return json.loads(raw)


def locate(source):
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
    runs = api(f"{prefix}/actions/workflows/{workflow}/runs?event=push&status=success&head_sha={rev}&per_page=10")
    for run in runs["workflow_runs"]:
        if not (run["event"] == "push" and run["status"] == "completed" and run["conclusion"] == "success"
                and run["path"] == ".github/workflows/" + workflow
                and run["head_sha"] == rev and run["head_branch"] == metadata["default_branch"]
                and run["repository"]["id"] == run["head_repository"]["id"] == metadata["id"]):
            continue
        name = f"scurry-export-{identity()}-{run['run_attempt']}"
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


def restore(root, source):
    # Never extract paths from the zip. Commit a verified file atomically.
    with tempfile.TemporaryDirectory(dir=root) as folder:
        endpoint, item, revision = locate(source)
        path = Path(folder) / "artifact.zip"
        with path.open("wb") as stream:
            subprocess.run(["gh", "api", "--allow-escape-sequences", "--hostname", "github.com", endpoint],
                           stdout=stream, stderr=subprocess.DEVNULL, check=True, timeout=45)
        payload = path.with_name("payload")
        unpack(path, item, revision, payload)
        payload.replace(root / "bundle/tests.tar.zst")


def main():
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
