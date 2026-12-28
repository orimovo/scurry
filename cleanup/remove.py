"""Discard completed CI transfers. Never download or execute PR artifacts."""
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode


PREFLIGHT = r"scurry-preflight-[0-9a-f]{64}-[0-9]+"
WORKFLOW = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")
TOKENS = {"{n}": r"[0-9]+", "{sha}": r"[0-9a-f]{40}"}


def rules(groups, artifacts):
    """Only literals and two bounded-purpose placeholders, never arbitrary regex."""
    result = {}
    for text, is_group in ((groups, True), (artifacts, False)):
        for line in text.splitlines():
            if not line.strip():
                continue
            workflow, _, names = line.partition(":")
            workflow = workflow.strip()
            if not WORKFLOW.fullmatch(workflow) or not names.strip():
                raise ValueError("expected workflow.yml: name ...")
            for name in names.split():
                if is_group:
                    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                        raise ValueError("invalid Scurry group")
                    pattern = rf"scurry-{re.escape(name)}-[0-9]+(?:-result-[0-9]+)?"
                else:
                    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:(?:\{n\}|\{sha\})[A-Za-z0-9_.-]*)*", name):
                        raise ValueError("invalid transfer name")
                    pattern = re.escape(name)
                    for token, matcher in TOKENS.items():
                        pattern = pattern.replace(re.escape(token), matcher)
                result.setdefault(workflow, []).append(pattern)
    return {file: "|".join(patterns) for file, patterns in result.items()}


def pages(endpoint):
    path = "repos/" + os.environ["GITHUB_REPOSITORY"] + "/" + endpoint
    return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", path]))


def artifacts(run, pattern):
    # Snapshot every page before deleting anything, so pagination cannot skip a file.
    path = f"actions/runs/{int(run['id'])}"
    snapshot = pages(path + "/artifacts?per_page=100")
    current, = pages(path)
    if current["status"] != "completed" or current["run_attempt"] != run["run_attempt"]:
        return
    for page in snapshot:
        for item in page["artifacts"]:
            origin = item["workflow_run"]
            if (not item["expired"] and origin["id"] == run["id"]
                    and origin["repository_id"] == origin["head_repository_id"] == run["repository"]["id"]
                    and origin["head_sha"] == run["head_sha"] and re.fullmatch(pattern, item["name"])
                    and not item["name"].endswith("-timings")
                    and (pattern == PREFLIGHT or not item["name"].startswith("scurry-preflight-"))):
                yield int(item["id"]), item["size_in_bytes"]


def candidates(trigger, repo_id, owner, transfers, preflight="", closed="", merged=""):
    if (trigger["status"] != "completed" or trigger["repository"]["id"] != repo_id
            or (trigger.get("head_repository") or {}).get("id") != repo_id):
        return
    if not trigger["path"].startswith(".github/workflows/"):
        return
    workflow = trigger["path"].removeprefix(".github/workflows/")
    branch = trigger["head_branch"]
    if workflow in transfers:
        if trigger["conclusion"] == "success" and trigger["event"] in ("push", "workflow_dispatch", "merge_group", "pull_request"):
            yield from artifacts(trigger, transfers[workflow])
    retire = None
    if merged and workflow == merged and branch == "main" and trigger["event"] == "push":
        if trigger["conclusion"] != "success":
            return
        # A completed main run frees only the exact PR head merged by this
        # commit. Unmatched builds expire via the normal two-day retention.
        prs, = pages(f"commits/{trigger['head_sha']}/pulls")
        matched = [pr for pr in prs if pr["merged_at"] and pr["merge_commit_sha"] == trigger["head_sha"]
                   and pr["base"]["ref"] == "main" and (pr["head"]["repo"] or {}).get("id") == repo_id]
        if len(matched) != 1:
            return
        branch = matched[0]["head"]["ref"]
        retire = matched[0]["head"]["sha"]
    elif not preflight or workflow not in (preflight, closed) or trigger["event"] != "pull_request":
        return
    query = urlencode(dict(branch=branch, event="pull_request", per_page=100))
    runs = [run for page in pages("actions/runs?" + query) for run in page["workflow_runs"]
            if run["path"] == ".github/workflows/" + preflight and run["event"] == "pull_request"
            and run["status"] == "completed" and run["head_branch"] == branch
            and (run.get("head_repository") or {}).get("id") == run["repository"]["id"] == repo_id]
    # Query live heads after listing runs so an older completion can't delete a newer push.
    query = urlencode(dict(head=owner + ":" + branch, state="all" if merged else "open", per_page=100))
    live = {pr["head"]["sha"] for page in pages("pulls?" + query) for pr in page
            if not merged or pr["state"] == "open" or (not retire and pr["merged_at"])}
    for run in runs:
        if retire and run["head_sha"] != retire:
            continue
        if run["head_sha"] not in live or run["conclusion"] != "success":
            yield from artifacts(run, PREFLIGHT)


def execute(event, env):
    repo = event["repository"]
    if (env["GITHUB_EVENT_NAME"] != "workflow_run" or event["action"] != "completed"
            or env["GITHUB_REF"] != "refs/heads/" + repo["default_branch"]
            or repo["full_name"] != env["GITHUB_REPOSITORY"]):
        raise ValueError("expected a completed workflow on the caller repository")
    transfers = rules(env["GROUPS_CONFIG"], env["ARTIFACTS_CONFIG"])
    preflight, closed = env["PREFLIGHT_FILE"], env["CLOSED_FILE"]
    for file in (preflight, closed):
        if file and (not WORKFLOW.fullmatch(file) or file in transfers):
            raise ValueError("expected a separate workflow filename for Preflight cleanup")
    if closed and not preflight:
        raise ValueError("closed-workflow requires preflight-workflow")
    merged = env.get("MERGED_FILE", "")
    if merged and (not preflight or not WORKFLOW.fullmatch(merged) or merged in (preflight, closed)):
        raise ValueError("expected a separate main workflow with Preflight cleanup")
    dry_run = env["DRY_RUN"] != "false"
    items = candidates(event["workflow_run"], repo["id"], repo["owner"]["login"],
                       transfers, preflight, closed, merged)
    count = total = 0
    for identifier, size in items:
        if not dry_run:
            url = f"repos/{repo['full_name']}/actions/artifacts/{identifier}"
            result = subprocess.run(["gh", "api", "--method", "DELETE", url], capture_output=True)
            if result.returncode:
                if b"HTTP 404" in result.stderr:
                    continue
                raise RuntimeError(f"Could not delete artifact {identifier}")
        print(f"{'Would remove' if dry_run else 'Removed'} temporary artifact {identifier} ({size} bytes)")
        count += 1
        total += size
    return f"Scurry cleanup {'preview' if dry_run else 'complete'} • {count} artifacts • {total} bytes"


if __name__ == "__main__":
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    summary = execute(event, os.environ)
    print(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        print(summary, file=output)
