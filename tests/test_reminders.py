"""Table tests for app/reminders.py (Reminder emails).

Run: python -I -m unittest discover -s tests -p "test_reminders.py"
"""
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import reminders as R  # noqa: E402

DUE = date(2026, 12, 14)
SENT = date(2026, 11, 30)


def on(day, offsets=R.DEFAULT, sent=SENT, done=()):
    return R.due_now(DUE, offsets, sent, done, date.fromisoformat(day))


class Schedule(unittest.TestCase):
    def test_each_on_its_day(self):
        self.assertEqual([on(d) for d in ("2026-12-10", "2026-12-11", "2026-12-14", "2026-12-21")], [None, -3, 0, 7])

    def test_once_only(self):
        self.assertIsNone(on("2026-12-11", done=(-3,)))
        self.assertIsNone(on("2026-12-12", done=(-3,)))

    def test_missed_days_are_caught_up_briefly(self):
        self.assertEqual(on("2026-12-13"), -3)
        self.assertEqual(on("2026-12-16", done=(-3,)), 0)
        self.assertIsNone(on("2026-12-17", done=(-3,)))

    def test_turning_it_on_never_emails_about_old_invoices(self):
        self.assertIsNone(on("2027-03-01"))
        self.assertIsNone(on("2026-12-24"))

    def test_only_the_newest_of_several(self):
        self.assertEqual(on("2026-12-14", offsets=(-2, -1, 0)), 0)
        self.assertIsNone(on("2026-12-14", offsets=(-2, -1, 0), done=(0,)))
        self.assertIsNone(on("2026-12-14", offsets=(-1,), done=(0,)))      # an older one after a later one went out

    def test_not_on_or_before_the_day_it_was_sent(self):
        self.assertIsNone(on("2026-12-11", sent=date(2026, 12, 11)))
        self.assertIsNone(on("2026-12-12", sent=date(2026, 12, 12)))       # its -3 day passed before it was sent
        self.assertEqual(on("2026-12-14", sent=date(2026, 12, 12)), 0)
        self.assertEqual(R.schedule(DUE, (-3, 0), date(2026, 12, 12)),
                         [(-3, date(2026, 12, 11), False), (0, DUE, True)])

    def test_none(self):
        self.assertIsNone(on("2026-12-14", offsets=()))

    def test_every_reminder_is_sent_once_over_a_long_run(self):
        done, day = [], SENT
        for _ in range(60):
            day += timedelta(days=1)
            o = R.due_now(DUE, (-10, -3, 0, 7, 14, 30), SENT, done, day)
            if o is not None:
                self.assertEqual(day, R.day_for(DUE, o))
                done.append(o)
        self.assertEqual(done, [-10, -3, 0, 7, 14, 30])

    def test_hours(self):
        self.assertEqual([R.in_hours(h) for h in (0, 8, 9, 19, 20)], [False, False, True, True, False])


class OwnAndDefault(unittest.TestCase):
    def test_effective(self):
        self.assertEqual(R.effective(None, (-3, 0), True), (-3, 0))
        self.assertEqual(R.effective(None, (-3, 0), False), ())
        self.assertEqual(R.effective((), (-3, 0), True), ())               # removed for this invoice
        self.assertEqual(R.effective((5,), (-3, 0), False), (5,))          # added for this invoice

    def test_storage(self):
        self.assertIsNone(R.load(None))
        self.assertIsNone(R.dump(None))
        self.assertEqual(R.load(""), ())
        self.assertEqual(R.load("7,-3,0,7"), (-3, 0, 7))
        self.assertEqual(R.load(R.dump((7, -3))), (-3, 7))
        self.assertEqual(R.load("garbage"), ())

    def test_form(self):
        self.assertEqual(R.from_form(["3", "", "7", ""], ["before", "on", "after", "after"]), ((-3, 0, 7), []))
        self.assertEqual(R.from_form([], []), ((), []))
        self.assertEqual(R.from_form(["0"], ["after"]), ((0,), []))
        for bad in (["x"], ["-3"], ["1.5"], ["121"], ["\u00b2"]):
            self.assertTrue(R.from_form(bad, ["after"])[1], bad)
        self.assertTrue(R.from_form(["3"], ["sometime"])[1])
        self.assertTrue(R.from_form([str(n) for n in range(1, 10)], ["after"] * 9)[1])

    def test_words(self):
        self.assertEqual(R.describe((-3, -1, 0, 1, 7)),
                         "3 days before, 1 day before, on the due date, 1 day after, 7 days after")
        self.assertEqual(R.describe(()), "none")
        self.assertEqual([R.is_overdue_kind(o) for o in (-3, 0, 1)], [False, False, True])


if __name__ == "__main__":
    unittest.main()
