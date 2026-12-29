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


class PollSchedule:
    """Fit early lookups inside the first interval without advancing backoff."""

    def __init__(self, env, start, interval):
        self.start = start
        self.interval = interval
        self.regular = 0
        fast = env.get("FAST_START", "false").lower() == "true" and interval >= 30
        self.initial = [10, 20, interval] if fast else []

    def pause(self, now, failed, *, backoff=False):
        # Skip ticks already spent on API calls. After a failure, wait for the
        # normal check rather than spending another early probe on a retry.
        while len(self.initial) > 1:
            left = self.start + self.initial.pop(0) - now
            if left > 0 and not failed:
                return left
        self.regular += 1
        if self.initial:
            return max(0, self.start + self.initial.pop() - now)
        if backoff and self.regular >= 6:
            # Long cold builds should not exhaust a shared API allowance.
            cap = 12 if now - self.start < 180 else 45
            return max(self.interval, min(cap, 2 * self.regular))
        return self.interval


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
    schedule = PollSchedule(env, start, interval)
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
        polls += 1
        now = time.monotonic()
        pause = schedule.pause(now, failures, backoff=True)
        time.sleep(max(0, min(pause, deadline - now)))
    raise TimeoutError("Scurry artifact wait expired")


if __name__ == "__main__":
    wait(os.environ)
