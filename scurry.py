"""Shared configuration and run-scoped handoff for the Scurry action."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

import gh_read
import history as timing_history
import schedule
import required
from wait_artifacts import PollSchedule, check_producers, lines


def check_history_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value):
        raise ValueError("history-key must be a stable suite identifier")


def check_history_platform(value):
    if value not in ("macOS-ARM64", "macOS-X64", "Linux-ARM64", "Linux-X64"):
        raise ValueError("history-platform must name a Linux or macOS worker platform")


def config(inline, filename, history_key="", history_platform=""):
    if bool(inline.strip()) == bool(filename):
        raise ValueError("provide either config or config-file")
    source = Path(filename).read_text() if filename else inline
    try:
        data = json.loads(source, object_pairs_hook=schedule.unique_object)
    except json.JSONDecodeError:
        # Psych is part of Ruby on standard GitHub Ubuntu runners.
        loader = """
require 'yaml'
require 'json'
src = STDIN.read
root = YAML.parse(src).root
abort 'expected a mapping' unless root.is_a?(Psych::Nodes::Mapping)
keys = root.children.each_slice(2).map { |key, _| key.value }
abort 'duplicate configuration key' unless keys.uniq == keys
puts JSON.generate(YAML.safe_load(src))
"""
        data = json.loads(subprocess.check_output(["ruby", "-e", loader], input=source, text=True))
    allowed = {"build", "prepare", "strategy", "history", "workers", "adapter", "execute", "discover",
               "exclusive", "slots", "prioritize", "history-key", "history-platform", "statistic", "window",
               "required", "build-needs-inputs"}
    if not isinstance(data, dict) or data.keys() - allowed:
        raise ValueError(f"expected a mapping with keys from {sorted(allowed)}")
    for key, value in data.items():
        if key == "required":
            if not isinstance(value, dict) or not all(isinstance(cmd, str) and cmd.strip() for cmd in value.values()):
                raise ValueError("required must map names to shell commands")
            required.validate_names(list(value))
        elif key == "build-needs-inputs":
            if type(value) is not bool:
                raise ValueError("build-needs-inputs must be boolean")
        elif key == "history-key":
            check_history_key(value)
        elif key == "history-platform":
            check_history_platform(value)
        elif key == "statistic":
            if value not in ("mean", "median"):
                raise ValueError("statistic must be mean or median")
        elif key == "window":
            if type(value) is not int or not 1 <= value <= 30:
                raise ValueError("window must be between 1 and 30")
        elif key == "exclusive":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError("exclusive requires a list of test IDs")
        elif key == "prioritize":
            if type(value) is not bool:
                raise ValueError("prioritize must be boolean")
        elif key == "slots":
            if type(value) is not int or value < 1:
                raise ValueError("slots must be a positive integer")
        elif key == "workers":
            if type(value) is not int or not 1 <= value <= 256:
                raise ValueError("workers must be an integer between 1 and 256")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(f"invalid {key}")
    if history_key != "":
        check_history_key(history_key)
        if "history" in data:
            raise ValueError("a history-key override cannot use a static history file")
        data["history-key"] = history_key
    if history_platform != "":
        check_history_platform(history_platform)
        data["history-platform"] = history_platform
    if "history-platform" in data and "history-key" not in data:
        raise ValueError("history-platform requires a history-key")
    if data.get("strategy", "duration") not in ("duration", "count"):
        raise ValueError("unknown strategy")
    if data.get("adapter", "nextest") not in ("nextest", "command"):
        raise ValueError("unknown adapter")
    if data.get("adapter") == "command" and not {"discover", "execute"} <= data.keys():
        raise ValueError("command adapter requires discover and execute")
    return data


def wait(name, timeout, interval):
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}/artifacts"
    start = time.monotonic()
    cadence = PollSchedule(os.environ, start, interval)
    deadline = start + timeout
    errors = 0
    said = "nothing yet"
    producers = lines(os.environ.get("PRODUCERS", ""))
    check_jobs_at = start + 30
    while (remaining := deadline - time.monotonic()) > 0:
        after = 0
        try:
            data = gh_read.page(endpoint + "?name=" + name, min(gh_read.CALL, remaining))
            for artifact in data["artifacts"]:
                if artifact["name"] == name and not artifact["expired"]:
                    return
            said = "not listed yet"
            if producers and time.monotonic() >= check_jobs_at:
                check_producers(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"], producers, deadline)
                check_jobs_at = time.monotonic() + 45
            errors = 0
        except gh_read.Transient as error:
            if time.monotonic() >= deadline and said != "nothing yet":
                break  # A request cut short by the limit says nothing new.
            errors += 1
            after, said = error.after, str(error)
            print(f"GitHub read failed ({errors}/{gh_read.ATTEMPTS}): {said}", flush=True)
            if errors >= gh_read.ATTEMPTS:
                break
        except TimeoutError:
            break
        now = time.monotonic()
        pause = cadence.pause(now, errors)
        if errors:
            pause = max(pause, gh_read.delay(errors, after))
        time.sleep(min(pause, max(0, deadline - now)))
    raise TimeoutError(f"Producer did not publish {name} before deadline. GitHub last said: {said}")


def fetch_artifacts(op, root):
    """Download the run's bundle, or every worker result, for this attempt."""
    repo, run = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    name = (root / "name").read_text()
    deadline = time.monotonic() + 1200
    if op == "bundle":
        items = gh_read.find(repo, run, [name], deadline)
        target = root / "bundle"
    else:
        workers = schedule.read(root / "config.json")["workers"]
        prefix = name + "-result-"
        items = gh_read.find(repo, run, [prefix + str(i) for i in range(workers)], deadline, prefix=prefix)
        target = root / "results"
    for item in items.values():
        gh_read.download(repo, item, target, deadline)
    print(f"Verified and extracted {len(items)} artifact(s)")


def shell(script):
    subprocess.run(["bash", "-euo", "pipefail", "-c", script], check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["setup", "build", "plan", "wait", "bundle", "results", "run", "verify"])
    op = parser.parse_args().operation
    root = Path(os.environ["RUNNER_TEMP"]) / "scurry"
    if op == "setup" and root.exists():
        raise ValueError("Use one Scurry role per job to prevent reuse of stale files")
    root.mkdir(exist_ok=True)
    bundle = root / "bundle"
    bundle.mkdir(exist_ok=True)
    archive = bundle / "tests.tar.zst"
    inventory = bundle / "inventory.json"
    plan = bundle / "plan.json"
    if op == "wait":
        print("Worker ready", time.time(), flush=True)
        wait((root / "name").read_text(), int(os.environ["TIMEOUT"]), int(os.environ["INTERVAL"]))
        print("Bundle available", time.time())
        return
    if op in ("bundle", "results"):
        fetch_artifacts(op, root)
        return
    if op == "setup":
        cfg = config(os.environ["INLINE"], os.environ["FILE"], os.environ.get("HISTORY_KEY", ""),
                     os.environ.get("HISTORY_PLATFORM", ""))
        group = os.environ["GROUP"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", group):
            raise ValueError("invalid group")
        name = f"scurry-{group}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        (root / "name").write_text(name)
        role = os.environ["ROLE"]
        cfg["requires"] = list(cfg.get("required", {}))
        if role == "required":
            requested = os.environ["REQUIRED_NAME"]
            if requested not in cfg["requires"]:
                raise ValueError("required job is absent from config")
            name += "-required-" + requested
        if role in ("producer", "matrix") and "build" not in cfg:
            raise ValueError("producer requires a build command")
        workers = int(os.environ["WORKERS"] or cfg.get("workers", 1))
        index = int(os.environ["INDEX"])
        if role not in ("producer", "worker", "verify", "matrix", "required") or not 0 <= index < workers <= 256:
            raise ValueError("invalid role, worker count or index")
        if int(os.environ["INTERVAL"]) < 2 or not 1 <= int(os.environ["TIMEOUT"]) <= 3600:
            raise ValueError("invalid poll interval or timeout")
        cfg.update(workers=workers, index=index)
        (root / "config.json").write_text(json.dumps(cfg))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"name={name}\nindex={index}", file=output)
            print(f"required={json.dumps(cfg['requires'])}", file=output)
            needs_inputs = role == "worker" or (role == "producer" and cfg.get("build-needs-inputs"))
            print(f"fetch={int(bool(needs_inputs and cfg['requires']))}", file=output)
            print(f"history={cfg.get('history-key', '')}", file=output)
            print(f"matrix={json.dumps(list(range(workers)))}", file=output)
        if role == "required":
            directory = root / "output"
            directory.mkdir()
            os.environ["SCURRY_OUTPUT"] = str(directory)
            shell(cfg["required"][requested])
            required.publish(root, requested)
        if role in ("producer", "worker") and "prepare" in cfg:
            shell(cfg["prepare"])
        if "history-platform" in cfg and role in ("producer", "verify"):
            # Cache versions include the literal path. Runner temp directories differ
            # across platforms. Reserve one relative name solely during the transfer.
            if os.environ["RUNNER_OS"] not in ("Linux", "macOS"):
                raise ValueError("history-platform needs Linux or macOS for timing cache transfers")
            if os.path.lexists(".scurry-history.json"):
                raise ValueError(".scurry-history.json is reserved for history-platform")
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"history-platform={cfg['history-platform']}", file=output)
                print("history-file=.scurry-history.json", file=output)
        return
    if op in ("run", "verify") and (bundle / "producer-failed.txt").exists():
        raise SystemExit("Producer failed before publishing tests. See the producer log.")
    cfg = schedule.read(root / "config.json")
    index = cfg["index"]
    result = root / f"{index}.json"
    os.environ.update(SCURRY_INPUTS=str(root / "inputs"), SCURRY_ARCHIVE=str(archive), SCURRY_INVENTORY=str(inventory),
                      SCURRY_PLAN=str(plan), SCURRY_INDEX=str(index), SCURRY_RESULT=str(result))
    adapter = ["python3", str(Path(__file__).with_name("nextest.py"))]
    if op == "build":
        shell(cfg["build"])
    elif op == "plan":
        if cfg.get("adapter") == "command":
            shell(cfg["discover"])
        else:
            subprocess.run([*adapter, "discover", archive, inventory], check=True)
        settings = {k: cfg[k] for k in ("strategy", "history", "slots", "exclusive") if k in cfg}
        if "history-key" in cfg:
            settings["history"] = str(timing_history.predict(root, cfg))
        elif "history" in settings:
            settings["history"] = str(Path(settings["history"]).resolve())
        options = root / "schedule.json"
        options.write_text(json.dumps(settings))
        tests = schedule.read(inventory)
        if not isinstance(tests, dict) or not tests:
            raise ValueError("expected a nonempty inventory object")
        shards = schedule.plan(options, tests, cfg["workers"])
        if "history" in settings:
            history = schedule.read_times(Path(settings["history"]))
            matches = tests.keys() & history.keys()
            if cfg.get("prioritize", True) and cfg.get("strategy", "duration") == "duration":
                durations = {key: history[key] for key in sorted(matches)}
                (bundle / "priority.json").write_text(json.dumps(durations))
            print(f"Matched historical durations for {len(matches)}/{len(tests)} tests")
        plan.write_text(json.dumps(shards))
        print(f"Planned {len(tests)} tests across {len(shards)} workers")
    elif op == "run":
        if cfg.get("adapter") == "command":
            shell(cfg["execute"])
        else:
            subprocess.run([*adapter, "run", archive, plan, str(index), result], check=True)
    else:
        times = schedule.verify(schedule.read(inventory), schedule.read(plan), root / "results")
        if "history-key" in cfg:
            timing_history.learn(root, cfg, times)
        (root / "timings.json").write_text(json.dumps(times, sort_keys=True))
        message = f"Verified {len(times)} successful tests in {len(schedule.read(plan))} shards"
        print(message)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(message, file=out)


if __name__ == "__main__":
    main()
