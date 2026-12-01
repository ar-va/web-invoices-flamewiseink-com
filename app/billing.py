"""Billing periods: pure date math, no database or web code.

A Schedule is a first day and how often it repeats (every N weeks, months or years). Periods follow each other without
gaps: a period runs from its first day to the day before the next one starts, e.g. monthly from the 15th: Nov 15 - Dec 14.
Month-based periods keep the first day's day of the month and clamp to a shorter month's last day (31st: Feb 28/29, then
Mar 31).
"""
import calendar
from dataclasses import dataclass
from datetime import date, timedelta

# What can be chosen: key -> (unit, how many, words)
REPEATS = {"1w": ("week", 1, "Every week"), "2w": ("week", 2, "Every 2 weeks"), "4w": ("week", 4, "Every 4 weeks"),
           "1m": ("month", 1, "Every month"), "3m": ("month", 3, "Every 3 months"), "1y": ("month", 12, "Every year")}
MOST_AT_ONCE = 60                # invoices one setup may create for periods that already started


@dataclass(frozen=True)
class Schedule:
    start: date
    repeat: str = "1m"

    @classmethod
    def from_row(cls, row):
        return cls(date.fromisoformat(row["start_date"]), row["repeat"] or "1m")

    @property
    def unit(self):
        return REPEATS[self.repeat][0]

    @property
    def every(self):
        return REPEATS[self.repeat][1]


def nth(s: Schedule, k: int) -> date:
    """The first day of period k (0 is the first one)."""
    if s.unit == "week":
        return s.start + timedelta(weeks=s.every * k)
    months = s.start.year * 12 + s.start.month - 1 + s.every * k
    year, month = divmod(months, 12)
    return date(year, month + 1, min(s.start.day, calendar.monthrange(year, month + 1)[1]))


def index_of(s: Schedule, day: date) -> int:
    """Which period a day is in. Negative before the first one."""
    if s.unit == "week":
        return (day - s.start).days // (7 * s.every)
    k = ((day.year - s.start.year) * 12 + day.month - s.start.month) // s.every
    return k if nth(s, k) <= day else k - 1


def next_period_start(s: Schedule, start: date) -> date:
    return nth(s, index_of(s, start) + 1)


def period_end(s: Schedule, start: date) -> date:
    return next_period_start(s, start) - timedelta(days=1)


def first_period_start(s: Schedule, today: date, past: bool = False) -> date:
    """Where billing begins. With past: at the first day, so every period that already started is billed. Without: a first day
    in the past begins with the period that contains today, and what went by isn't billed.
    """
    if past or s.start >= today:
        return s.start
    return nth(s, index_of(s, today))


def due_period_starts(s: Schedule, next_start: date, today: date, stop_after: date | None) -> list[date]:
    """Period starts that should be billed now: on or before today, not after stop_after."""
    starts, cur = [], next_start
    while cur <= today and (stop_after is None or cur <= stop_after):
        starts.append(cur)
        cur = next_period_start(s, cur)
    return starts


def period_label(s: Schedule, start: date) -> str:
    end = period_end(s, start)
    if start.year == end.year:
        return f"{start:%b} {start.day} – {end:%b} {end.day}, {end.year}"
    return f"{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}"


def ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def repeat_label(repeat: str) -> str:
    return REPEATS.get(repeat or "1m", REPEATS["1m"])[2]


def schedule_label(s: Schedule) -> str:
    """Plain-English period, e.g. 'the 15th to the 14th', 'Thursday to Wednesday', 'from Nov 15'."""
    if s.repeat == "1w":
        return f"{s.start:%A} to {s.start - timedelta(days=1):%A}"
    if s.unit == "week":
        return f"from a {s.start:%A}"
    if s.repeat == "1m":
        return "the 1st to the end of the month" if s.start.day == 1 else f"the {ordinal(s.start.day)} to the {ordinal(s.start.day - 1)}"
    return f"from {s.start:%b} {s.start.day}"
