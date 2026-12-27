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
    for name in producers:
        matches = [j for j in jobs if j["name"] == name or j["name"].endswith(" / " + name)]
        if len(matches) > 1:
            raise ValueError("ambiguous producer job")
        if not matches or matches[0]["status"] != "completed":
            return False
        if matches[0]["conclusion"] != "success":
            raise RuntimeError("producer did not succeed")
    return True


def wait(env):
    names = lines(env["NAMES"])
    producers = lines(env.get("PRODUCERS", "")) if int(env["GITHUB_RUN_ATTEMPT"]) > 1 else set()
    interval, timeout = int(env["INTERVAL"]), int(env["TIMEOUT"])
    if not names or not 1 <= interval <= 300 or not 1 <= timeout <= 21600:
        raise ValueError("need artifact names and positive bounded interval and timeout")
    run = int(env["GITHUB_RUN_ID"])
    root = f"repos/{env['GITHUB_REPOSITORY']}/actions/runs/{run}"
    deadline = time.monotonic() + timeout
    failures = 0
    print(f"Worker ready. Waiting for {len(names)} artifact(s) from run {run}.", flush=True)
    while time.monotonic() < deadline:
        try:
            if producers:
                data = pages(root + "/jobs?filter=latest&per_page=100", deadline)
                if finished([j for page in data for j in page["jobs"] if j["run_id"] == run], producers):
                    producers.clear()
            if not producers:
                data = pages(root + "/artifacts?per_page=100", deadline)
                seen = {a["name"] for page in data for a in page["artifacts"]
                        if not a["expired"] and a["workflow_run"]["id"] == run}
                if names <= seen:
                    print("All requested artifacts are available.")
                    return
            failures = 0
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            failures += 1
            if failures >= 3:
                raise
        time.sleep(max(0, min(interval, deadline - time.monotonic())))
    raise TimeoutError("Scurry artifact wait expired")


if __name__ == "__main__":
    wait(os.environ)
