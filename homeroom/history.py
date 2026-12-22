"""The daily rows in data/history.jsonl, and the extra lessons they carry from one day to the next.

With a `carry_over` block ({"max", "since"}) in the config, lessons past a day's goal count toward the next day's, up to
`max`, starting with the extras of `since`. Nothing keeps a running balance: what a day starts with is worked out from
the rows each time.
"""

import datetime
import json

from lookout import joblog

log = joblog.get(__name__)


def load_rows(history_path, first, last):
    """{kid key: {date: row}} for the rows dated `first` through `last` (dates). A later line for the same kid and date
    wins. A line that isn't a JSON object is skipped, and a missing file gives {}."""
    first, last = first.isoformat(), last.isoformat()
    try:
        lines = history_path.read_text().splitlines()
    except FileNotFoundError:
        return {}
    rows = {}
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            log.warning(f"{history_path.name} line {number} isn't a JSON object; skipped")
            continue
        date = row.get("date")
        if isinstance(date, str) and first <= date <= last and row.get("kid"):
            rows.setdefault(row["kid"], {})[date] = row
    return rows


def since(carry_over):
    """The first day whose extra lessons carry over."""
    return datetime.date.fromisoformat(carry_over["since"])


def still_needed(lessons, carried, required):
    """The lessons left to do on a day that began with `carried` and has counted `lessons`. The day is done at 0."""
    return max(0, required - carried - lessons)


def carry_after(carried, lessons, required, carry_over, partial=False):
    """What a day that began with `carried` and counted `lessons` hands to the next one: whatever is past the goal, up
    to the cap, and never below 0. A `partial` day's count is a lower bound, so it can raise the carry but not lower it.
    0 without carry-over."""
    if not carry_over:
        return 0
    carry = min(carry_over["max"], max(0, carried + lessons - required))
    return max(carried, carry) if partial else carry


def carried_into(rows, day, required, carry_over):
    """The lessons carried into `day` (a date), from one kid's {date: row}. A day with no row leaves the carry as it
    was."""
    if not carry_over:
        return 0
    first, carried = since(carry_over).isoformat(), 0
    for date in sorted(rows):
        if first <= date < day.isoformat():
            row = rows[date]
            carried = carry_after(carried, row["new_lessons"], required, carry_over, row.get("partial"))
    return carried


def carried_by_kid(history_path, cfg, day):
    """{kid key: lessons carried into `day`} for the config's kids."""
    carry_over = cfg.get("carry_over")
    rows = load_rows(history_path, since(carry_over), day - datetime.timedelta(days=1)) if carry_over else {}
    return {kid["key"]: carried_into(rows.get(kid["key"], {}), day, cfg["required_lessons"], carry_over)
            for kid in cfg["kids"]}
