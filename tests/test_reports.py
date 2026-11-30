"""Table tests for app/reports.py.

Run: python -I -m unittest discover -s tests -p "test_reports.py"
"""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import reports as R  # noqa: E402

D = date


class Periods(unittest.TestCase):
    def test_named(self):
        t = D(2026, 11, 30)
        for name, want in (("this_month", (D(2026, 11, 1), D(2026, 11, 30))), ("last_month", (D(2026, 10, 1), D(2026, 10, 31))),
                           ("this_quarter", (D(2026, 10, 1), D(2026, 12, 31))), ("last_quarter", (D(2026, 7, 1), D(2026, 9, 30))),
                           ("this_year", (D(2026, 1, 1), D(2026, 12, 31))), ("last_year", (D(2025, 1, 1), D(2025, 12, 31)))):
            self.assertEqual(R.period(name, t), want, name)

    def test_around_new_year_and_leap_day(self):
        self.assertEqual(R.period("last_month", D(2027, 1, 15)), (D(2026, 12, 1), D(2026, 12, 31)))
        self.assertEqual(R.period("last_quarter", D(2027, 2, 1)), (D(2026, 10, 1), D(2026, 12, 31)))
        self.assertEqual(R.period("this_month", D(2028, 2, 29))[1], D(2028, 2, 29))

    def test_every_day_is_in_this_month_quarter_and_year(self):
        d = D(2027, 1, 1)
        for _ in range(800):
            for n in ("this_month", "this_quarter", "this_year"):
                a, b = R.period(n, d)
                self.assertTrue(a <= d <= b)
            self.assertEqual(R.period("last_quarter", d)[1] + timedelta(days=1), R.period("this_quarter", d)[0])
            d += timedelta(days=1)

    def test_chosen(self):
        t = D(2026, 11, 30)
        self.assertEqual(R.chosen({}, t)[0], "this_month")
        self.assertEqual(R.chosen({"period": "nope"}, t)[0], "this_month")
        self.assertEqual(R.chosen({"from": "2026-01-05", "to": "2026-02-01"}, t), ("custom", D(2026, 1, 5), D(2026, 2, 1), ""))
        self.assertEqual(R.chosen({"period": "last_year", "from": "2026-01-05", "to": "2026-02-01"}, t)[0], "last_year")
        self.assertIn("after", R.chosen({"from": "2026-02-01", "to": "2026-01-05"}, t)[3])
        for bad in ({"from": "x", "to": "y"}, {"from": "2026-01-01"}):
            self.assertIn("both", R.chosen(bad, t)[3])

    def test_ages(self):
        t = D(2026, 11, 30)
        self.assertEqual([R.age_group(t - timedelta(days=n), t) for n in (-5, 0, 1, 30, 31, 60, 61, 90, 91, 900)],
                         [0, 0, 1, 1, 2, 2, 3, 3, 4, 4])
        self.assertEqual(len(R.AGES), 5)

    def test_months(self):
        self.assertEqual(R.months_between(D(2026, 11, 15), D(2027, 1, 2)), [D(2026, 11, 1), D(2026, 12, 1), D(2027, 1, 1)])


if __name__ == "__main__":
    unittest.main()
