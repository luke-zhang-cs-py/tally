"""
entries.py
----------
Adding an expense, and the numbers you want back immediately.

The point of this app is the seconds between deciding to record something and
having recorded it. Everything here serves that:

  * `add` takes what a keypad produces and nothing else -- no importer, no
    column mapping, no rate lookup, so there is nothing that can be slow or
    fail.
  * `usual` is what makes it two taps instead of typing. The things you buy
    repeatedly become buttons, ranked by how often you actually buy them, so
    the common case is one press.
  * `totals` answers "how much today" without a second request, because that
    is the question that makes somebody open it again tomorrow.

Nothing converts between currencies. An entry is stored in the currency it was
spent in, and a total is reported per currency rather than summed across them
-- adding euros to dollars and printing one figure would be a made-up number,
and this app has no rate to make it with.
"""
import datetime as dt
import re
import sqlite3
import uuid

from core import db
from domain import money

# How far back `usual` looks. Long enough that a monthly habit shows up, short
# enough that last spring's holiday coffees are not still on the keypad.
USUAL_WINDOW_DAYS = 90

# How many one-tap buttons to offer. More than fits a phone screen is not a
# shortcut, it is a search.
USUAL_LIMIT = 8

# A repeat has to have happened at least this often to earn a button. Twice is
# a coincidence.
USUAL_MIN_COUNT = 3

# The two spellings of a calendar date: YYYY-MM-DD, which is what a native
# <input type="date"> sends, and the basic YYYYMMDD -- with the same separator
# both times, so "2026-0908" is not one. [0-9] rather than \d, which in Python
# matches every Unicode decimal. The year starts at 1000 because store.js's
# Date arithmetic cannot round-trip an earlier one and refuses it; nobody
# records an expense in 999. store.js's asDate reads the same set.
_CALENDAR_DATE = re.compile(
    r"(?P<year>[1-9][0-9]{3})(?P<dash>-?)(?P<month>[0-9]{2})(?P=dash)"
    r"(?P<day>[0-9]{2})")


class EntryError(ValueError):
    """The entry cannot be recorded, with a reason worth showing."""


def new_client_id():
    """An id for an entry made in the browser.

    Minted per entry rather than per request, so a retry of the same entry
    carries the same id and lands once. Server-side too, because a manual
    call needs one and requiring the caller to invent it would mean every
    caller inventing it differently.
    """
    return uuid.uuid4().hex


def today():
    return dt.date.today()


def as_date(value):
    """A date from what the page sends, or today.

    Only ISO, because the only producer is this app's own date input. The
    wallet app accepts eight formats because it reads other people's files;
    accepting formats nothing sends would be code with no caller.

    Matched here rather than left to `date.fromisoformat`, whose answer
    depends on the Python: 3.10 reads YYYY-MM-DD only, 3.11+ also reads
    YYYYMMDD and ISO week dates, and the browser build reads a third set.
    """
    if value in (None, ""):
        return today()
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    found = _CALENDAR_DATE.fullmatch(str(value).strip())
    if found:
        try:
            return dt.date(int(found["year"]), int(found["month"]),
                           int(found["day"]))
        except ValueError:
            pass            # the right shape and not a day: 2026-02-30
    raise EntryError(f"unreadable date: {value!r}")


def add(connection, amount, category, note="", currency=None, spent_on=None,
        client_id=None):
    """Record one expense. Returns (id, "added" | "duplicate").

    A duplicate is a normal outcome, not an error: a queued entry can be sent
    twice by a retry or a second tab, and the useful answer is that it is
    already recorded rather than a failure the page has to interpret.
    """
    cents = money.parse(amount)
    category = _text(category, "a category")
    if not category:
        raise EntryError("an expense needs a category")
    note = _text(note, "a note")

    on = as_date(spent_on)
    if on > today():
        # A future expense has not happened. Refusing beats recording it and
        # having today's total include something that has not been spent.
        raise EntryError("that date is in the future")

    mark = _text(client_id, "a client id") or new_client_id()
    existing = connection.execute(
        "SELECT id FROM entries WHERE client_id = ?", (mark,)).fetchone()
    if existing:
        return existing["id"], "duplicate"

    try:
        cursor = connection.execute(
            "INSERT INTO entries (spent_on, amount, currency, category, note, "
            "created_at, client_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (on.isoformat(), cents, money.known(currency), category, note,
             dt.datetime.now().isoformat(timespec="seconds"), mark))
    except sqlite3.IntegrityError:
        # The SELECT above is only an optimistic check -- two requests for
        # the same client id can both pass it and race to this INSERT. The
        # `client_id UNIQUE` constraint is what actually settles it: one
        # write wins, the other lands here. That is the same "already
        # recorded" outcome as finding it above, not a failure, so it is
        # reported the same way rather than surfacing as a raw 500.
        connection.rollback()
        existing = connection.execute(
            "SELECT id FROM entries WHERE client_id = ?", (mark,)).fetchone()
        if existing:
            return existing["id"], "duplicate"
        raise
    connection.commit()
    return cursor.lastrowid, "added"


def _text(value, what):
    """A typed field, trimmed; "" for nothing; refused if it is not text.

    Refused rather than coerced. `(value or "").strip()` on a number was an
    AttributeError -- a 500 on the single save, and on the queue a 500 that
    took every other entry in the batch with it -- and str() would guess:
    `str(True)` is "True" in Python and "true" in the browser build.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EntryError(f"{what} has to be text")
    return value.strip()


def month_so_far(first=None, last=None):
    """(first, last) as dates, defaulting to the 1st of this month and today.

    The range the breakdown and the export share. One function, because it
    was written out five times, and five copies of a default are five places
    for "this month" to start meaning different things.
    """
    day = today()
    return (as_date(first or day.replace(day=1)), as_date(last or day))


def remove(connection, entry_id):
    """Delete one. Returns whether there was anything to delete.

    Reported rather than silent, because the page shows an undo and needs to
    know if it did anything. An id SQLite cannot hold is one no row has, and
    handing it over anyway was an OverflowError.
    """
    if abs(int(entry_id)) > db.MAX_INTEGER:
        return False
    cursor = connection.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
    connection.commit()
    return cursor.rowcount > 0


def recent(connection, limit=25, day=None):
    """The latest entries, newest first, for the list under the keypad."""
    clauses, args = [], []
    if day is not None:
        clauses.append("spent_on = ?")
        args.append(as_date(day).isoformat())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # Clamped into what SQLite can hold. A limit past it means what any limit
    # bigger than the table means -- all of it -- and every negative is
    # SQLite's own "no limit"; passed as given, either was an OverflowError.
    args.append(max(-1, min(int(limit), db.MAX_INTEGER)))
    return [_shown(row) for row in connection.execute(
        f"SELECT * FROM entries {where} "
        f"ORDER BY spent_on DESC, id DESC LIMIT ?", args)]


def _shown(row):
    """One entry as the page wants it, with the figure already formatted.

    Formatted here rather than in the browser so there is one implementation
    of the rounding. Two would drift, and the one that drifts is the one that
    makes a total disagree with the rows above it.
    """
    out = dict(row)
    out["amount_text"] = money.format(row["amount"], row["currency"])
    out["plain"] = money.plain(row["amount"])
    return out


def usual(connection, limit=USUAL_LIMIT, window=USUAL_WINDOW_DAYS,
          on=None):
    """The expenses worth a one-tap button.

    Grouped by what identifies a habit -- the category, the amount and the
    note -- and ranked by how often it has happened. That triple rather than
    the category alone, because "Coffee" is not a shortcut if it is sometimes
    2.50 and sometimes 18: tapping it would still leave an amount to type,
    which is the work this is meant to remove.
    """
    # `window` days counting today, the way `days` counts its bars. `on -
    # window` was one day more than the constant says.
    since = (as_date(on) - dt.timedelta(days=int(window) - 1)).isoformat()
    rows = connection.execute(
        "SELECT category, amount, currency, note, COUNT(*) AS times, "
        "       MAX(spent_on) AS last_on "
        "FROM entries WHERE spent_on >= ? "
        "GROUP BY category, amount, currency, note "
        "HAVING times >= ? "
        "ORDER BY times DESC, last_on DESC LIMIT ?",
        (since, USUAL_MIN_COUNT, int(limit))).fetchall()

    return [{
        "category": row["category"],
        "amount": row["amount"],
        "amount_text": money.format(row["amount"], row["currency"]),
        "currency": row["currency"],
        "note": row["note"],
        "times": row["times"],
        "last_on": row["last_on"],
    } for row in rows]


def categories(connection):
    """Categories in use, most-used first, then the defaults.

    Most-used first because the chip you want is nearly always one you have
    used before, and alphabetical order buries it.
    """
    used = [row["category"] for row in connection.execute(
        "SELECT category, COUNT(*) AS times FROM entries "
        "GROUP BY category ORDER BY times DESC, category")]
    for name in db.DEFAULT_CATEGORIES:
        if name not in used:
            used.append(name)
    return used


def totals(connection, on=None):
    """Today, this week and this month -- per currency.

    Per currency rather than one figure, because summing euros and dollars
    needs a rate this app does not have, and printing the sum anyway would be
    a number nobody could reproduce.
    """
    day = as_date(on)
    monday = day - dt.timedelta(days=day.weekday())
    first = day.replace(day=1)

    return {
        "day": day.isoformat(),
        "today": _by_currency(connection, day.isoformat(), day.isoformat()),
        "week": _by_currency(connection, monday.isoformat(), day.isoformat()),
        "month": _by_currency(connection, first.isoformat(), day.isoformat()),
    }


def _by_currency(connection, first, last):
    """[{currency, cents, text}] over an inclusive date range."""
    rows = connection.execute(
        "SELECT currency, SUM(amount) AS cents, COUNT(*) AS entries "
        "FROM entries WHERE spent_on BETWEEN ? AND ? "
        "GROUP BY currency ORDER BY cents DESC, currency",
        (first, last)).fetchall()
    return [{"currency": row["currency"], "cents": row["cents"],
             "entries": row["entries"],
             "text": money.format(row["cents"], row["currency"])}
            for row in rows]


def in_each_currency(per_currency):
    """One line of text for [{text}] per currency: "€12.00 + CA$5.00".

    For the places that show a single figure for a range -- the export note,
    the reconcile footer, a day's bar. They used to sum every currency's
    cents and format the sum in euros, which is the made-up number the
    module docstring says this app never prints.
    """
    if not per_currency:
        return money.format(0, money.DEFAULT_CURRENCY)
    return " + ".join(row["text"] for row in per_currency)


def range_text(connection, first, last):
    """What a range holds, per currency, as one line. Dates as ISO text."""
    return in_each_currency(_by_currency(connection, first, last))


def by_category(connection, first=None, last=None):
    """[{category, currency, cents, text}] for the breakdown."""
    lo, hi = month_so_far(first, last)
    rows = connection.execute(
        "SELECT category, currency, SUM(amount) AS cents, COUNT(*) AS entries "
        "FROM entries WHERE spent_on BETWEEN ? AND ? "
        "GROUP BY category, currency ORDER BY cents DESC",
        (lo.isoformat(), hi.isoformat()))
    return [{"category": row["category"], "currency": row["currency"],
             "cents": row["cents"], "entries": row["entries"],
             "text": money.format(row["cents"], row["currency"])}
            for row in rows]


def days(connection, limit=14, on=None):
    """[{date, cents, text}] per day, oldest first, for the little chart.

    Days with nothing spent are included as zero rather than omitted: a gap
    in a bar chart reads as missing data, and a day you spent nothing is a
    fact worth seeing.

    `text` is per currency, like the totals. `cents` is still the day's
    cents across currencies, because it only sets the bar's length.
    """
    end = as_date(on)
    start = end - dt.timedelta(days=int(limit) - 1)
    found = {}
    for row in connection.execute(
            "SELECT spent_on, currency, SUM(amount) AS cents FROM entries "
            "WHERE spent_on BETWEEN ? AND ? GROUP BY spent_on, currency "
            "ORDER BY cents DESC, currency",
            (start.isoformat(), end.isoformat())):
        found.setdefault(row["spent_on"], []).append({
            "cents": row["cents"],
            "text": money.format(row["cents"], row["currency"])})

    out = []
    for offset in range(int(limit)):
        day = (start + dt.timedelta(days=offset)).isoformat()
        spent = found.get(day, [])
        out.append({"date": day,
                    "cents": money.total(row["cents"] for row in spent),
                    "text": in_each_currency(spent)})
    return out
