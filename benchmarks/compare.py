"""Compare complete GitHub Actions runs in one repository. No project checkout required."""
import argparse
from datetime import datetime
import json
import re
import subprocess


def seconds(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def measure(jobs, gate=None):
    if not jobs or any(job["conclusion"] not in ("success", "skipped") for job in jobs):
        raise ValueError("need a complete, successful run")
    active = [job for job in jobs if job["conclusion"] == "success"]
    if not active or (gate and not any(job["name"] == gate for job in active)):
        raise ValueError("required job did not pass")
    spans = [(seconds(j["started_at"]), seconds(j["completed_at"])) for j in active]
    if any(end < start for start, end in spans):
        raise ValueError("invalid job timestamps")
    first = min(start for start, _ in spans)
    last = max(end for _, end in spans)
    return {"elapsed_seconds": int(last - first),
            "runner_minutes": round(sum(end - start for start, end in spans) / 60, 1),
            "passed": len(active), "skipped": len(jobs) - len(active)}


def fetch(repo, run, gate):
    def api(path):
        return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", path]))

    path = f"repos/{repo}/actions/runs/{run}"
    info, = api(path)
    if info["conclusion"] != "success" or info["run_attempt"] != 1:
        raise ValueError("use successful first attempts to avoid partial reruns")
    pages = api(path + "/attempts/1/jobs?per_page=100")
    jobs = [job for page in pages for job in page["jobs"]]
    if len(jobs) != pages[0]["total_count"] or len({j["id"] for j in jobs}) != len(jobs):
        raise ValueError("job list incomplete or duplicated")
    return {"url": info["html_url"], "revision": info["head_sha"],
            "workflow": info["path"], "event": info["event"], **measure(jobs, gate)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("original", type=int)
    parser.add_argument("candidate", type=int)
    parser.add_argument("--gate", help="exact name of a required job")
    args = parser.parse_args()
    if not re.fullmatch(r"[\w-]+/[\w.-]+", args.repository) or args.original == args.candidate:
        parser.error("expected owner/repository and two distinct run IDs")
    a, b = [fetch(args.repository, run, args.gate) for run in (args.original, args.candidate)]
    if (a["workflow"], a["event"]) != (b["workflow"], b["event"]):
        parser.error("different workflow paths or events")
    print(json.dumps({"original": a, "candidate": b,
                      "seconds_saved": a["elapsed_seconds"] - b["elapsed_seconds"],
                      "extra_runner_minutes": round(b["runner_minutes"] - a["runner_minutes"], 1)},
                     indent=2))


if __name__ == "__main__":
    main()
