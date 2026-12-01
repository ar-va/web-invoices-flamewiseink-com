"""Table tests for app/billing.py (billing periods).

Run: python -I -m unittest discover -s tests -p "test_billing.py"
"""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import billing as B  # noqa: E402


def M(y, m, d, repeat="1m"):
    return B.Schedule(date(y, m, d), repeat)


class Monthly(unittest.TestCase):
    def test_15th_to_14th(self):
        s, start = M(2026, 11, 15), date(2026, 11, 15)
        self.assertEqual(B.period_end(s, start), date(2026, 12, 14))
        self.assertEqual(B.next_period_start(s, start), date(2026, 12, 15))
        self.assertEqual(B.period_label(s, start), "Nov 15 – Dec 14, 2026")

    def test_year_rollover_label(self):
        self.assertEqual(B.period_label(M(2026, 11, 15), date(2026, 12, 15)), "Dec 15, 2026 – Jan 14, 2027")

    def test_first_of_month(self):
        s = M(2026, 2, 1)
        self.assertEqual(B.period_end(s, date(2026, 2, 1)), date(2026, 2, 28))
        self.assertEqual(B.schedule_label(s), "the 1st to the end of the month")

    def test_anchor_31_clamps_and_recovers(self):
        s, jan = M(2027, 1, 31), date(2027, 1, 31)
        feb = B.next_period_start(s, jan)
        self.assertEqual(feb, date(2027, 2, 28))
        self.assertEqual(B.next_period_start(s, feb), date(2027, 3, 31))   # back to the 31st
        self.assertEqual(B.period_end(s, jan), date(2027, 2, 27))
        self.assertEqual(B.next_period_start(s, date(2028, 1, 31)), date(2028, 2, 29))  # leap year

    def test_schedule_labels(self):
        self.assertEqual(B.schedule_label(M(2026, 1, 15)), "the 15th to the 14th")
        self.assertEqual(B.schedule_label(M(2026, 1, 22)), "the 22nd to the 21st")
        self.assertEqual(B.schedule_label(M(2026, 1, 12)), "the 12th to the 11th")


class OtherRepeats(unittest.TestCase):
    def test_weekly(self):
        s = M(2026, 10, 1, "1w")                                   # a Thursday
        self.assertEqual([B.nth(s, k) for k in range(4)], [date(2026, 10, 1), date(2026, 10, 8), date(2026, 10, 15), date(2026, 10, 22)])
        self.assertEqual(B.period_label(s, date(2026, 10, 29)), "Oct 29 – Nov 4, 2026")
        self.assertEqual(B.schedule_label(s), "Thursday to Wednesday")

    def test_labels(self):
        self.assertEqual(B.schedule_label(M(2026, 10, 1, "2w")), "from a Thursday")
        self.assertEqual(B.schedule_label(M(2026, 10, 1, "3m")), "from Oct 1")
        self.assertEqual([B.repeat_label(k) for k in ("1w", "1m", None, "odd")], ["Every week", "Every month", "Every month", "Every month"])

    def test_longer_ones(self):
        self.assertEqual(B.period_label(M(2026, 10, 1, "2w"), date(2026, 10, 15)), "Oct 15 – Oct 28, 2026")
        self.assertEqual(B.period_label(M(2026, 10, 1, "4w"), date(2026, 10, 1)), "Oct 1 – Oct 28, 2026")
        self.assertEqual(B.period_label(M(2026, 11, 30, "3m"), date(2026, 11, 30)), "Nov 30, 2026 – Feb 27, 2027")
        self.assertEqual(B.nth(M(2028, 2, 29, "1y"), 1), date(2029, 2, 28))
        self.assertEqual(B.nth(M(2028, 2, 29, "1y"), 4), date(2032, 2, 29))

    def test_periods_follow_each_other_without_gaps(self):
        for repeat in B.REPEATS:
            for d in (1, 15, 28, 29, 30, 31):
                s, cur = M(2027, 1, d, repeat), date(2027, 1, d)
                for k in range(30):
                    self.assertEqual(B.nth(s, k), cur, (repeat, d, k))
                    self.assertEqual(B.period_end(s, cur) + timedelta(days=1), B.next_period_start(s, cur))
                    for day in (cur, B.period_end(s, cur)):
                        self.assertEqual(B.index_of(s, day), k, (repeat, d, k, day))
                    cur = B.next_period_start(s, cur)
                self.assertEqual(B.index_of(s, s.start - timedelta(days=1)), -1)


class FirstPeriod(unittest.TestCase):
    def test_future_or_today_start_is_first_period(self):
        today = date(2026, 11, 19)
        for past in (False, True):
            self.assertEqual(B.first_period_start(M(2026, 12, 15), today, past), date(2026, 12, 15))
            self.assertEqual(B.first_period_start(M(2026, 11, 19), today, past), today)

    def test_past_start_skips_what_went_by(self):
        today = date(2026, 11, 19)
        # started months ago on the 15th: begin with Nov 15 (contains today)
        self.assertEqual(B.first_period_start(M(2026, 6, 15), today), date(2026, 11, 15))
        # started on the 25th: Nov 25 is after today, so Oct 25 - Nov 24 contains today
        self.assertEqual(B.first_period_start(M(2026, 3, 25), today), date(2026, 10, 25))
        # started 4 days ago: that's the current period
        self.assertEqual(B.first_period_start(M(2026, 11, 15), today), date(2026, 11, 15))
        # January edge: previous month is December
        self.assertEqual(B.first_period_start(M(2025, 5, 20), date(2027, 1, 5)), date(2026, 12, 20))
        self.assertEqual(B.first_period_start(M(2026, 10, 1, "1w"), today), date(2026, 11, 19))
        self.assertEqual(B.first_period_start(M(2026, 10, 2, "1w"), today), date(2026, 11, 13))

    def test_past_start_bills_every_period(self):
        s, today = M(2026, 10, 1, "1w"), date(2026, 12, 1)
        first = B.first_period_start(s, today, past=True)
        due = B.due_period_starts(s, first, today, None)
        self.assertEqual((first, len(due), due[-1]), (date(2026, 10, 1), 9, date(2026, 11, 26)))
        self.assertEqual(len(B.due_period_starts(s, first, today, date(2026, 10, 31))), 5)             # October only


class DuePeriods(unittest.TestCase):
    def test_nothing_due_before_start(self):
        self.assertEqual(B.due_period_starts(M(2026, 12, 15), date(2026, 12, 15), date(2026, 11, 19), None), [])

    def test_due_on_start_day(self):
        self.assertEqual(B.due_period_starts(M(2026, 11, 15), date(2026, 11, 15), date(2026, 11, 15), None), [date(2026, 11, 15)])

    def test_catch_up_after_downtime(self):
        self.assertEqual(B.due_period_starts(M(2026, 10, 15), date(2026, 10, 15), date(2026, 11, 20), None),
                         [date(2026, 10, 15), date(2026, 11, 15)])

    def test_stop_after(self):
        self.assertEqual(B.due_period_starts(M(2026, 10, 15), date(2026, 10, 15), date(2027, 1, 20), date(2026, 11, 30)),
                         [date(2026, 10, 15), date(2026, 11, 15)])


if __name__ == "__main__":
    unittest.main()
