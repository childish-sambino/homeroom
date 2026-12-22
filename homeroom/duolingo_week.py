"""Email a weekly Duolingo summary: per kid, lessons and time on Duolingo each day, the week's time by subject, words
learned, and chess games and rating.

On the `weekly` block's send_day at send_at (Saturday 8:00 AM in the example config) the job emails the previous seven
local days, Saturday through Friday, to the config's recipients. It reads the daily rows the Duolingo job keeps in
data/history.jsonl, so it makes no Duolingo requests of its own. The email opens with one sentence about the lesson
goal, then a summary row per kid (days that met the goal, week time), then a section per kid. With `carry_over`, lessons
carried into a day count toward its goal (homeroom.history). The plain-text part follows the same order.

The Duolingo job calls tick() after its own, on the same 5-minute run, so Friday's row is written by the midnight
rollover before the email is built. A day with no row shows "No data", and so does a day whose row came from before
minutes, words, or chess were saved. A first run after an upgrade never sends a week whose send time was already past.

Usage:
    .venv/bin/python -I -m homeroom duolingo week --dry-run   # print the subject and plain text, write the HTML to
                                                              # tmp/email-preview/duolingo-weekly.html; send and
                                                              # save nothing, whatever the day
    .venv/bin/python -I -m homeroom duolingo week --now       # send the latest Saturday's week now, whatever the
                                                              # time or whether it already went
"""

import datetime
import html
import sys

from lookout import joblog, jsonfile

from homeroom import history, week
from homeroom.duolingo import course_title, join_names, ordered_parts, part_label, row_parts, track_html
from homeroom.mail import FONT, SLATE, TRACK, MailAttempted, page_html, td
from homeroom.paths import CONFIG, WEEK_PREVIEW

log = joblog.get(__name__)

LOOKBACK = datetime.timedelta(days=7)  # rows kept from before the week, to tell how far words and chess moved


def load_rows(history_path, window, carry_over=None):
    """history.load_rows for the week and the seven days before it, or from `carry_over`'s first day when that is
    earlier, so the carry into each day can be worked out."""
    first = window[0] - LOOKBACK
    if carry_over:
        first = min(first, history.since(carry_over))
    return history.load_rows(history_path, first, window[-1])


def newest(rows, dates, field):
    """The latest non-null `field` over `dates` (oldest first), or None."""
    for date in reversed(dates):
        value = (rows.get(date) or {}).get(field)
        if value is not None:
            return value
    return None


def moved(start, end, field):
    """How far a count rose between two chess records, never below 0."""
    return max(0, (end.get(field) or 0) - (start.get(field) or 0))


def kid_week(kid, rows, window, required, carry_over=None):
    """One kid's week from their {date: row}: a row per day (`known` is False for a day with no history row, `carried`
    is the lessons carried into it, and `met` whether it reached the goal), the totals, and the words and chess
    changes."""
    days, subjects = [], {}
    for day in window:
        row = rows.get(day.isoformat())
        minutes = row.get("minutes") if row else None
        parts = None
        if minutes is not None:
            parts = row_parts(row, kid["language_course"]) or ({"other": minutes} if minutes else {})
            for subject, n in parts.items():
                subjects[subject] = subjects.get(subject, 0) + n
        carried = history.carried_into(rows, day, required, carry_over)
        lessons = row["new_lessons"] if row else None
        days.append({"date": day, "known": row is not None, "lessons": lessons, "carried": carried,
                     "carry_over": carry_over, "late_at": row.get("partial") if row else None,
                     "met": None if lessons is None else not history.still_needed(lessons, carried, required),
                     "minutes": minutes, "parts": parts})
    known = [d for d in days if d["known"]]
    timed = [d["minutes"] for d in days if d["minutes"] is not None]
    dates = [d.isoformat() for d in window]
    before = [(window[0] - datetime.timedelta(days=n)).isoformat() for n in range(7, 0, -1)]
    words_end, words_start = newest(rows, dates, "words_total"), newest(rows, before, "words_total")
    chess_end, chess_start = newest(rows, dates, "chess"), newest(rows, before, "chess")
    week_out = {
        "name": kid["name"], "title": course_title(kid["language_course"]), "days": days,
        "known_days": len(known), "goal_days": sum(d["met"] for d in known),
        "lessons": sum(d["lessons"] for d in known), "minutes": sum(timed) if timed else None, "subjects": subjects,
        "words_end": words_end, "words_new": max(0, words_end - words_start) if None not in (words_end, words_start) else None,
        "chess_end": chess_end, "games": None,
        "elo_start": (chess_start or {}).get("elo"), "elo_end": (chess_end or {}).get("elo"),
    }
    if chess_end is not None and chess_start is not None:
        week_out["games"] = {name: moved(chess_start, chess_end, name) for name in ("wins", "losses", "draws")}
    return week_out


def count_text(n, one, many):
    return f"{n} {one if n == 1 else many}"


def goal_text(w):
    return f"{w['goal_days']}/{w['known_days']}" if w["known_days"] else "No data"


def time_text(minutes):
    return week.minutes_text(minutes) if minutes is not None else "No data"


def label_for(key, title):
    return "Other" if key == "other" else part_label(key, title)


def day_text(day, title):
    if day["minutes"] is None:
        return "No data"
    if not day["minutes"]:
        return "No Duolingo"
    return ", ".join(f"{label_for(k, title)} {week.minutes_text(n)}" for k, n in ordered_parts(day["parts"]))


def day_html(day, title):
    """day_text with each duration kept on one line, so a wrapped list never strands a lone "min"."""
    if not day["minutes"]:
        return html.escape(day_text(day, title))
    return ", ".join(f'{html.escape(label_for(k, title))} <span style="white-space:nowrap">{week.minutes_text(n)}</span>'
                     for k, n in ordered_parts(day["parts"]))


def lessons_text(day):
    if not day["known"]:
        return "No data"
    return f"{day['lessons']}, plus {day['carried']} carried over" if day["carried"] else str(day["lessons"])


def words_text(w):
    return f"{w['words_new']} new, {w['words_end']} total" if w["words_new"] is not None else f"{w['words_end']} total"


def games_text(w):
    """"14: 8 wins, 5 losses, 1 draw", or None when the games can't be told."""
    games = w["games"]
    if games is None:
        return None
    total = sum(games.values())
    if not total:
        return "none"
    return (f"{total}: {count_text(games['wins'], 'win', 'wins')}, {count_text(games['losses'], 'loss', 'losses')}, "
            f"{count_text(games['draws'], 'draw', 'draws')}")


def rating_text(w):
    if w["elo_end"] is None:
        return None
    if w["elo_start"] is None or w["elo_start"] == w["elo_end"]:
        return str(w["elo_end"])
    return f"{w['elo_start']} to {w['elo_end']}"


def extra_lines(w):
    """(label, value) for the words and chess lines this kid has data for."""
    lines = []
    if w["words_end"] is not None:
        lines.append(("Words learned", words_text(w)))
    if games_text(w) is not None:
        lines.append(("Chess games", games_text(w)))
    if rating_text(w) is not None:
        lines.append(("Chess rating", rating_text(w)))
    return lines


def subject_line(weeks, window):
    prefix = f"Duolingo week of {week.date_range(window)}: "
    if not any(w["known_days"] for w in weeks):
        return prefix + "no data"
    return prefix + ", ".join(f"{w['name']} {goal_text(w) if w['known_days'] else 'no data'}" for w in weeks)


def headline(weeks, window):
    seen = [w for w in weeks if w["known_days"]]
    if not seen:
        return "No Duolingo data this week."
    blind = [w["name"] for w in weeks if not w["known_days"]]
    if not blind and all(w["known_days"] == len(window) == w["goal_days"] for w in seen):
        return "Everyone met the lesson goal every day."
    items = [f"{w['name']} {'met the lesson goal ' if i == 0 else ''}{w['goal_days']} of {w['known_days']}"
             f"{' days' if i == 0 else ''}" for i, w in enumerate(seen)]
    text = join_names(items) + "."
    return text + (f" No data for {join_names(blind)}." if blind else "")


def build_text(weeks, window, lead):
    lines = [lead, "", f"WEEK OF {week.date_range(window).upper()}"]
    for w in weeks:
        if not w["known_days"]:
            lines.append(f"{w['name']}, {w['title']}: no data")
            continue
        time = week.minutes_text(w["minutes"]) if w["minutes"] is not None else "no time data"
        lines.append(f"{w['name']}, {w['title']}: goal {w['goal_days']} of {w['known_days']} days, "
                     f"{count_text(w['lessons'], 'lesson', 'lessons')}, {time}")
    for w in weeks:
        lines += ["", w["name"].upper(), "  Lessons"]
        lines += [f"    {week.day_label(d['date'])}  {lessons_text(d)}" for d in w["days"]]
        lines.append("  Time")
        lines += [f"    {week.day_label(d['date'])}  {time_text(d['minutes'])}" for d in w["days"]]
        if w["subjects"]:
            lines.append("  Subjects this week")
            lines += [f"    {label_for(k, w['title'])}  {week.minutes_text(n)}" for k, n in ordered_parts(w["subjects"])]
        lines.append("  Day by day")
        lines += [f"    {week.day_label(d['date'])}  {day_text(d, w['title'])}" for d in w["days"]]
        lines += [f"  {label}: {value}" for label, value in extra_lines(w)]
    return "\n".join(lines) + "\n"


def summary_html(weeks):
    head = "padding:0 0 4px 0;font-size:12px;line-height:16px;color:" + SLATE
    rows = ["<tr>" + td(head, "") + td(head + ";text-align:right;padding-left:12px", "Goal")
            + td(head + ";text-align:right;padding-left:12px", "Time") + "</tr>"]
    for w in weeks:
        cell = f"padding:10px 0;border-top:1px solid {TRACK};vertical-align:top"
        right = f"{cell};text-align:right;padding-left:12px;font-size:15px;line-height:22px;white-space:nowrap"
        rows.append("<tr>"
                    + td(cell, f'<div style="font-size:17px;line-height:22px;font-weight:600">{html.escape(w["name"])}</div>'
                                f'<div style="font-size:14px;line-height:20px;color:{SLATE}">{html.escape(w["title"] or "")}</div>')
                    + td(right + ";font-weight:600", goal_text(w))
                    + td(right + f";color:{SLATE}", time_text(w["minutes"])) + "</tr>")
    return f'<table {week.TABLE} style="border-collapse:collapse;border-bottom:1px solid {TRACK}">{"".join(rows)}</table>'


def kid_html(w, scale, required):
    label = f"font-size:13px;line-height:20px;color:{SLATE}"
    sub = f"padding:14px 0 4px 0;font-size:13px;line-height:18px;font-weight:600;color:{SLATE}"

    def section(heading, rows):
        return f'<div style="font-family:{FONT};{sub}">{heading}</div><table {week.TABLE}>{"".join(rows)}</table>'

    def day_row(d, middle, value):
        return ("<tr>" + td(f"padding:3px 0;{label};width:34px", week.day_label(d["date"]))
                + td("padding:3px 0;vertical-align:middle", middle)
                + td(f"padding:3px 0 3px 10px;{label};text-align:right;white-space:nowrap;width:72px", value) + "</tr>")

    lessons = [day_row(d, track_html(d, required) if d["known"] else "",
                       str(d["lessons"]) if d["known"] else "No data") for d in w["days"]]
    time = [day_row(d, week.bar_html(week.bar_percent(d["minutes"], scale)) if d["minutes"] is not None else "",
                    time_text(d["minutes"])) for d in w["days"]]
    pair = "padding:2px 12px 2px 0;font-size:14px;line-height:20px"
    value = "padding:2px 0;font-size:14px;line-height:20px;text-align:right;white-space:nowrap"
    subjects = ["<tr>" + td(pair, html.escape(label_for(k, w["title"]))) + td(value, week.minutes_text(n)) + "</tr>"
                for k, n in ordered_parts(w["subjects"])]
    by_day = ["<tr>" + td(f"padding:2px 0;vertical-align:top;{label};width:34px", week.day_label(d["date"]))
              + td("padding:2px 0;font-size:14px;line-height:20px" + (f";color:{SLATE}" if not d["minutes"] else ""),
                   day_html(d, w["title"])) + "</tr>" for d in w["days"]]
    wrapping = "padding:2px 0 2px 12px;font-size:14px;line-height:20px;text-align:right"
    extras = ["<tr>" + td(pair, label_text) + td(wrapping, html.escape(text)) + "</tr>" for label_text, text in extra_lines(w)]
    out = (f'<table {week.TABLE} style="margin-top:28px"><tr>'
           + td("padding:0 0 8px 0;font-size:17px;line-height:22px;font-weight:600", html.escape(w["name"]))
           + td(f"padding:0 0 8px 0;font-size:15px;line-height:22px;text-align:right;color:{SLATE}", time_text(w["minutes"]))
           + "</tr></table>"
           + section("Lessons", lessons) + section("Time", time))
    if subjects:
        out += section("Subjects this week", subjects)
    out += section("Day by day", by_day)
    if extras:
        out += section("Words and chess", extras)
    return out


def build_html(weeks, lead, required):
    scale = max((d["minutes"] or 0 for w in weeks for d in w["days"]), default=0)
    return page_html(lead, summary_html(weeks) + "".join(kid_html(w, scale, required) for w in weeks))


def build_email(cfg, rows, window):
    """(subject, plain text, html) for the week `window`. `rows` is load_rows()'s {kid key: {date: row}}."""
    required = cfg["required_lessons"]
    weeks = [kid_week(k, rows.get(k["key"], {}), window, required, cfg.get("carry_over")) for k in cfg["kids"]]
    lead = headline(weeks, window)
    return subject_line(weeks, window), build_text(weeks, window, lead), build_html(weeks, lead, required)


def tick(cfg, state_path, history_path, now, svc, *, force=False, dry_run=False, preview=WEEK_PREVIEW):
    """One run. Returns the email's plain text when one was built, else None. Nothing happens without a `weekly`
    block, unless the run was asked for by hand."""
    block = cfg.get("weekly")
    if not block:
        if force or dry_run:
            sys.exit(f"{CONFIG} has no 'weekly' block")
        return None
    state = jsonfile.load(state_path, {})
    wstate = state.setdefault("weekly", {})
    if force or dry_run:
        day = week.latest_saturday(block, now.date())
    else:
        if "since" not in wstate:  # the first run after an upgrade: weeks from before it are never sent
            wstate["since"] = now.isoformat()
            jsonfile.save(state_path, state, indent=None)
        day = week.due_week(block, wstate, now)
        if day is None:
            return None
        if datetime.datetime.combine(day, week.send_time(block), tzinfo=now.tzinfo) < datetime.datetime.fromisoformat(wstate["since"]):
            return None
        week.record(wstate, day, attempt_at=now.isoformat())
        jsonfile.save(state_path, state, indent=None)
    window = week.window_dates(day)
    subject, text, html_body = build_email(cfg, load_rows(history_path, window, cfg.get("carry_over")), window)
    if dry_run:
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_text(html_body)
        print(f"Subject: {subject}\nTo: {', '.join(cfg['to'])}\n\n{text}\nHTML preview: {preview}")
        return text
    try:
        svc.send(subject, text, html_body)
    except MailAttempted as err:
        if not force:
            week.record(wstate, day, sent_at=now.isoformat())  # it may have gone out; a second copy is worse than a miss
            jsonfile.save(state_path, state, indent=None)
        log.error(f"sendmail failed and may or may not have delivered: {err}")
        raise
    if not force:
        week.record(wstate, day, sent_at=now.isoformat())
        jsonfile.save(state_path, state, indent=None)
    log.info(f"sent: {subject}")
    return text
