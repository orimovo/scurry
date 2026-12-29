"""Move one opaque build product from a same-repository PR to read-only CI."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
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
import time
from typing import NamedTuple
from urllib.parse import quote
import zipfile

LIMIT = 1024 ** 3


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def noninputs():
    paths = sorted(set(os.environ.get("NONINPUTS", "").split()))
    for path in paths:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", path) or ".." in path:
            raise ValueError("invalid top-level noninput")
    return paths


def build_tree(revision):
    # Git tree IDs cover the entire subtree, including modes. Keep new
    # roots and hidden files (especially .github) in the comparison.
    ignored = set(noninputs())
    entries = subprocess.check_output(["git", "ls-tree", "-z", revision])
    result = {}
    for entry in entries.split(b"\0"):
        if entry:
            metadata, path = entry.decode("utf-8").split("\t", 1)
            mode, kind, sha = metadata.split()
            if path not in ignored:
                result[path] = (mode, kind, sha)
    return result


def workflow_matches(tree):
    if tree == git("rev-parse", "HEAD^{tree}"):
        return True
    ignored = set(noninputs())
    if not ignored:
        return False
    # The synthetic PR tree may not exist in the shallow main checkout.
    # Fetch just its root. Never accept a partial or ambiguous response.
    page = api(f"git/trees/{tree}")
    if page["sha"] != tree or page["truncated"] is not False:
        return False
    entries = {item["path"]: (item["mode"], item["type"], item["sha"])
               for item in page["tree"]}
    return (len(entries) == len(page["tree"])
            and {k: v for k, v in entries.items() if k not in ignored} == build_tree("HEAD"))


def fingerprint(revision):
    excluded = sorted(set(os.environ.get("EXCLUDE", "").split()))
    roots = noninputs()
    if roots:
        excluded.extend(roots)
    if not excluded:
        return git("rev-parse", revision + "^{tree}")
    for path in excluded:
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", path) or ".." in path:
            raise ValueError("invalid excluded source path")
    listing = subprocess.check_output(["git", "ls-tree", "-rz", revision])
    prefixes = [path.rstrip("/").encode() for path in excluded]
    digest = hashlib.sha256()
    if roots:
        digest.update(json.dumps(["noninputs-v1", roots]).encode() + b"\0")
    for entry in listing.split(b"\0"):
        if entry:
            path = entry.split(b"\t", 1)[1]
            if not any(path == p or path.startswith(p + b"/") for p in prefixes):
                if roots and entry.startswith(b"120000 "):
                    raise ValueError("filtered build contains a symlink")
                digest.update(entry + b"\0")
    return digest.hexdigest()


def name(attempt):
    inputs = [fingerprint("HEAD"), os.environ["RUNNER_OS"], os.environ["RUNNER_ARCH"],
              os.environ["ImageVersion"], os.environ["BUILD_KEY"]]
    if not all(item.strip() for item in inputs):
        raise ValueError("missing build identity")
    return f"scurry-preflight-{hashlib.sha256(json.dumps(inputs).encode()).hexdigest()}-{attempt}"


def api(path):
    url = f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    cmd = ["gh", "api", "--hostname", "github.com", url]
    # A transient metadata timeout can cost a full rebuild. Retry the read
    # once, leaving all provenance checks and the download deadline intact.
    try:
        data = subprocess.check_output(cmd, timeout=8, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        print("Preflight metadata timed out. Retrying once.", file=sys.stderr)
        data = subprocess.check_output(cmd, timeout=15, stderr=subprocess.DEVNULL)
    return json.loads(data)


class SingleParent(NamedTuple):
    base: str


def candidate(event, ref):
    if event == "push" and ref == "refs/heads/main":
        if not (os.environ.get("MERGED") == "true" and os.environ["DEFAULT_BRANCH"] == "main"
                and os.environ.get("EARLY") == "true"):
            raise ValueError("merged reuse requires an explicit opt-in and producer receipts")
        parents = git("show", "-s", "--format=%P", "HEAD").split()
        if len(parents) == 1:
            if os.environ.get("SINGLE_PARENT") != "true" or not re.fullmatch(r"[0-9a-f]{40}", parents[0]):
                raise ValueError("unverified merge")
            return SingleParent(parents[0])
        _, head = parents
        # Legacy EXCLUDE remains queue-only. Main requires separate opt-in.
        if noninputs():
            if build_tree(head) != build_tree("HEAD"):
                raise ValueError("merged inputs changed")
        elif git("rev-parse", head + "^{tree}") != git("rev-parse", "HEAD^{tree}"):
            raise ValueError("merged tree changed")
        return head
    if event == "push" and ref.startswith("refs/heads/mergify/merge-queue/"):
        parents = git("show", "-s", "--format=%P", "HEAD").split()
        if len(parents) == 2:
            return parents[1]
    elif event == "workflow_dispatch" and ref.startswith("refs/heads/") and ref not in ("refs/heads/main", "refs/heads/" + os.environ.get("DEFAULT_BRANCH", "main")):
        return git("rev-parse", "HEAD")
    raise ValueError("not a queue commit or branch benchmark")


def runner_key(key, runner):
    if not runner:
        raise ValueError("missing runner identity")
    digest = hashlib.sha256(json.dumps([key, runner]).encode()).hexdigest()
    return f"scurry-preflight-{digest}-{key.rsplit('-', 1)[1]}"


def successful_jobs(run, key):
    # The runner name only narrows the search. The upload receipt in the
    # successful job log binds the artifact ID while other jobs are running.
    attempt = run["run_attempt"]
    page = api(f"actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")
    if page["total_count"] != len(page["jobs"]):
        raise ValueError("incomplete jobs list")
    return {runner_key(key, j["runner_name"]): j for j in page["jobs"]
            if j["run_id"] == run["id"] and j["run_attempt"] == attempt
            and j["head_sha"] == run["head_sha"] and j["status"] == "completed"
            and j["conclusion"] == "success" and j["runner_name"]}


def check_receipt(job, artifact):
    url = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/jobs/{int(job['id'])}/logs"
    try:
        log = subprocess.check_output(["gh", "api", "--hostname", "github.com", "--allow-escape-sequences", url],
                                      timeout=10, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        print("Preflight producer receipt timed out.", file=sys.stderr)
        raise
    receipt = f"Scurry uploaded artifact {int(artifact['id'])}".encode()
    if not re.search(rb"(?m)^\d{4}-\d{2}-\d{2}T[0-9:.]+Z " + receipt + rb"\r?$", log):
        raise ValueError("missing producer receipt")


def merged_pr(run, head, repo, pulls, *, single=None):
    # GitHub clears workflow_runs.pull_requests after branch deletion. Bind
    # the run to the actual merge via the PR, then check the synthetic merge
    # used by pull_request against the complete accepted source tree.
    sha = os.environ["GITHUB_SHA"]
    pr, = pulls
    title = re.fullmatch(r"Scurry PR ([1-9][0-9]*) at ([0-9a-f]{40})", run["display_title"])
    if not (pr["state"] == "closed" and pr["merged_at"] and pr["merge_commit_sha"] == sha
            and pr["base"]["ref"] == "main" and pr["head"]["sha"] == head
            and pr["base"]["repo"]["id"] == pr["head"]["repo"]["id"] == repo
            and run["updated_at"] <= pr["merged_at"] and title and int(title[1]) == pr["number"]
            and all(p["number"] == pr["number"] for p in run["pull_requests"])):
        raise ValueError("unverified merge")
    merge = api("git/commits/" + title[2])
    base, source = merge["parents"]
    if merge["sha"] != title[2] or source["sha"] != head:
        raise ValueError("different PR workflow tree")
    if single:
        if base["sha"] != single.base or merge["tree"]["sha"] != git("rev-parse", "HEAD^{tree}"):
            raise ValueError("different PR workflow tree")
    elif not workflow_matches(merge["tree"]["sha"]):
        raise ValueError("different PR workflow tree")
    return pr


def prebuild_run(head):
    runs = api(f"actions/runs?event=pull_request&head_sha={head}&per_page=50")["workflow_runs"]
    return next(r for r in runs if r["path"] == ".github/workflows/prebuild.yml")


def locate_single(single):
    # A squash has no second parent. Bind the only associated PR to this
    # exact one-commit push before using its head in any API request.
    sha = os.environ["GITHUB_SHA"]
    repo = int(os.environ["GITHUB_REPOSITORY_ID"])
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    if not (event["ref"] == "refs/heads/main" and event["after"] == sha
            and event["before"] == single.base and event["forced"] is False
            and event["created"] is False and event["deleted"] is False
            and event["repository"]["id"] == repo and event["repository"]["default_branch"] == "main"):
        raise ValueError("unverified merge")
    pr, = api(f"commits/{sha}/pulls")
    head = pr["head"]["sha"]
    if not (pr["state"] == "closed" and pr["merged_at"] == pr["closed_at"]
            and pr["merge_commit_sha"] == sha and pr["base"]["sha"] == single.base
            and pr["base"]["ref"] == "main" and pr["head"]["ref"] and pr["head"]["ref"] != "main"
            and pr["base"]["repo"]["id"] == pr["head"]["repo"]["id"] == repo
            and re.fullmatch(r"[0-9a-f]{40}", head) and head not in (sha, single.base)):
        raise ValueError("unverified merge")
    merged = datetime.strptime(pr["merged_at"], "%Y-%m-%dT%H:%M:%SZ")
    # The PR commit need not exist locally. Compare whole trees here and
    # in merged_pr, regardless of any configured noninputs or exclusions.
    with ThreadPoolExecutor(max_workers=1) as pool:
        source = pool.submit(api, "git/commits/" + head)
        run = prebuild_run(head)
        commit = source.result()
    if commit["sha"] != head or commit["tree"]["sha"] != git("rev-parse", "HEAD^{tree}"):
        raise ValueError("merged tree changed")
    if not isinstance(run["pull_requests"], list) or len(run["pull_requests"]) > 1:
        raise ValueError("unverified merge")
    if run["pull_requests"]:
        linked = run["pull_requests"][0]
        for side in ("head", "base"):
            actual, expected = linked[side], pr[side]
            if not (actual["sha"] == expected["sha"] and actual["ref"] == expected["ref"]
                    and actual["repo"]["id"] == repo):
                raise ValueError("unverified merge")
    if datetime.strptime(run["updated_at"], "%Y-%m-%dT%H:%M:%SZ") > merged:
        raise ValueError("unverified merge")
    merged_pr(run, head, repo, [pr], single=single)
    return head, verified_artifact(head, repo, run, pr, merged=True)


def locate(head, merged=False):
    repo = int(os.environ["GITHUB_REPOSITORY_ID"])
    if merged:
        # The merge and the PR run are independent reads. Join before trusting either.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pulls = pool.submit(api, f"commits/{os.environ['GITHUB_SHA']}/pulls")
            run = prebuild_run(head)
            pr = merged_pr(run, head, repo, pulls.result())
    else:
        run = prebuild_run(head)
        pr, = run["pull_requests"]
    return verified_artifact(head, repo, run, pr, merged)


def verified_artifact(head, repo, run, pr, merged):
    early = os.environ.get("EARLY") == "true"
    running = early and not merged and run["status"] == "in_progress" and run["conclusion"] is None
    if not ((running or (run["status"] == "completed" and run["conclusion"] == "success"))
            and run["event"] == "pull_request" and run["head_sha"] == pr["head"]["sha"] == head
            and run["repository"]["id"] == run["head_repository"]["id"] == repo
            and pr["base"]["repo"]["id"] == pr["head"]["repo"]["id"] == repo
            and pr["base"]["ref"] == "main" and pr["head"]["ref"] == run["head_branch"]
            and (merged or api("git/ref/heads/" + quote(run["head_branch"], safe="/"))["object"]["sha"] == head)):
        raise ValueError("untrusted or superseded PR build")
    key = name(run["run_attempt"])
    if early:
        # Neither read depends on the other. Require both before downloading.
        with ThreadPoolExecutor(max_workers=1) as pool:
            producers = pool.submit(successful_jobs, run, key)
            page = api(f"actions/runs/{run['id']}/artifacts?per_page=100")
            jobs = producers.result()
        if page["total_count"] != len(page["artifacts"]):
            raise ValueError("incomplete artifacts list")
        item, = (a for a in page["artifacts"] if a["name"] in jobs)
        key = item["name"]
    else:
        item, = api(f"actions/runs/{run['id']}/artifacts?name={key}")["artifacts"]
    origin = item["workflow_run"]
    if not (item["name"] == key and not item["expired"] and origin["id"] == run["id"]
            and origin["head_sha"] == head and origin["repository_id"] == origin["head_repository_id"] == repo
            and 0 < item["size_in_bytes"] <= LIMIT + 1048576):
        raise ValueError("wrong or expired artifact")
    if merged and not (early and jobs[key]["runner_group_id"] == 0
                       and jobs[key]["runner_group_name"] == "GitHub Actions"):
        raise ValueError("expected a GitHub-hosted producer")
    if running or merged:
        check_receipt(jobs[key], item)
    return item


def unpack(path, item, destination):
    if path.stat().st_size != item["size_in_bytes"]:
        raise ValueError("wrong artifact length")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if item["digest"] != "sha256:" + digest.hexdigest():
        raise ValueError("wrong artifact digest")
    with zipfile.ZipFile(path) as archive:
        entry, = archive.infolist()
        if (entry.filename != "payload" or not 0 < entry.file_size <= LIMIT
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise ValueError("unexpected payload")
        with archive.open(entry) as src, destination.open("xb") as out:
            shutil.copyfileobj(src, out)


def download(folder, item):
    # Resolve provenance once. A second GET may only request the same artifact.
    url = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{item['id']}/zip"
    cmd = ["gh", "api", "--hostname", "github.com", "--allow-escape-sequences", url]
    deadline = time.monotonic() + 45
    small = item["size_in_bytes"] <= 32 * 1024 ** 2
    for attempt in range(2):
        path = folder / f"artifact-{attempt}.zip"
        with path.open("xb") as out:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print("Preflight archive timed out.", file=sys.stderr)
                raise TimeoutError
            limit = min(15, remaining) if small and not attempt else remaining
            try:
                subprocess.run(cmd, stdout=out, stderr=subprocess.DEVNULL, timeout=limit, check=True)
                return path
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
                reason = "timed out" if isinstance(error, subprocess.TimeoutExpired) else "transfer failed"
                print(f"Preflight archive {reason}.", file=sys.stderr)
                if attempt or not small or time.monotonic() >= deadline:
                    raise
                print("Retrying the Preflight archive once.", file=sys.stderr)


def restore(destination):
    head = candidate(os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"])
    if git("rev-parse", "HEAD") != os.environ["GITHUB_SHA"]:
        raise ValueError("queue inputs changed")
    if isinstance(head, SingleParent):
        head, item = locate_single(head)
    else:
        if fingerprint(head) != fingerprint("HEAD"):
            raise ValueError("queue inputs changed")
        item = locate(head, merged=os.environ["GITHUB_REF"] == "refs/heads/main")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        path = download(Path(tmp), item)
        payload = path.with_name("payload")
        unpack(path, item, payload)
        payload.replace(destination)
    print(f"Verified Preflight run {item['workflow_run']['id']} for {head}")


def save(source):
    if os.environ["GITHUB_EVENT_NAME"] != "pull_request":
        raise ValueError("Preflight saves require pull_request")
    pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["pull_request"]
    if not (pr["head"]["repo"]["id"] == pr["base"]["repo"]["id"] == int(os.environ["GITHUB_REPOSITORY_ID"])
            and pr["base"]["ref"] == "main" and git("rev-parse", "HEAD") == pr["head"]["sha"]):
        raise ValueError("expected same-repository PR head targeting main")
    if source.is_symlink() or not source.is_file() or not 0 < source.stat().st_size <= LIMIT:
        raise ValueError("expected one regular file up to 1 GiB")
    key = name(os.environ["GITHUB_RUN_ATTEMPT"])
    if os.environ.get("EARLY") == "true":
        key = runner_key(key, os.environ["RUNNER_NAME"])
    directory = Path(os.environ["RUNNER_TEMP"]) / key
    directory.mkdir()
    shutil.copyfile(source, directory / "payload")
    return "name=" + key


def main():
    mode = os.environ["MODE"]
    root = Path(os.environ["RUNNER_TEMP"])
    if os.environ["ROLE"] == "producer":
        path = root / "scurry/bundle/tests.tar.zst"
    else:
        path = Path(os.environ["FILE"])
        if not path.name or path.is_absolute() or ".." in path.parts or Path.cwd() not in path.resolve().parents:
            raise ValueError("expected a workspace-relative file")
    if mode == "save":
        result = save(path)
    elif mode == "restore":
        try:
            restore(path)
        except Exception as error:
            # Only emit fixed diagnostic labels. API errors may contain untrusted text.
            reasons = {"merged inputs changed", "merged tree changed", "queue inputs changed", "unverified merge",
                       "different PR workflow tree", "untrusted or superseded PR build",
                       "missing producer receipt", "wrong or expired artifact"}
            reason = str(error) if type(error) is ValueError and str(error) in reasons else type(error).__name__
            print(f"Preflight miss ({reason}). Build locally.")
            result = "hit=false"
        else:
            result = "hit=true"
    else:
        raise SystemExit("Expected save or restore")
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(result, file=output)


if __name__ == "__main__":
    main()
