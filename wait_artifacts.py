"""Wait for exact same-run transfers without downloading or executing their contents."""
import json
import os
import subprocess
import time


def lines(value):
    items = [s.strip() for s in value.splitlines() if s.strip()]
    if len(items) != len(set(items)):
        raise ValueError("duplicate input")
    return set(items)


def pages(endpoint, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Scurry artifact wait expired")
    raw = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "--paginate", "--slurp", endpoint],
        timeout=min(left, 25))
    return json.loads(raw)


def finished(jobs, producers):
    complete = True
    for name in producers:
        matches = [j for j in jobs if j["name"] == name or j["name"].endswith(" / " + name)]
        if len(matches) > 1:
            raise ValueError("ambiguous producer job")
        if not matches or matches[0]["status"] != "completed":
            complete = False
            continue
        if matches[0]["conclusion"] != "success":
            raise RuntimeError(f"producer {name!r} did not succeed")
    return complete


def wait(env):
    names = lines(env["NAMES"])
    producers = lines(env.get("PRODUCERS", ""))
    retry = int(env["GITHUB_RUN_ATTEMPT"]) > 1
    interval, timeout = int(env["INTERVAL"]), int(env["TIMEOUT"])
    if not names or not 1 <= interval <= 300 or not 1 <= timeout <= 21600:
        raise ValueError("need artifact names and positive bounded interval and timeout")
    run = int(env["GITHUB_RUN_ID"])
    root = f"repos/{env['GITHUB_REPOSITORY']}/actions/runs/{run}"
    start = time.monotonic()
    deadline = start + timeout
    check_jobs_at = start + 30
    failures = 0
    polls = 0
    print(f"Worker ready. Waiting for {len(names)} artifact(s) from run {run}.", flush=True)
    while time.monotonic() < deadline:
        try:
            if producers and (retry or time.monotonic() >= check_jobs_at):
                data = pages(root + "/jobs?filter=latest&per_page=100", deadline)
                if finished([j for page in data for j in page["jobs"] if j["run_id"] == run], producers):
                    producers.clear()
                check_jobs_at = time.monotonic() + 45
            if not retry or not producers:
                data = pages(root + "/artifacts?per_page=100", deadline)
                seen = {}
                for page in data:
                    for item in page["artifacts"]:
                        key = item["name"]
                        if key in names and not item["expired"] and item["workflow_run"]["id"] == run:
                            seen.setdefault(key, set()).add(item["id"])
                if any(len(ids) > 1 for ids in seen.values()):
                    raise ValueError("ambiguous artifact name, use attempt-specific inputs")
                if names <= seen.keys():
                    print(f"All requested artifacts are available after {time.monotonic() - start:.1f}s ({polls + 1} polls).")
                    return
            failures = 0
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            failures += 1
            if failures >= 3:
                raise
        # Long cold builds should not exhaust a shared API allowance.
        polls += 1
        # Keep detection responsive through the first three minutes of a build.
        cap = 12 if time.monotonic() - start < 180 else 45
        pause = interval if polls < 6 else max(interval, min(cap, 2 * polls))
        time.sleep(max(0, min(pause, deadline - time.monotonic())))
    raise TimeoutError("Scurry artifact wait expired")


if __name__ == "__main__":
    wait(os.environ)
