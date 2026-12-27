"""Plan independent test shards and verify one successful timing per assigned ID."""

import argparse
import heapq
import json
import math
from pathlib import Path
from statistics import median_low


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)


def read_times(path):
    times = read(path)
    if not isinstance(times, dict):
        raise ValueError(f"{path}: expected an object mapping IDs to seconds")
    for key, value in times.items():
        if type(value) not in (int, float) or value < 0 or not math.isfinite(value):
            raise ValueError(f"{path}: invalid duration for {key!r}")
    return times


def plan(config_path, inventory, workers):
    config = read(config_path)
    if not isinstance(config, dict) or config.keys() - {"strategy", "history", "slots", "exclusive"}:
        raise ValueError("expected a config object with only strategy, history, slots and exclusive")
    slots = config.get("slots", 1)
    if type(slots) is not int or slots < 1:
        raise ValueError("slots must be a positive integer")
    ids = config.get("exclusive", [])
    if not isinstance(ids, list) or not all(isinstance(key, str) for key in ids):
        raise ValueError("exclusive must be an array of test IDs")
    exclusive = set(ids)
    if len(exclusive) != len(ids):
        raise ValueError("duplicate exclusive test ID")
    unknown = exclusive - inventory.keys()
    if unknown:
        raise ValueError(f"unknown exclusive test IDs: {sorted(unknown)}")
    if not 1 <= workers <= len(inventory):
        raise ValueError("worker count must be between one and the number of tests")
    strategy = config.get("strategy", "duration")
    if strategy not in ("count", "duration"):
        raise ValueError("strategy must be count or duration")

    history = {}
    if strategy == "duration" and "history" in config:
        if not isinstance(config["history"], str) or not config["history"]:
            raise ValueError("history must be a file path")
        history = read_times(config_path.parent / config["history"])
    known = [history[key] for key in inventory if key in history and history[key] > 0]
    fallback = median_low(known) if known else 1
    # Balance slot-seconds. Dividing the total by slots gives the estimated
    # parallel time plus the full duration of each worker-exclusive test.
    costs = {key: history.get(key, fallback) * (slots if key in exclusive else 1)
             for key in inventory}

    # Count breaks ties on zero-duration samples, then index makes plans stable.
    queue = [(0, 0, i) for i in range(workers)]
    shards = [[] for _ in queue]
    for key in sorted(costs, key=lambda k: (-costs[k], k)):
        total, count, index = queue[0]
        shards[index].append(key)
        heapq.heapreplace(queue, (total + costs[key], count + 1, index))
    return shards


def verify(inventory, shards, directory):
    if not isinstance(shards, list) or not shards:
        raise ValueError("expected a nonempty list of shards")
    assigned = set()
    for shard in shards:
        if not isinstance(shard, list) or not shard:
            raise ValueError("each shard must be a nonempty list")
        for key in shard:
            if not isinstance(key, str) or key not in inventory or key in assigned:
                raise ValueError(f"unknown or repeated assignment {key!r}")
            assigned.add(key)
    if assigned != inventory.keys():
        raise ValueError(f"plan omitted {len(inventory) - len(assigned)} tests")

    expected = {f"{index}.json" for index in range(len(shards))}
    actual = {path.name for path in directory.iterdir()}
    if actual != expected:
        raise ValueError(f"missing or unexpected result files: {sorted(actual ^ expected)}")
    timings = {}
    for index, shard in enumerate(shards):
        times = read_times(directory / f"{index}.json")
        missing = set(shard) - times.keys()
        extra = times.keys() - set(shard)
        if missing or extra:
            raise ValueError(f"shard {index}: missing {sorted(missing)}, unexpected {sorted(extra)}")
        timings.update(times)
    return timings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("plan")
    create.add_argument("config", type=Path)
    create.add_argument("inventory", type=Path)
    create.add_argument("workers", type=int)
    create.add_argument("output", type=Path)
    check = commands.add_parser("verify")
    check.add_argument("inventory", type=Path)
    check.add_argument("plan", type=Path)
    check.add_argument("results", type=Path)
    check.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        inventory = read(args.inventory)
        if not isinstance(inventory, dict) or not inventory:
            raise ValueError("expected a nonempty inventory object")
        if args.command == "plan":
            output = plan(args.config, inventory, args.workers)
            print(f"Assigned {len(inventory)} tests across {args.workers} workers")
        else:
            output = verify(inventory, read(args.plan), args.results)
            print(f"Verified {len(output)} successful tests")
        args.output.write_text(json.dumps(output, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
