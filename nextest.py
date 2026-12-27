"""Run exact shards from a trusted cargo-nextest archive (default JUnit profile)."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

from schedule import read_times


def inventory(listing):
    tests = {}
    for suite in listing["rust-suites"].values():
        if suite["status"] != "listed":
            raise ValueError(f"Cannot enumerate {suite['binary-id']}")
        binary = suite["binary-id"]
        for name, case in suite["testcases"].items():
            if case["filter-match"]["status"] != "matches" or case["ignored"]:
                continue
            key = f"{binary}::{name}"
            if key in tests:
                raise ValueError(f"Ambiguous test ID: {key}")
            tests[key] = {"binary": binary, "name": name}
    if not tests:
        raise ValueError("No active tests in archive")
    return tests


def filters(selected, tests):
    if not selected or len(selected) != len(set(selected)):
        raise ValueError("Shard must be nonempty and contain unique IDs")
    groups = defaultdict(list)
    for key in selected:
        binary, name = tests[key]["binary"], tests[key]["name"]
        if not re.fullmatch(r"[\w.:/-]+", binary) or key != f"{binary}::{name}":
            raise ValueError(f"Invalid inventory entry: {key}")
        # Rust regex scalar escapes keep punctuation out of the filter syntax.
        groups[binary].append(re.sub(r"[^\w:]", lambda m: "\\x{%x}" % ord(m[0]), name))

    # Repeated -E expressions form a union. Bound regex size and individual argv
    # entries while keeping one nextest process for all binaries in this shard.
    args = []
    for binary, names in groups.items():
        for i in range(0, len(names), 64):
            pattern = "|".join(names[i:i + 64])
            args.extend(["-E", f"binary_id(={binary}) & test(/^(?:{pattern})$/)"])
    return args


def priorities(selected, tests, seconds):
    """Map predicted runtimes onto nextest's 100 positive priority levels."""
    longest = max(seconds.get(key, 0) for key in selected)
    levels = defaultdict(list)
    for key in selected:
        duration = seconds.get(key, 0)
        if duration:
            levels[math.ceil(100 * (duration / longest))].append(key)

    # Reuse the exact selection predicates. Literal TOML strings preserve Rust
    # regex escapes, including escaped single quotes in unusual test names.
    lines = []
    for level, keys in levels.items():
        for expression in filters(keys, tests)[1::2]:
            lines.extend(["[[profile.default.overrides]]", f"filter = '{expression}'",
                          f"priority = {level}", ""])
    return "\n".join(lines)


def timings(report, selected):
    results = {}
    for case in ET.parse(report).iter("testcase"):
        key = f"{case.attrib['classname']}::{case.attrib['name']}"
        if key in results or any(case.find(tag) is not None for tag in ("failure", "error", "skipped")):
            raise ValueError(f"Duplicate or unsuccessful test: {key}")
        seconds = float(case.attrib["time"])
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"Invalid duration for {key}")
        results[key] = seconds
    missing = set(selected) - results.keys()
    extra = results.keys() - set(selected)
    if missing or extra:
        raise ValueError(f"Missing: {sorted(missing)[:5]}, unexpected: {sorted(extra)[:5]}")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover")
    run = commands.add_parser("run")
    for command in (discover, run):
        command.add_argument("archive")
    run.add_argument("plan", type=Path, help="JSON array of shards beside inventory.json")
    run.add_argument("index", type=int)
    for command in (discover, run):
        command.add_argument("output", type=Path)
    args = parser.parse_args()
    base = ["cargo", "nextest"]
    archive = ["--archive-file", args.archive]
    if args.command == "discover":
        raw = subprocess.check_output([*base, "list", *archive, "--message-format", "json"])
        data = inventory(json.loads(raw))
    else:
        plan = json.loads(args.plan.read_text())
        if not 0 <= args.index < len(plan):
            parser.error("invalid zero-based shard index")
        selected = plan[args.index]
        tests = json.loads(args.plan.with_name("inventory.json").read_text())
        report = Path("target/nextest/default/junit.xml")
        report.unlink(missing_ok=True)
        command = [*base, "run", *archive, "--extract-to", ".", "--extract-overwrite",
                   "--no-fail-fast", *filters(selected, tests)]
        history = args.plan.with_name("priority.json")
        with TemporaryDirectory() as temp:
            if history.is_file():
                config = Path(temp).resolve() / "priority.toml"
                config.write_text(priorities(selected, tests, read_times(history)), encoding="utf-8")
                # Tool config is a lower-priority layer than the project's own config.
                command.extend(["--tool-config-file", f"scurry:{config}"])
            subprocess.run(command, check=True)
        data = timings(report, selected)
    args.output.write_text(json.dumps(data, sort_keys=True) + "\n")
    print(f"{args.command}: {len(data)} tests")


if __name__ == "__main__":
    main()
