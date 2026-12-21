"""Run disjoint contract shards, including newly discovered tests in core."""
import sys
import unittest
from pathlib import Path


def cases(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from cases(entry)
        else:
            yield entry


def shard(test):
    module = test.id().split(".")[0]
    if module in {"test_native", "test_native_health"}:
        return "admin"
    if module in {"test_wizard", "test_cleanup", "test_work_window"}:
        return "install"
    return "core"


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent))
    if unittest.defaultTestLoader.errors:
        raise SystemExit("\n".join(unittest.defaultTestLoader.errors))
    selected = unittest.TestSuite(t for t in cases(suite) if shard(t) == sys.argv[1])
    if not selected.countTestCases():
        raise SystemExit("Empty test shard")
    raise SystemExit(not unittest.TextTestRunner().run(selected).wasSuccessful())
