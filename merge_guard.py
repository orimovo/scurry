"""Check a direct merge candidate without downloading or executing PR code."""
import argparse
import json
import re
import subprocess
import sys
from urllib.parse import quote


def api(path, *options):
    raw = subprocess.check_output(["gh", "api", "--hostname", "github.com", path, *options])
    return json.loads(raw)


def check(repo, number, update=False, request=api):
    if (not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            or repo.split("/")[1] in (".", "..") or number < 1):
        raise ValueError("Expected OWNER/REPO and a positive PR number")
    root = f"repos/{repo}"
    path = f"{root}/pulls/{number}"

    def tip(branch):
        ref = request(f"{root}/git/ref/heads/{quote(branch, safe='/')}")
        if (ref["ref"] != "refs/heads/" + branch or ref["object"]["type"] != "commit"
                or not re.fullmatch("[0-9a-f]{40}", ref["object"]["sha"])):
            raise ValueError("Unexpected branch ref")
        return ref["object"]["sha"]

    def snapshot():
        pr = request(path)
        base, head = pr["base"], pr["head"]
        if not (pr["number"] == number and pr["state"] == "open"
                and base["ref"] == base["repo"]["default_branch"] == "main"
                and head["ref"] != "main" and head["repo"]
                and head["repo"]["id"] == base["repo"]["id"]
                and base["repo"]["full_name"].lower() == repo.lower()
                and re.fullmatch("[0-9a-f]{40}", head["sha"])):
            raise ValueError("Expected an open same-repository PR targeting main")
        # PR metadata can retain an earlier base SHA after another PR merges.
        # Read main last to minimize the window before the caller acts.
        if tip(head["ref"]) != head["sha"]:
            return None
        return tip("main"), head["sha"], head["ref"], base["repo"]["id"]

    before = snapshot()
    if before is None:
        return 3, "PR head differs from its live branch. Run again."
    base, head, branch, repo_id = before
    comparison = request(f"{root}/compare/{base}...{head}?per_page=1")
    if comparison["base_commit"]["sha"] != base:
        raise ValueError("Unexpected comparison base")
    if comparison["merge_base_commit"]["sha"] != base:
        if not update:
            return 3, "Stale branch. Refresh from main before running Preflight."
        if snapshot() != before:
            return 3, "PR changed during the check. Run again."
        request(path + "/update-branch", "--method", "PUT", "-f", f"expected_head_sha={head}")
        return 6, "Branch update requested. Wait for fresh checks and run again."

    # Match the newest producer that the main push will actually consult.
    runs = request(f"{root}/actions/runs?event=pull_request&head_sha={head}&per_page=50")
    run = next((r for r in runs["workflow_runs"] if r["path"] == ".github/workflows/prebuild.yml"), None)
    if not run or run["status"] != "completed":
        return 4, "Waiting for Preflight on this head."
    if run["conclusion"] != "success":
        return 5, "Preflight did not succeed."
    title = re.fullmatch(rf"Scurry PR {number} at ([0-9a-f]{{40}})", run["display_title"])
    if not (title and run["event"] == "pull_request" and run["head_sha"] == head
            and run["head_branch"] == branch and run["repository"]["id"] == repo_id
            and run["head_repository"]["id"] == repo_id
            and [p["number"] for p in run["pull_requests"]] == [number]):
        raise ValueError("Preflight does not match this PR")
    merge = request(f"{root}/git/commits/{title[1]}")
    source = request(f"{root}/git/commits/{head}")
    if (merge["sha"] != title[1] or source["sha"] != head
            or [p["sha"] for p in merge["parents"]] != [base, head]
            or merge["tree"]["sha"] != source["tree"]["sha"]):
        return 3, "Preflight used a different merge. Refresh the PR build."
    if snapshot() != before:
        return 3, "PR changed during the check. Run again."
    return 0, f"Preflight ready for head {head} on main {base}."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("number", type=int, metavar="PR")
    parser.add_argument("--update", action="store_true", help="Request a branch update if behind main")
    args = parser.parse_args()
    try:
        code, message = check(args.repository, args.number, args.update)
    except (OSError, subprocess.CalledProcessError):
        return 1
    except (ValueError, TypeError, KeyError) as exc:
        print(f"Unable to validate Preflight ({exc})", file=sys.stderr)
        return 2
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
