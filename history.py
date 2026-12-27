"""Bounded, verified timing samples, oldest first. No executable cache content."""
import json
import math
from statistics import median, fmean

import schedule


def samples(path):
    data = schedule.read(path)
    if not isinstance(data, dict):
        raise ValueError("expected timing history by test ID")
    for key, values in data.items():
        if not isinstance(values, list) or not 1 <= len(values) <= 30:
            raise ValueError(f"invalid sample count for {key}")
        if any(type(t) not in (int, float) or not math.isfinite(t) or t < 0 for t in values):
            raise ValueError(f"invalid duration for {key}")
    return data


def predict(root, cfg):
    path = root / "history.json"
    history = {}
    if path.is_file():
        try:
            history = samples(path)
        except (OSError, ValueError, OverflowError):
            print("Ignoring invalid timing cache")
    if "history" in cfg:
        from pathlib import Path
        for key, value in schedule.read_times(Path(cfg["history"])).items():
            history.setdefault(key, [value])
    size = cfg.get("window", 5)
    history = {key: values[-size:] for key, values in history.items()}
    statistic = {"mean": fmean, "median": median}[cfg.get("statistic", "median")]
    print(f"Scheduling from {sum(map(len, history.values()))} samples for {len(history)} tests")
    (root / "bundle" / "samples.json").write_text(json.dumps(history, sort_keys=True))
    estimate = root / "estimates.json"
    estimate.write_text(json.dumps({key: statistic(values) for key, values in history.items()}))
    return estimate


def learn(root, cfg, timings):
    previous = samples(root / "bundle" / "samples.json")
    window = cfg.get("window", 5)
    updated = {key: (previous.get(key, []) + [duration])[-window:]
               for key, duration in timings.items()}
    (root / "history.json").write_text(json.dumps(updated, sort_keys=True))
