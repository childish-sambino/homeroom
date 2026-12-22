"""The family dashboard: a read-only page that answers "did the kids do their lessons today" at a glance.

It shows, top to bottom: the day's answer in a sentence and a row per kid (new language lessons toward the day's goal,
counted the same way as the daily email and `homeroom duolingo lessons`, plus any carried over from earlier days, minutes
by subject, streak, and whether the finish push went out), a line saying a push is coming while someone is still to go,
collapsible steps for any sign-in the fixer has to redo, the last three weeks of lessons and minutes from
data/history.jsonl (three rows that start on the weekly email's send day), and the Xbox minutes of the week so far as of
the xbox job's last refresh (when the xbox block has `refresh_at`) above the last week the Saturday email sent
(data/xbox/), with a note when the Microsoft sign-in expired. Nothing on the page sends email or changes a setting, and
the server has no POST route.

The page is one file, homeroom/dashboard.html, and asks two endpoints. /api/today reads Duolingo, so its answer is
kept in data/dashboard-cache.json for 2 minutes. Each refresh reads one small request per kid (courses and streak)
plus the day's time, and the large course read only when that kid's language XP moved since the last full read, on
the day's first read, or when the last full read is 15 minutes old. That rests on the rule the finish push uses: a
lesson always earns language XP, and the age cap covers Duolingo's lagging per-level counts. The
reads run side by side and stop waiting after DEADLINE seconds, and a kid that didn't answer shows a problem while
the others still show. /api/today also reads data/history.jsonl for the carry-over, and /api/recent reads only files.

The server answers only to `Host: localhost:8768` or `127.0.0.1:8768` (the port in use), so a tunnel or proxy in front
of it must send that Host and put a sign-in in front, since the page shows the kids' names and activity.

Usage:
    .venv/bin/python -I -m homeroom dashboard [--port N]
    .venv/bin/lookout install dashboard    # keep it running
"""

import collections
import copy
import datetime
import http.server
import json
import threading
import time
import urllib.parse
from pathlib import Path
from zoneinfo import ZoneInfo

from lookout import joblog, jsonfile

from homeroom import duolingo as kd
from homeroom import duolingo_week as dw
from homeroom import history, week
from homeroom import xbox as kx
from homeroom.paths import DASHBOARD_CACHE, HISTORY, STATE, WEEKS, XBOX_STATE
from homeroom.retry import KidError

log = joblog.get(__name__)

PORT = 8768
PAGE = Path(__file__).with_name("dashboard.html")
CACHE_FOR = datetime.timedelta(minutes=2)
DEADLINE = 40  # seconds to wait for the kids' reads
FULL_READ_EVERY = datetime.timedelta(minutes=15)  # a reused snapshot is read in full again after this long
RECENT_WEEKS = 3
SLOT_GRACE = datetime.timedelta(minutes=20)  # a refresh slot's fetch is late after this long (the job wakes every 15 minutes)
COUNT_STARTS_BY = datetime.time(1, 0)  # the duolingo job takes the day's baseline soon after midnight

Files = collections.namedtuple("Files", "state history xbox_state weeks cache")
FILES = Files(STATE, HISTORY, XBOX_STATE, WEEKS, DASHBOARD_CACHE)

SETTINGS_ERROR = "The dashboard can’t read its settings; its log has the details."
READ_ERROR = "Something went wrong reading the data; the dashboard’s log has the details."


# ---- Today (live, cached) ----

def reusable(cached, course, courses, now):
    """Whether the cached full read still stands for this kid: same course, the language XP unchanged since it, and
    the read under FULL_READ_EVERY old. A malformed entry is not reusable."""
    try:
        read_at = datetime.datetime.fromisoformat(cached["snapshot"]["read_at"])
        return (cached["course"] == course
                and (cached["snapshot"]["courses"].get(course) or {}).get("xp") == (courses.get(course) or {}).get("xp")
                and datetime.timedelta(0) <= now - read_at < FULL_READ_EVERY)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def read_kid(kid, base, cached, svc, day, now, out):
    """Put (the kid's snapshot, the day's summary or None) or a KidError in out[kid key]. The small read comes first:
    it tells an expired token from a late start, and the large course read is skipped while the cached one stands (see
    reusable). A full read's snapshot carries `read_at`, which a reused one keeps. The summary fails alone: the
    lessons still show without the minutes."""
    key = kid["key"]
    course = kid["language_course"]
    try:
        courses, streak = svc.courses_and_streak(kid)
        if base is None:
            out[key] = (None, None)
            return
        if reusable(cached, course, courses, now):
            current = dict(cached["snapshot"], courses=courses, streak=streak)
        else:
            current = dict(svc.snapshot(kid), read_at=now.isoformat())
    except KidError as err:
        log.warning(f"{key}: {err}")
        out[key] = err
        return
    except Exception as err:  # an odd answer shape must not lose the other kids
        log.warning(f"{key}: {type(err).__name__}: {err}")
        out[key] = KidError(f"{type(err).__name__}: {err}")
        return
    try:
        summary = svc.day_summary(kid, day)
    except Exception as err:
        log.warning(f"{key}: minutes: {err}")
        summary = None
    out[key] = (current, summary)


def read_all(kids, baseline_kids, cached_snaps, svc, day, now, deadline=DEADLINE):
    """{kid key: (snapshot, summary) or a KidError} for these kids, each read in its own thread. A kid still reading at
    the deadline gets a KidError, and its thread is left to die with the process."""
    out = {}
    threads = [threading.Thread(target=read_kid, args=(kid, baseline_kids.get(kid["key"]), cached_snaps.get(kid["key"]),
                                                       svc, day, now, out), daemon=True) for kid in kids]
    for thread in threads:
        thread.start()
    end = time.monotonic() + deadline
    for thread in threads:
        thread.join(max(0, end - time.monotonic()))
    return {kid["key"]: out.get(kid["key"]) or KidError(f"no answer in {deadline} seconds") for kid in kids}


def short_clock(when):
    """9 PM (with a no-break space) for 9:00 PM, else 9:30 PM."""
    return f"{when.hour % 12 or 12}\u00a0{'AM' if when.hour < 12 else 'PM'}" if not when.minute else kd.clock12(when)


def push_text(cfg, state, kid, live_state, now):
    """"Pushed when Ann finished" once the finish push went, else None. It shows only while the kid reads done, so it
    never contradicts the count."""
    if not cfg.get("follow_up_until") or live_state != "done":
        return None
    entry = kd.follow_up_entries(state, now.date().isoformat()).get(kid["key"], {})
    return f"Pushed when {kid['name']} finished" if entry.get("pushed") else None


def push_note(cfg, cards, now):
    """The line under the kids' rows while someone is still to go and a finish push can still go out; else None."""
    names = [card["name"] for card in cards if card["state"] == "togo"]
    if not kd.follow_ups_open(cfg, now) or not names:
        return None
    either = " or ".join(names) if len(names) <= 2 else ", ".join(names[:-1]) + ", or " + names[-1]
    return f"You’ll get a push when {either} finishes, until {short_clock(kd.clock(cfg['follow_up_until']))}."


def kid_today(kid, base, measure, read, cfg, state, now, carried=0):
    """(the kid's card, the kid's kid_result). `read` is the kid's (snapshot, summary) or KidError, None without one,
    and `carried` the lessons carried into today. Nothing here changes `base` or `measure`."""
    tz, day, required = now.tzinfo, now.date().isoformat(), cfg["required_lessons"]
    error = read if isinstance(read, KidError) else None
    current, summary = (None, None) if read is None or error else read
    carry = {"carried": carried, "carry_over": cfg.get("carry_over")}
    levels = None
    if current is not None and base is not None:
        current = dict(current, at=now.isoformat())
        m = copy.deepcopy(measure) if measure is not None else kd.new_measure(base, day, tz)
        if summary is not None:
            kd.advance(m, current["courses"], summary["seconds"])
        r = kd.kid_result(kid, base, current, summary, tz, day, measured=m if summary is not None else None, **carry)
        levels = kd.count_lessons(base, current)[1]
    else:
        r = kd.kid_result(kid, base, None, None, tz, day, **carry)
    r["error"] = error
    live = kd.kid_state(r, required)
    lessons = r["lessons"]
    count_text = None
    if lessons is not None:
        if carried:  # the row's own lines already say what was carried
            count_text = f"{kd.lessons_phrase(lessons, r['title'])} today"
        else:
            count_text = (f"{lessons} of {kd.lessons_phrase(required, r['title'])}" if lessons < required
                          else kd.lessons_phrase(lessons, r["title"]))
        if r["late_at"] and lessons:
            count_text = f"At least {count_text}"
    problem, status = None, kd.state_word(r, required)
    if lessons is None:
        name = kid["name"]
        kind = ("token" if error.token else "unreachable") if error else "untracked"
        short = {"token": f"{name}’s Duolingo sign-in expired.", "unreachable": "Couldn’t reach Duolingo.",
                 "untracked": f"Today’s count didn’t start for {name}."}[kind]
        problem = {"kind": kind, "text": short, "detail": kd.unknown_reason(r)}
        status = "Not counted today" if kind == "untracked" else "Can’t count"
    if kd.free_day(r, required) and not lessons:  # done whatever the count; a problem line still shows
        status = "Free day"
    streak = r["streak"]
    card = {
        "key": kid["key"], "name": kid["name"], "title": r["title"], "state": live,
        "status": status, "lessons": lessons, "required": required,
        "carried": carried, "extra": 0 if lessons is None else kd.extra_lessons(r, required),
        "carried_text": kd.carried_note(r), "carries_text": kd.carries_note(r, required),
        "count_text": count_text,
        "late_text": f"Lessons before {r['late_at']} weren’t seen" if r["late_at"] else None,
        "levels": [kd.level_line(x) for x in levels] if levels else None,
        "minutes_text": kd.minutes_line(r["minutes"], r["parts"], r["title"]) if r["minutes"] is not None else None,
        "streak_text": None if streak is None else (f"{streak}-day streak" if streak > 0 else "No streak"),
        "push_text": push_text(cfg, state, kid, live, now),
        "problem": problem,
    }
    return card, r


def idle_card(kid, required, status):
    """A kid's row on a day with no count: nothing is read, so nothing is claimed."""
    return {"key": kid["key"], "name": kid["name"], "title": kd.clean_title(kd.course_title(kid.get("language_course"))),
            "state": "unknown", "status": status, "lessons": None, "required": required, "carried": 0, "extra": 0,
            "carried_text": None, "carries_text": None, "count_text": None,
            "late_text": None, "levels": None, "minutes_text": None, "streak_text": None, "push_text": None,
            "problem": None}


def token_fix(kid, fixer):
    name = kid["name"]
    steps = kd.fix_steps(name)[:-1] + [f"Run this in Terminal: `{kd.token_hint(kid['key'])}`"]
    return {"kind": "duolingo_token", "key": kid["key"], "title": f"How to fix {name}’s sign-in",
            "intro": f"{name}’s Duolingo sign-in expired, so {name}’s lessons can’t be counted. "
                     f"{fixer or 'A parent'} needs to sign {name} in again.",
            "steps": steps}


def count_fix(fixer):
    return {"kind": "count_not_started", "key": None, "title": "How to get today’s count going",
            "intro": f"{fixer or 'A parent'} needs to check that the daily Duolingo check is running on the computer "
                     "that runs homeroom.",
            "steps": ["Open the lookout Jobs page and check that the `duolingo` job is on and has run in the last few "
                      "minutes.", "If it hasn’t, the end of `data/duolingo.log` says why."]}


def load_cache(path, day):
    """The cache file's dict when it is today's, else {}. A missing or broken file is no cache."""
    try:
        cached = jsonfile.load(path)
    except (ValueError, OSError):
        return {}
    return cached if isinstance(cached, dict) and cached.get("date") == day else {}


def today(cfg, state, now, svc, cache=DASHBOARD_CACHE, deadline=DEADLINE, history_path=HISTORY):
    """The /api/today payload for `now`: the cache when it's under 2 minutes old, else a fresh read. Never writes
    state.json."""
    day, required, fixer = now.date().isoformat(), cfg["required_lessons"], cfg.get("fixer")
    date_text = f"{week.WEEKDAYS[now.weekday()]}, {week.MONTHS[now.month - 1]} {now.day}"
    baseline = state.get("baseline")
    if not baseline or baseline.get("date") != day:
        early = now.time() < COUNT_STARTS_BY
        message = ("Today’s count starts a few minutes after midnight." if early else
                   "Today’s lessons aren’t being counted: the day’s count hasn’t started. "
                   f"{fixer or 'A parent'} needs to look into it; the steps are below.")
        status = "Not counted yet" if early else "Not counted today"
        return {"date": day, "date_text": date_text, "required": required, "checked_at": None, "checked_text": None,
                "check_text": None, "check_ok": None, "verdict": None, "verdict_state": None,
                "kids": [idle_card(kid, required, status) for kid in cfg["kids"]],
                "fixes": [] if early else [count_fix(fixer)], "message": message, "message_problem": not early,
                "push_note": None}
    cached = load_cache(cache, day)
    if isinstance(cached.get("today"), dict) and isinstance(cached.get("at"), str):
        try:
            fresh = datetime.timedelta(0) <= now - datetime.datetime.fromisoformat(cached["at"]) < CACHE_FOR
        except ValueError:
            fresh = False
        if fresh:
            return cached["today"]
    old_snaps = cached.get("snapshots") if isinstance(cached.get("snapshots"), dict) else {}
    reads = read_all(cfg["kids"], baseline["kids"], old_snaps, svc, day, now, deadline)
    measures = baseline.get("measure") or {}
    carried = history.carried_by_kid(history_path, cfg, now.date())
    cards, results = [], []
    for kid in cfg["kids"]:
        card, r = kid_today(kid, baseline["kids"].get(kid["key"]), measures.get(kid["key"]), reads.get(kid["key"]),
                            cfg, state, now, carried[kid["key"]])
        cards.append(card)
        results.append(r)
    outage = bool(results) and all(r["error"] is not None and not r["error"].token for r in results)
    if outage and not all(kd.free_day(r, required) for r in results):
        verdict = (f"Couldn’t reach Duolingo at {kd.clock12(now)}, so today’s lessons can’t be counted. "
                   "It tries again in about 2 minutes.")
        verdict_state = "unknown"
    else:
        verdict = kd.verdict(kd.ordered(results, required), required)
        states = {card["state"] for card in cards}
        verdict_state = "done" if states == {"done"} else "togo" if "togo" in states else "unknown"
    last_good = now.isoformat()
    check_text = f"Duolingo checked {kd.clock12(now)}"
    if outage:
        check_text = f"Duolingo didn’t answer at {kd.clock12(now)}"
        try:
            last_good = cached["last_good_at"]
            before = datetime.datetime.fromisoformat(last_good).astimezone(now.tzinfo)
            check_text = f"Duolingo last checked {kd.clock12(before)}; it didn’t answer at {kd.clock12(now)}"
        except (KeyError, TypeError, ValueError):
            last_good = None
    fixes = [token_fix(kid, fixer) for kid, card in zip(cfg["kids"], cards)
             if (card["problem"] or {}).get("kind") == "token"]
    payload = {"date": day, "date_text": date_text, "required": required, "checked_at": now.isoformat(),
               "checked_text": kd.clock12(now), "check_text": check_text, "check_ok": not outage,
               "verdict": verdict, "verdict_state": verdict_state, "kids": cards, "fixes": fixes, "message": None,
               "message_problem": False, "push_note": push_note(cfg, cards, now)}
    snaps = dict(old_snaps)  # a kid whose read failed keeps its last good one
    for kid in cfg["kids"]:
        read = reads.get(kid["key"])
        if isinstance(read, tuple) and read[0] is not None:
            snaps[kid["key"]] = {"course": kid["language_course"],
                                 "snapshot": {k: v for k, v in read[0].items() if k not in ("lexeme_query", "at")}}
    try:
        jsonfile.save(cache, {"date": day, "at": now.isoformat(), "last_good_at": last_good, "today": payload,
                              "snapshots": snaps}, indent=None, sort_keys=False)
    except OSError as err:
        log.warning(f"couldn't save {cache}: {err}")
    return payload


# ---- Recent days and the Xbox week (files only) ----

def recent_days(cfg, now, history_path):
    """The last three calendar weeks, starting on the weekly email's send day, one row of 7 days per week, for every
    kid in config order. A day's `goal` counts the lessons carried into it, `carried` is how many those were, and
    `by_carry` marks a day that met the goal only because of them."""
    required, today_, carry_over = cfg["required_lessons"], now.date(), cfg.get("carry_over")
    block = cfg.get("weekly") or {"send_day": "Saturday"}
    first = week.latest_saturday(block, today_) - datetime.timedelta(days=7 * (RECENT_WEEKS - 1))
    days = [first + datetime.timedelta(days=n) for n in range(7 * RECENT_WEEKS)]
    past = [d for d in days if d < today_]
    rows = dw.load_rows(history_path, past, carry_over)
    kids = []
    for kid in cfg["kids"]:
        w = dw.kid_week(kid, rows.get(kid["key"], {}), past, required, carry_over)
        by_date = {d["date"]: d for d in w["days"]}
        cells = []
        for d in days:
            cell = {"date": d.isoformat(), "label": f"{week.day_label(d)}, {week.MONTHS[d.month - 1]} {d.day}",
                    "when": "past" if d < today_ else "today" if d == today_ else "future",
                    "lessons": None, "goal": None, "carried": None, "by_carry": False, "minutes": None}
            if d in by_date:
                cell["lessons"], cell["minutes"] = by_date[d]["lessons"], by_date[d]["minutes"]
                cell["goal"] = by_date[d]["met"]
                if cell["lessons"] is not None:
                    cell["carried"] = by_date[d]["carried"] or None
                    cell["by_carry"] = cell["goal"] and cell["lessons"] < required
            cells.append(cell)
        timed = [c["minutes"] for c in cells if c["minutes"] is not None]
        if w["known_days"] == 0:
            summary = "No days recorded yet"
        else:
            summary = f"Goal met {w['goal_days']} of {w['known_days']} days"
            if timed:
                summary += f" · {round(sum(timed) / len(timed))}\u00a0min a day"  # the number and unit wrap together
        kids.append({"key": kid["key"], "name": kid["name"], "title": w["title"], "summary": summary, "days": cells})
    starts = [first + datetime.timedelta(days=7 * n) for n in range(RECENT_WEEKS)]
    return {"weekdays": [week.WEEKDAYS[(first.weekday() + i) % 7][:2] for i in range(7)],
            "week_starts": [f"{week.MONTHS[d.month - 1]} {d.day}" for d in starts],
            "range_text": week.date_range([first, today_]), "kids": kids}


def refresh_times(cfg):
    """The xbox block's refresh slots as "HH:MM" strings. A `refresh_at` that isn't a list of times means no week so
    far, so the rest of the page still loads."""
    try:
        return week.refresh_slots(cfg["xbox"])
    except (ValueError, TypeError, AttributeError) as err:
        log.warning(f"xbox refresh_at isn’t a list of HH:MM times ({err}); showing no Xbox week so far")
        return []


def read_xbox_state(path):
    """The xbox job's state file as a dict; {} when there is no path, no file, or the file is broken."""
    try:
        return (jsonfile.load(path, {}) or {}) if path else {}
    except ValueError:
        return {}


def xbox_card(cfg, saved, today=None):
    """The page's numbers for one saved week (a data/xbox/<saturday>.json, already loaded): {"week_of", "kids"}. Each
    kid's `total_percent` is against the most-played kid of this week alone; recent() puts both weeks on one scale.
    Pass `today` (a date) for a week under way: a kid then reads "None yet" or "No report yet" with no play, and
    carries `today_text` in place of a daily average. Raises ValueError, KeyError, or TypeError for a file that isn't
    one."""
    window = [datetime.date.fromisoformat(d) for d in saved["window"]]
    weeks = {n: kx.kid_week({"name": n, "usage": u}, window) for n, u in saved["kids"].items()}
    names = [k["name"] for k in cfg["kids"] if k["name"] in weeks]
    names += sorted((n for n in weeks if n not in names), key=str.casefold)
    scale = max((m for w in weeks.values() for _, m in w["games"]), default=0)
    top_total = max((w["total"] for w in weeks.values()), default=0)
    kids = []
    for name in names:
        w = weeks[name]
        kid = {"name": name, "total_minutes": w["total"], "none": not w["total"],
               "total_text": week.minutes_text(w["total"]) if w["total"] else "No Xbox",
               "average_text": f"{week.minutes_text(w['average'])} a day" if w["total"] else None,
               "today_text": None,
               "total_percent": week.bar_percent(w["total"], top_total),
               "games": [{"name": g, "text": week.minutes_text(m), "percent": week.bar_percent(m, scale)}
                         for g, m in w["games"]]}
        if today is not None:
            kid["average_text"] = None
            if not w["total"]:
                kid["total_text"] = "None yet" if any(d["known"] for d in w["days"]) else "No report yet"
            day = next((d for d in w["days"] if d["date"] == today and d["known"]), None)
            if day and day["total"] and len(window) > 1:  # on a one-day week it repeats the total
                kid["today_text"] = f"today {week.minutes_text(day['total'])}"
        kids.append(kid)
    return {"week_of": week.date_range(window), "kids": kids}


def one_scale(*cards):
    """Draw these cards' total bars against the same longest total, so a bar means the same minutes in each."""
    top = max((k["total_minutes"] for card in cards for k in card["kids"]), default=0)
    for card in cards:
        for kid in card["kids"]:
            kid["total_percent"] = week.bar_percent(kid["total_minutes"], top)


def xbox_week(cfg, weeks_dir):
    """The newest saved Xbox week the Saturday email sent, with the same numbers as the email, or None when there is
    none; `sent_on` is the Saturday it went out. A file the refresh wrote (`partial`) is a week still under way, so it
    isn't one. The page never signs in to Microsoft."""
    if not cfg.get("xbox"):
        return None
    for path in sorted(weeks_dir.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json"), reverse=True):
        try:
            saved = jsonfile.load(path)
            if not saved.get("partial"):
                return dict(xbox_card(cfg, saved), sent_on=path.stem)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as err:
            log.warning(f"couldn't read {path}: {type(err).__name__}: {err}")
            return None
    return None


def signin_problem(cfg, text):
    """The banner for an expired Microsoft sign-in; `text` says what it stopped."""
    return {"kind": "xbox_signin", "text": text, "title": "How to fix the Xbox sign-in",
            "intro": f"{cfg.get('fixer') or 'A parent'} needs to sign in to Microsoft again.",
            "steps": [f"On a computer with a screen, run `{kx.LOGIN_COMMAND}` and sign in as the family organizer.",
                      f"If homeroom runs on a server, run `{kx.EXPORT_COMMAND}` on that computer, then redeploy the "
                      "xbox job with `--update-secrets` (for example `lookout deploy <host> --job xbox "
                      "--update-secrets`)."]}


def day_clock(when, now):
    """4:00 PM for a moment today, Sunday 4:00 PM for one on another day."""
    clock = kd.clock12(when)
    return clock if when.date() == now.date() else f"{week.WEEKDAYS[when.weekday()]} {clock}"


def slot_moment(day, slot, tz):
    return datetime.datetime.combine(day, datetime.time.fromisoformat(slot), tzinfo=tz)


def so_far_status(slots, fetched, now, expired, first):
    """(state, line) for how current the week so far is: "fresh" says when it was updated and when the next update
    is; "missed" names the first slot since the last fetch that passed more than SLOT_GRACE ago without one (looking
    back to the week's first day, `first`, so a miss on an earlier day shows); "signin" that the Microsoft sign-in
    expired. The time is the last good fetch, `fetched`, or None when the file doesn't say."""
    updated = f"Updated {day_clock(fetched, now)}" if fetched else None
    if expired:
        return "signin", " ".join(filter(None, [updated and updated + ".",
                                                "The Microsoft sign-in expired, so this isn’t updating."]))
    if fetched:
        for n in range((now.date() - max(first, fetched.date())).days + 1):
            for slot in slots:
                due = slot_moment(max(first, fetched.date()) + datetime.timedelta(days=n), slot, now.tzinfo)
                if due > fetched and now > due + SLOT_GRACE:
                    return "missed", f"{updated}. The {day_clock(due, now)} update didn’t run."
    clock = now.strftime("%H:%M")
    ahead = [s for s in slots if s > clock]
    if not updated:
        return "fresh", None
    return "fresh", updated + (f". Next update {kd.clock12(datetime.time.fromisoformat(ahead[0]))}." if ahead else ".")


def xbox_so_far(cfg, now, weeks_dir, xbox_state_path=None):
    """The week under way as far as the last refresh saw it: {"week_of", "kids", "updated_at", "state", "status",
    "fix"}, or None. Only the file for the week that began on the latest send day counts, so a refresh that stopped
    working never shows an old week as this one, and nothing shows when the xbox block has no `refresh_at` or the
    week's first refresh hasn't run. `status` is so_far_status's line; "fix" is the sign-in steps when that expired."""
    xbox = cfg.get("xbox")
    slots = refresh_times(cfg) if xbox else []
    if not slots:
        return None
    first, send_day = week.in_progress(xbox, now.date())
    path = weeks_dir / f"{send_day.isoformat()}.json"
    try:
        saved = jsonfile.load(path)
        if not saved or not saved.get("partial") or datetime.date.fromisoformat(saved["window"][0]) != first:
            return None
        card = xbox_card(cfg, saved, today=now.date())
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError) as err:
        log.warning(f"couldn't read {path}: {type(err).__name__}: {err}")
        return None
    try:
        fetched = datetime.datetime.fromisoformat(saved["fetched_at"]).astimezone(now.tzinfo)
    except (KeyError, TypeError, ValueError):
        fetched = None
    expired = bool((read_xbox_state(xbox_state_path).get("refresh") or {}).get("signin_expired"))
    card["state"], card["status"] = so_far_status(slots, fetched, now, expired, first)
    card["fix"] = (signin_problem(cfg, "The Microsoft sign-in for Xbox expired, so this week’s Xbox time isn’t updating.")
                   if expired else None)
    return card


def xbox_note(cfg, so_far, now, state):
    """{"text", "late"}: the line under the Xbox section saying when this week's play will show, None once it does.
    It is late when the week's first update was due more than SLOT_GRACE ago and the week still has no file: the
    line then says so, or that the updates wait for the weekly email when that is why."""
    if so_far or not cfg.get("xbox"):
        return None
    slots = refresh_times(cfg)
    if not slots:
        return {"text": f"This week’s play shows here after {cfg['xbox']['send_day']}’s Xbox email.", "late": False}
    first, _ = week.in_progress(cfg["xbox"], now.date())
    due = slot_moment(first, slots[0], now.tzinfo)
    if now <= due + SLOT_GRACE:
        return {"text": f"This week’s play shows here after the {kd.clock12(due)} update.", "late": False}
    if week.pending_week(cfg["xbox"], state, now) is not None:
        return {"text": "This week’s play isn’t here yet: updates wait until the weekly email goes out.", "late": True}
    return {"text": f"The {day_clock(due, now)} update didn’t run, so this week’s play isn’t here yet.", "late": True}


def xbox_problem(cfg, now, xbox_state_path, refresh_note=True):
    """A banner when a run found the Microsoft sign-in expired, else None: the Saturday run's, while the week can still
    be sent, else the refresh's, while the refresh is on and hasn't worked since (unless `refresh_note` is False,
    because the week so far says it itself)."""
    if not cfg.get("xbox"):
        return None
    state = read_xbox_state(xbox_state_path)
    weeks = state.get("weeks") or {}
    if weeks:
        day = max(weeks)
        rec = weeks[day]
        saturday = datetime.date.fromisoformat(day)
        due = datetime.datetime.combine(saturday, week.send_time(cfg["xbox"]), tzinfo=now.tzinfo)
        if not rec.get("sent_at") and rec.get("signin_expired") and now - due <= week.CATCH_UP:
            return signin_problem(cfg, f"The Microsoft sign-in for Xbox expired, so the Xbox email for "
                                       f"{week.date_range(week.window_dates(saturday))} hasn’t gone out.")
    if refresh_note and refresh_times(cfg) and (state.get("refresh") or {}).get("signin_expired"):
        return signin_problem(cfg, "The Microsoft sign-in for Xbox expired, so this week’s Xbox time isn’t updating.")
    return None


def recent(cfg, now, files):
    """The /api/recent payload."""
    so_far = xbox_so_far(cfg, now, files.weeks, files.xbox_state)
    last = xbox_week(cfg, files.weeks)
    if last:
        directly = last["sent_on"] == week.latest_saturday(cfg["xbox"], now.date()).isoformat()
        last["summary"] = f"Last week, {last['week_of']}" if directly else last["week_of"]
    if last and so_far:
        one_scale(last, so_far)
    problem = xbox_problem(cfg, now, files.xbox_state, refresh_note=not (so_far and so_far["fix"]))
    return {"date": now.date().isoformat(),
            "date_text": f"{week.WEEKDAYS[now.weekday()]}, {week.MONTHS[now.month - 1]} {now.day}",
            "required": cfg["required_lessons"],
            "carry_max": (cfg.get("carry_over") or {}).get("max"),
            "kids": [{"key": k["key"], "name": k["name"]} for k in cfg["kids"]],
            "recent": recent_days(cfg, now, files.history),
            "xbox": last,
            "xbox_so_far": so_far,
            "xbox_note": xbox_note(cfg, so_far, now, read_xbox_state(files.xbox_state)),
            "problems": [problem] if problem else []}


# ---- The server ----

def build(port, *, files=FILES, config=kd.load_config, services=kd.Duolingo, clock=datetime.datetime.now):
    """The HTTP server on 127.0.0.1:`port` (0 picks a free one), not yet serving."""
    lock = threading.Lock()  # two pages asking at once share one Duolingo read: the second gets the fresh cache

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if not self._local():
                return self._send(403, {"error": "this page answers only on localhost"})
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if path not in ("/api/today", "/api/recent"):
                return self._send(404, {"error": "not found"})
            try:
                try:
                    cfg = config()
                except SystemExit as stop:
                    log.error(f"settings: {stop.code}")
                    return self._send(500, {"error": SETTINGS_ERROR})
                if path == "/api/recent":
                    now = clock(ZoneInfo(cfg["timezone"]))
                    return self._send(200, recent(cfg, now, files))
                with lock:  # the state and the clock are read inside, so a request that waited here sees a fresh cache
                    try:
                        state = jsonfile.load(files.state, {})
                    except ValueError as err:
                        log.error(f"{files.state} isn't valid JSON ({err})")
                        return self._send(500, {"error": READ_ERROR})
                    now = clock(ZoneInfo(cfg["timezone"]))
                    body = today(cfg, state, now, services(cfg), cache=files.cache, history_path=files.history)
                return self._send(200, body)
            except Exception:
                log.exception("request failed")
                return self._send(500, {"error": READ_ERROR})

        def _local(self):
            return self.headers.get("Host") in (f"localhost:{self.server.server_port}",
                                                f"127.0.0.1:{self.server.server_port}")

        def _send(self, status, body, kind="application/json"):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.read_lock = lock
    return server


def run(port=None):
    """`homeroom dashboard`: serve until interrupted. Returns the exit code."""
    port = port or PORT
    with joblog.stamped():
        server = build(port)
        log.info(f"serving http://localhost:{port}/")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    return 0
