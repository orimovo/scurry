import io
import unittest

from nextest import filters, inventory, priorities, timings


class NextestTests(unittest.TestCase):
    def test_only_active_cases(self):
        suite = {"binary-id": "app::it", "status": "listed", "testcases": {
            "net::fetch": {"ignored": False, "filter-match": {"status": "matches"}},
            "later": {"ignored": True, "filter-match": {"status": "mismatch"}},
            "excluded": {"ignored": False, "filter-match": {"status": "mismatch"}},
        }}
        listing = {"rust-suites": {"app::it": suite}}
        self.assertEqual(inventory(listing), {
            "app::it::net::fetch": {"binary": "app::it", "name": "net::fetch"}
        })
        suite["status"] = "skipped"
        with self.assertRaises(ValueError):
            inventory(listing)

    def test_binary_specific_bounded_filters(self):
        tests = {f"app::it::test{i}": {"binary": "app::it", "name": f"test{i}"}
                 for i in range(65)}
        tests["app::bin/app::a|b"] = {"binary": "app::bin/app", "name": "a|b"}
        args = filters(list(tests), tests)
        self.assertEqual(args.count("-E"), 3)
        self.assertEqual(args[-1], r"binary_id(=app::bin/app) & test(/^(?:a\x{7c}b)$/)")
        with self.assertRaises(ValueError):
            filters(["app::it::test1"] * 2, tests)

    def test_priorities_are_bounded_and_use_exact_filters(self):
        tests = {f"app::it::{name}": {"binary": "app::it", "name": name}
                 for name in ("long", "short'|x", "unknown", "zero")}
        seconds = {"app::it::long": 25, "app::it::short'|x": 0.125,
                   "app::it::zero": 0, "other::shard": 999}
        config = priorities(list(tests), tests, seconds)
        self.assertEqual(config.splitlines(), [
            "[[profile.default.overrides]]",
            "filter = 'binary_id(=app::it) & test(/^(?:long)$/)'",
            "priority = 100",
            "",
            "[[profile.default.overrides]]",
            r"filter = 'binary_id(=app::it) & test(/^(?:short\x{27}\x{7c}x)$/)'",
            "priority = 1",
        ])
        self.assertEqual(priorities(list(tests), tests, {}), "")

    def test_timings_match_exactly_once(self):
        case = '<testcase classname="app::it" name="net::fetch" time="0.25"/>'
        selected = ["app::it::net::fetch"]
        self.assertEqual(timings(io.StringIO(case), selected), {selected[0]: 0.25})
        for broken in ("", case * 2, case.replace("app::it", "other"),
                       case.replace("0.25", "nan"),
                       case.replace("/>", "><skipped/></testcase>"),
                       case.replace("/>", "><failure/></testcase>")):
            with self.subTest(xml=broken), self.assertRaises(ValueError):
                timings(io.StringIO(f"<testsuite>{broken}</testsuite>"), selected)


if __name__ == "__main__":
    unittest.main()
