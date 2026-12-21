"""The Saturday-through-Friday week both weekly emails cover: when it's due, and the pieces of the email they share."""

import datetime

from homeroom.mail import PATH_GREEN, TRACK

ATTEMPT_EVERY = datetime.timedelta(hours=1)  # between tries at a week that keeps failing
CATCH_UP = datetime.timedelta(days=3)  # a week not sent within this long of its send time is skipped
KEEP_WEEKS = 12  # weeks of send history kept in the state file
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def window_dates(saturday):
    """The seven days ending the day before `saturday`, oldest first (Saturday through Friday)."""
    return [saturday - datetime.timedelta(days=n) for n in range(7, 0, -1)]


def send_time(block):
    return datetime.datetime.strptime(block["send_at"], "%H:%M").time()


def latest_saturday(block, today):
    """The most recent send_day on or before `today`."""
    target = WEEKDAYS.index(block["send_day"])
    return today - datetime.timedelta(days=(today.weekday() - target) % 7)


def scheduled_week(block, now):
    """(send day, its send time) for the latest send time that has passed."""
    day = latest_saturday(block, now.date())
    when = datetime.datetime.combine(day, send_time(block), tzinfo=now.tzinfo)
    if when > now:
        day -= datetime.timedelta(days=7)
        when = datetime.datetime.combine(day, send_time(block), tzinfo=now.tzinfo)
    return day, when


def pending_week(block, state, now):
    """The send day whose email hasn't gone out and is still within CATCH_UP of its send time, or None."""
    day, when = scheduled_week(block, now)
    if now - when > CATCH_UP:
        return None
    week = (state.get("weeks") or {}).get(day.isoformat()) or {}
    return None if week.get("sent_at") else day


def due_week(block, state, now):
    """The send day whose email is due now, or None: the latest send time has passed, was within CATCH_UP, hasn't
    gone out, and it wasn't tried in the last ATTEMPT_EVERY."""
    day = pending_week(block, state, now)
    if day is None:
        return None
    last = ((state.get("weeks") or {}).get(day.isoformat()) or {}).get("attempt_at")
    if last and now - datetime.datetime.fromisoformat(last) < ATTEMPT_EVERY:
        return None
    return day


def refresh_slots(block):
    """The block's `refresh_at` times as sorted, zero-padded "HH:MM" strings; empty when it is missing or null. Raises
    ValueError or TypeError when it isn't a list of "HH:MM" strings."""
    times = block.get("refresh_at") or []
    if not isinstance(times, list):
        raise ValueError("refresh_at must be a list")
    return sorted({f"{datetime.datetime.strptime(text, '%H:%M').time():%H:%M}" for text in times})


def in_progress(block, today):
    """(first day, send day) of the week under way on `today`: it began on the latest send_day, today when that is
    today, and its email goes out on the next one. A week's saved minutes are named by its send day."""
    first = latest_saturday(block, today)
    return first, first + datetime.timedelta(days=7)


def record(state, day, **fields):
    weeks = state.setdefault("weeks", {})
    weeks.setdefault(day.isoformat(), {}).update(fields)
    for old in sorted(weeks)[:-KEEP_WEEKS]:
        del weeks[old]


def minutes_text(minutes):
    hours, rest = divmod(int(minutes), 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h" if not rest else f"{hours} h {rest} min"


def day_label(day):
    return WEEKDAYS[day.weekday()][:3]


def date_range(window):
    first, last = window[0], window[-1]
    if first == last:
        return f"{MONTHS[first.month - 1]} {first.day}"
    start = f"{MONTHS[first.month - 1]} {first.day}"
    end = str(last.day) if first.month == last.month else f"{MONTHS[last.month - 1]} {last.day}"
    return f"{start}–{end}"


def bar_percent(minutes, scale):
    """A bar's width as a whole percent of the longest one; 0 for no play, and at least 3 so a short day shows."""
    if minutes <= 0 or scale <= 0:
        return 0
    return min(100, max(3, round(100 * minutes / scale)))


TABLE = 'role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"'


def bar_html(percent):
    if not percent:  # an empty outline, so a quiet day reads as a day and not a gap
        return (f'<table {TABLE}><tr><td width="10" height="10" style="width:10px;height:10px;border:1px solid {TRACK};'
                f'border-radius:6px;font-size:0;line-height:0">&nbsp;</td><td>&nbsp;</td></tr></table>')
    fill = (f'<td width="{percent}%" height="10" style="width:{percent}%;height:10px;background-color:{PATH_GREEN};'
            f'border-radius:3px;font-size:0;line-height:0">&nbsp;</td>')
    rest = '<td style="font-size:0;line-height:0">&nbsp;</td>' if percent < 100 else ""
    return f"<table {TABLE}><tr>{fill}{rest}</tr></table>"
