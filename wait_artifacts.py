"""Wait for exact same-run transfers without downloading or executing their contents."""
import os
from pathlib import Path
import sys
import time

# Isolated mode leaves the action's own directory off the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_read
from gh_read import pages


def lines(value):
    items = [s.strip() for s in value.splitlines() if s.strip()]
    if len(items) != len(set(items)):
        raise ValueError("duplicate input")
    return set(items)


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
            raise RuntimeError(f"producer {name!r} did not succeed: {matches[0]['conclusion']}")
    return complete


def check_producers(repo, run, producers, deadline):
    """Raise once a named job of this run has ended without success."""
    data = pages(f"repos/{repo}/actions/runs/{run}/jobs?filter=latest&per_page=100", deadline)
    finished([j for page in data for j in page["jobs"] if j["run_id"] == int(run)], producers)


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
    missing, waiting, said = set(names), "", "nothing yet"
    print(f"Worker ready. Waiting for {len(names)} artifact(s) from run {run}.", flush=True)
    while time.monotonic() < deadline:
        after = 0
        try:
            if producers and (retry or time.monotonic() >= check_jobs_at):
                data = pages(root + "/jobs?filter=latest&per_page=100", deadline)
                jobs = [j for page in data for j in page["jobs"] if j["run_id"] == run]
                if finished(jobs, producers):
                    producers.clear()
                waiting = "; ".join(f"{j['name']}: {j['status']}" for j in jobs
                                    if any(j["name"] == n or j["name"].endswith(" / " + n) for n in producers))
                said = f"producers not finished ({waiting or 'no matching job listed'})"
                check_jobs_at = time.monotonic() + 45
            if not retry or not producers:
                seen = gh_read.live(pages(root + "/artifacts?per_page=100", deadline), run, names.__contains__)
                missing = names - seen.keys()
                if not missing:
                    print(f"All requested artifacts are available after {time.monotonic() - start:.1f}s ({polls + 1} polls).")
                    return
                said = "not listed: " + ", ".join(sorted(missing))
                if waiting:
                    said += f"; producers: {waiting}"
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
        polls += 1
        now = time.monotonic()
        pause = schedule.pause(now, failures, backoff=True)
        if failures:
            pause = max(pause, gh_read.delay(failures, after))
        time.sleep(max(0, min(pause, deadline - now)))
    raise TimeoutError(f"Scurry artifact wait expired (limit {timeout}s). "
                       f"Awaited: {', '.join(sorted(missing))}. GitHub last said: {said}")


if __name__ == "__main__":
    wait(os.environ)
