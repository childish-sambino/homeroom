"""The family dashboard: a read-only page that answers "did the kids do their lessons today" at a glance.

It shows, top to bottom: the day's answer in a sentence and a row per kid (new language lessons toward the day's
goal, minutes by subject, streak, and whether the evening push went out, counted the same way as the daily email and
`homeroom duolingo lessons`), collapsible steps for any sign-in the fixer has to redo, the last three weeks of lessons
and minutes from data/history.jsonl (three rows that start on the weekly email's send day), and the Xbox minutes of
the last week the Saturday email sent (data/xbox/), with a note when the Microsoft sign-in expired. Nothing on the page sends email or changes a setting, and the server has no POST
route.

The page is one file, homeroom/dashboard.html, and asks two endpoints. /api/today reads Duolingo, so its answer is
kept in data/dashboard-cache.json for 2 minutes. Each refresh reads one small request per kid (courses and streak)
plus the day's time, and the large course read only when that kid's language XP moved since the last full read, on
the day's first read, or when the last full read is 15 minutes old. That rests on the rule the evening push uses: a
lesson always earns language XP, and the age cap covers Duolingo's lagging per-level counts. The
reads run side by side and stop waiting after DEADLINE seconds, and a kid that didn't answer shows a problem while
the others still show. /api/recent reads only files.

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
from homeroom import week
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
    """9 PM for 9:00 PM, else 9:30 PM."""
    return f"{when.hour % 12 or 12} {'AM' if when.hour < 12 else 'PM'}" if not when.minute else kd.clock12(when)


def push_text(cfg, state, kid, live_state, now):
    """Whether the evening push went out or is still to come, for a kid the afternoon email showed short; None for
    any other kid, or when follow-ups are off. A push that went out is mentioned only while the count is at the goal,
    so the note never contradicts the count."""
    follow = state.get("follow_up") or {}
    entry = (follow.get("kids") or {}).get(kid["key"]) if follow.get("date") == now.date().isoformat() else None
    if not cfg.get("follow_up_until") or entry is None:
        return None
    name = kid["name"]
    if entry.get("pushed"):
        return f"Pushed when {name} finished after the email" if live_state == "done" else None
    if live_state == "togo" and kd.follow_ups_open(cfg, state, now):
        return f"Push when {name} finishes, until {short_clock(kd.clock(cfg['follow_up_until']))}"
    return None


def kid_today(kid, base, measure, read, cfg, state, now):
    """(the kid's card, the kid's kid_result). `read` is the kid's (snapshot, summary) or KidError, None without one.
    Nothing here changes `base` or `measure`."""
    tz, day, required = now.tzinfo, now.date().isoformat(), cfg["required_lessons"]
    error = read if isinstance(read, KidError) else None
    current, summary = (None, None) if read is None or error else read
    levels = None
    if current is not None and base is not None:
        current = dict(current, at=now.isoformat())
        m = copy.deepcopy(measure) if measure is not None else kd.new_measure(base, day, tz)
        if summary is not None:
            kd.advance(m, current["courses"], summary["seconds"])
        r = kd.kid_result(kid, base, current, summary, tz, day, measured=m if summary is not None else None)
        levels = kd.count_lessons(base, current)[1]
    else:
        r = kd.kid_result(kid, base, None, None, tz, day)
    r["error"] = error
    live = kd.kid_state(r, required)
    lessons = r["lessons"]
    count_text = None
    if lessons is not None:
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
    streak = r["streak"]
    card = {
        "key": kid["key"], "name": kid["name"], "title": r["title"], "state": live,
        "status": status, "lessons": lessons, "required": required,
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
            "state": "unknown", "status": status, "lessons": None, "required": required, "count_text": None,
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


def today(cfg, state, now, svc, cache=DASHBOARD_CACHE, deadline=DEADLINE):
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
                "fixes": [] if early else [count_fix(fixer)], "message": message, "message_problem": not early}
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
    cards, results = [], []
    for kid in cfg["kids"]:
        card, r = kid_today(kid, baseline["kids"].get(kid["key"]), measures.get(kid["key"]), reads.get(kid["key"]),
                            cfg, state, now)
        cards.append(card)
        results.append(r)
    outage = bool(results) and all(r["error"] is not None and not r["error"].token for r in results)
    if outage:
        verdict = (f"Couldn’t reach Duolingo at {kd.clock12(now)}, so today’s lessons can’t be counted. "
                   "It tries again in about 2 minutes.")
        verdict_state = "unknown"
    else:
        verdict = kd.verdict(kd.ordered(results, required), required)
        states = {card["state"] for card in cards}
        verdict_state = "done" if states == {"done"} else "togo" if "togo" in states else "unknown"
    last_good = now.isoformat()
    check_text = f"Last check {kd.clock12(now)}"
    if outage:
        check_text = f"Duolingo didn’t answer at {kd.clock12(now)}"
        try:
            last_good = cached["last_good_at"]
            before = datetime.datetime.fromisoformat(last_good).astimezone(now.tzinfo)
            check_text = f"Last good check {kd.clock12(before)}; Duolingo didn’t answer at {kd.clock12(now)}"
        except (KeyError, TypeError, ValueError):
            last_good = None
    fixes = [token_fix(kid, fixer) for kid, card in zip(cfg["kids"], cards)
             if (card["problem"] or {}).get("kind") == "token"]
    payload = {"date": day, "date_text": date_text, "required": required, "checked_at": now.isoformat(),
               "checked_text": kd.clock12(now), "check_text": check_text, "check_ok": not outage,
               "verdict": verdict, "verdict_state": verdict_state, "kids": cards, "fixes": fixes, "message": None,
               "message_problem": False}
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
    kid in config order."""
    required, today_ = cfg["required_lessons"], now.date()
    block = cfg.get("weekly") or {"send_day": "Saturday"}
    first = week.latest_saturday(block, today_) - datetime.timedelta(days=7 * (RECENT_WEEKS - 1))
    days = [first + datetime.timedelta(days=n) for n in range(7 * RECENT_WEEKS)]
    past = [d for d in days if d < today_]
    rows = dw.load_rows(history_path, past)
    kids = []
    for kid in cfg["kids"]:
        w = dw.kid_week(kid, rows.get(kid["key"], {}), past, required)
        by_date = {d["date"]: d for d in w["days"]}
        cells = []
        for d in days:
            cell = {"date": d.isoformat(), "label": f"{week.day_label(d)}, {week.MONTHS[d.month - 1]} {d.day}",
                    "when": "past" if d < today_ else "today" if d == today_ else "future",
                    "lessons": None, "goal": None, "minutes": None}
            if d in by_date:
                cell["lessons"], cell["minutes"] = by_date[d]["lessons"], by_date[d]["minutes"]
                if cell["lessons"] is not None:
                    cell["goal"] = cell["lessons"] >= required
            cells.append(cell)
        timed = [c["minutes"] for c in cells if c["minutes"] is not None]
        if w["known_days"] == 0:
            summary = "No days recorded yet"
        else:
            summary = f"Goal met {w['goal_days']} of {w['known_days']} days"
            if timed:
                summary += f" · {round(sum(timed) / len(timed))} min a day"
        kids.append({"key": kid["key"], "name": kid["name"], "title": w["title"], "summary": summary, "days": cells})
    starts = [first + datetime.timedelta(days=7 * n) for n in range(RECENT_WEEKS)]
    return {"weekdays": [week.WEEKDAYS[(first.weekday() + i) % 7][:2] for i in range(7)],
            "week_starts": [f"{week.MONTHS[d.month - 1]} {d.day}" for d in starts],
            "range_text": week.date_range([first, today_]), "kids": kids}


def xbox_week(cfg, weeks_dir):
    """The newest saved Xbox week, with the same numbers as the Saturday email, or None when there is none. The
    current week isn't stored until the Saturday run fetches it, and the page never signs in to Microsoft."""
    if not cfg.get("xbox"):
        return None
    saved_files = sorted(weeks_dir.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json"))
    if not saved_files:
        return None
    try:
        saved = jsonfile.load(saved_files[-1])
        window = [datetime.date.fromisoformat(d) for d in saved["window"]]
        weeks = {n: kx.kid_week({"name": n, "usage": u}, window) for n, u in saved["kids"].items()}
    except (ValueError, KeyError, TypeError, OSError) as err:
        log.warning(f"couldn't read {saved_files[-1]}: {type(err).__name__}: {err}")
        return None
    names = [k["name"] for k in cfg["kids"] if k["name"] in weeks]
    names += sorted((n for n in weeks if n not in names), key=str.casefold)
    scale = max((m for w in weeks.values() for _, m in w["games"]), default=0)
    top_total = max((w["total"] for w in weeks.values()), default=0)
    kids = []
    for name in names:
        w = weeks[name]
        kids.append({"name": name,
                     "total_text": week.minutes_text(w["total"]) if w["total"] else "No Xbox",
                     "average_text": f"{week.minutes_text(w['average'])} a day" if w["total"] else None,
                     "total_percent": week.bar_percent(w["total"], top_total),
                     "games": [{"name": g, "text": week.minutes_text(m), "percent": week.bar_percent(m, scale)}
                               for g, m in w["games"]]})
    return {"week_of": week.date_range(window), "kids": kids}


def xbox_problem(cfg, now, xbox_state_path):
    """A banner when the Saturday run found the Microsoft sign-in expired and the week can still be sent, else None."""
    if not cfg.get("xbox"):
        return None
    try:
        weeks = (jsonfile.load(xbox_state_path, {}) or {}).get("weeks") or {}
    except ValueError:
        return None
    if not weeks:
        return None
    day = max(weeks)
    rec = weeks[day]
    if rec.get("sent_at") or not rec.get("signin_expired"):
        return None
    saturday = datetime.date.fromisoformat(day)
    due = datetime.datetime.combine(saturday, week.send_time(cfg["xbox"]), tzinfo=now.tzinfo)
    if now - due > week.CATCH_UP:
        return None
    fixer = cfg.get("fixer")
    return {"kind": "xbox_signin",
            "text": f"The Microsoft sign-in for Xbox expired, so the Xbox email for "
                    f"{week.date_range(week.window_dates(saturday))} hasn’t gone out.",
            "title": "How to fix the Xbox sign-in",
            "intro": f"{fixer or 'A parent'} needs to sign in to Microsoft again.",
            "steps": [f"On a computer with a screen, run `{kx.LOGIN_COMMAND}` and sign in as the family organizer.",
                      f"If homeroom runs on a server, run `{kx.EXPORT_COMMAND}` on that computer, then redeploy the "
                      "xbox job with `--update-secrets` (for example `lookout deploy <host> --job xbox "
                      "--update-secrets`)."]}


def recent(cfg, now, files):
    """The /api/recent payload."""
    problem = xbox_problem(cfg, now, files.xbox_state)
    return {"date": now.date().isoformat(),
            "date_text": f"{week.WEEKDAYS[now.weekday()]}, {week.MONTHS[now.month - 1]} {now.day}",
            "required": cfg["required_lessons"],
            "kids": [{"key": k["key"], "name": k["name"]} for k in cfg["kids"]],
            "recent": recent_days(cfg, now, files.history),
            "xbox": xbox_week(cfg, files.weeks),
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
                    body = today(cfg, state, now, services(cfg), cache=files.cache)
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
