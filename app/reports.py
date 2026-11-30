"""Report periods and overdue age groups (pure functions, no database or web code)."""
from datetime import date, timedelta

PERIODS = (("this_month", "This month"), ("last_month", "Last month"), ("this_quarter", "This quarter"),
           ("last_quarter", "Last quarter"), ("this_year", "This year"), ("last_year", "Last year"))
AGES = ("Not due yet", "1 to 30 days late", "31 to 60 days late", "61 to 90 days late", "Over 90 days late")


def _month(y, m):
    """First day of month m of year y; m may be outside 1-12."""
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return date(y, m, 1)


def period(name, today):
    """(first day, last day) of a named period."""
    q = (today.month - 1) // 3 * 3 + 1
    start, months = {"this_month": (_month(today.year, today.month), 1), "last_month": (_month(today.year, today.month - 1), 1),
                     "this_quarter": (_month(today.year, q), 3), "last_quarter": (_month(today.year, q - 3), 3),
                     "this_year": (date(today.year, 1, 1), 12), "last_year": (date(today.year - 1, 1, 1), 12)}[name]
    return start, _month(start.year, start.month + months) - timedelta(days=1)


def chosen(args, today):
    """(period name or 'custom', first, last, problem) from the page's query string."""
    first, last = args.get("from", "").strip(), args.get("to", "").strip()
    name = args.get("period", "")
    if name not in dict(PERIODS) and (first or last):
        try:
            a, b = date.fromisoformat(first), date.fromisoformat(last)
            if a <= b:
                return "custom", a, b, ""
            problem = "The first day is after the last day."
        except ValueError:
            problem = "Choose both days."
        return ("this_month", *period("this_month", today), problem)
    name = name if name in dict(PERIODS) else "this_month"
    return (name, *period(name, today), "")


def age_group(due, today):
    """Index into AGES."""
    late = (today - due).days
    return 0 if late <= 0 else min(4, (late - 1) // 30 + 1)


def months_between(first, last):
    out, m = [], date(first.year, first.month, 1)
    while m <= last:
        out.append(m)
        m = _month(m.year, m.month + 1)
    return out
