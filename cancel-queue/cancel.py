"""Cancel only the original CI push for an abandoned Mergify draft."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode


LIMIT = 5
ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")


def api(endpoint, post=False):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", "--method",
                             "POST" if post else "GET", endpoint], timeout=5, capture_output=True)
    if result.returncode:
        if post and b"HTTP 409" in result.stderr:
            return False  # The run finished between the final read and cancellation.
        raise RuntimeError("GitHub Actions request failed")
    return True if post else json.loads(result.stdout)


def timestamp(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError):
        return None


def mergify(user):
    return user and user.get("login") == "mergify[bot]" and user.get("type") == "Bot"


def execute(event, env):
    workflow = env["WORKFLOW"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,90}\.ya?ml", workflow):
        raise ValueError("Expected a CI workflow filename")
    repo = env["GITHUB_REPOSITORY"]

    def same_repo(data):
        return (data and data.get("full_name") == repo and type(data.get("id")) is int
                and data["id"] > 0 and str(data["id"]) == env["GITHUB_REPOSITORY_ID"])

    number = event.get("number")
    pr = event.get("pull_request") or {}
    head = pr.get("head") or {}
    branch, sha = head.get("ref") or "", head.get("sha") or ""
    closed = timestamp(pr.get("closed_at"))

    def same_closure(candidate):
        base, source = candidate.get("base") or {}, candidate.get("head") or {}
        return (type(candidate.get("number")) is int and candidate["number"] == number
                and candidate.get("state") == "closed" and candidate.get("draft") is True
                and candidate.get("merged") is False and candidate.get("merged_at", False) is None
                and candidate.get("closed_at") == pr["closed_at"] and mergify(candidate.get("user"))
                and base.get("ref") == "main" and same_repo(base.get("repo")) and same_repo(source.get("repo"))
                and source.get("ref") == branch and source.get("sha") == sha)

    if not (env["GITHUB_EVENT_NAME"] == "pull_request" and event.get("action") == "closed"
            and same_repo(event.get("repository")) and type(number) is int and number > 0
            and re.fullmatch(r"mergify/merge-queue/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,200}", branch)
            and re.fullmatch(r"[0-9a-f]{40}", sha) and closed and same_closure(pr)):
        return

    def eligible(run):
        created = timestamp(run.get("created_at"))
        return (type(run.get("id")) is int and run["id"] > 0 and created and created <= closed
                and run.get("event") == "push" and run.get("path") == ".github/workflows/" + workflow
                and run.get("head_sha") == sha and run.get("head_branch") == branch
                and same_repo(run.get("repository")) and same_repo(run.get("head_repository"))
                and mergify(run.get("actor")) and type(run.get("run_attempt")) is int and run["run_attempt"] == 1
                and run.get("status") in ACTIVE and run.get("conclusion", False) is None)

    root = f"repos/{repo}/actions"
    query = urlencode(dict(event="push", head_sha=sha, branch=branch, per_page=LIMIT))
    listing = api(f"{root}/workflows/{workflow}/runs?{query}")
    runs = listing["workflow_runs"]
    if listing["total_count"] != len(runs) or len(runs) > LIMIT:
        raise ValueError("Incomplete queue push listing")
    for run in runs:
        if not eligible(run):
            continue
        path = f"{root}/runs/{run['id']}"
        current = api(path)
        if not (eligible(current) and current["id"] == run["id"]
                and current["created_at"] == run["created_at"]):
            continue
        # A delayed or replayed closure must not cancel a reopened draft.
        if not same_closure(api(f"repos/{repo}/pulls/{number}")):
            return
        if env.get("DRY_RUN") != "false":
            print("Would cancel queue run", run["id"])
        elif api(path + "/cancel", post=True):
            print("Requested cancellation of queue run", run["id"])


def main(env):
    execute(json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")), env)


if __name__ == "__main__":
    main(os.environ)
