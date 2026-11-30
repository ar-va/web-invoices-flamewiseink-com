"""Reminder rules: which Reminder emails an Invoice gets and when (pure functions, no database or web code).

A Reminder is a number of days from the due date: -3 is three days before, 0 the due date, 7 a week after.
An Invoice either follows the default from Settings (own is None) or has its own list (which can be empty).
Terms follow GLOSSARY.md.
"""
from datetime import timedelta

DEFAULT = (-3, 0, 7)
MOST = 8                    # reminders per invoice
FURTHEST = 120              # days from the due date
CATCH_UP = 2                # days a missed reminder is still worth sending (NAS was off, email was down)
FROM_HOUR, TO_HOUR = 9, 20  # studio time
TRIES = 3


def clean(offsets):
    return tuple(sorted(set(offsets)))


def load(text):
    """Stored text -> offsets. None (never customized) stays None; unreadable text means no reminders."""
    if text is None:
        return None
    try:
        return clean(int(part) for part in text.split(",") if part.strip())
    except ValueError:
        return ()


def dump(offsets):
    return None if offsets is None else ",".join(str(o) for o in clean(offsets))


def from_form(days, whens):
    """Rows from the editor -> (offsets, errors). Empty rows are skipped."""
    offsets, errors = [], []
    for i, raw in enumerate(days):
        when = whens[i] if i < len(whens) else ""
        raw = raw.strip()
        if when == "on":
            offsets.append(0)
            continue
        if not raw:
            continue
        if not (raw.isascii() and raw.isdigit()) or int(raw) > FURTHEST or when not in ("before", "after"):
            errors.append(f"Reminder {i + 1}: use a whole number of days, up to {FURTHEST}.")
            continue
        offsets.append(-int(raw) if when == "before" else int(raw))
    offsets = clean(offsets)
    if len(offsets) > MOST:
        errors.append(f"Use at most {MOST} reminders.")
    return offsets, errors


def label(offset):
    if offset == 0:
        return "on the due date"
    n = abs(offset)
    return f"{n} day{'s' if n != 1 else ''} {'before' if offset < 0 else 'after'}"


def describe(offsets):
    return ", ".join(label(o) for o in offsets) or "none"


def effective(own, default, default_on):
    """The reminders an Invoice gets: its own list if it has one, otherwise the default when that's on."""
    if own is not None:
        return own
    return default if default_on else ()


def day_for(due, offset):
    return due + timedelta(days=offset)


def schedule(due, offsets, sent_on):
    """[(offset, day, will_send)]. Days up to and including the day the Invoice was sent are skipped: the
    client has only just got it."""
    return [(o, day_for(due, o), sent_on is None or day_for(due, o) > sent_on) for o in clean(offsets)]


def due_now(due, offsets, sent_on, done, today):
    """The one Reminder to send today, or None. Old ones are never sent late in a batch: only the newest whose
    day was at most CATCH_UP days ago, and nothing once a later one has gone out."""
    ready = [o for o, day, ok in schedule(due, offsets, sent_on) if ok and day <= today <= day + timedelta(days=CATCH_UP)]
    if not ready or any(d >= ready[-1] for d in done):
        return None
    return ready[-1]


def in_hours(hour):
    return FROM_HOUR <= hour < TO_HOUR


def is_overdue_kind(offset):
    """Reminders after the due date use the overdue wording."""
    return offset > 0
