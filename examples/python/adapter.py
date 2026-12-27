"""Assign individual unittest cases and time successful executions."""
import json
import os
from pathlib import Path
import sys
import time
import unittest


def cases(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from cases(entry)
        else:
            yield entry.id()


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.times = {}

    def startTest(self, test):
        self.start = time.perf_counter()
        super().startTest(test)

    def addSuccess(self, test):
        self.times[test.id()] = time.perf_counter() - self.start
        super().addSuccess(test)


if __name__ == "__main__":
    tests = Path(__file__).resolve().parent / "tests"
    loader = unittest.TestLoader()
    if sys.argv[1] == "list":
        names = list(cases(loader.discover(str(tests))))
        if loader.errors or len(names) != len(set(names)):
            raise SystemExit(loader.errors or "Duplicate test IDs")
        print(json.dumps({name: {} for name in names}))
    else:
        sys.path.insert(0, str(tests))
        plan = json.loads(Path(os.environ["SCURRY_PLAN"]).read_text())
        selected = plan[int(os.environ["SCURRY_INDEX"])]
        suite = loader.loadTestsFromNames(selected)
        result = unittest.TextTestRunner(resultclass=TimedResult, verbosity=2).run(suite)
        if not result.wasSuccessful() or set(selected) != result.times.keys():
            raise SystemExit("Missing or unsuccessful assigned tests")
        Path(os.environ["SCURRY_RESULT"]).write_text(json.dumps(result.times))
