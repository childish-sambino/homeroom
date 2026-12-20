"""Email a daily Duolingo progress check for each kid.

At send_at (1:55 PM by default) the job emails a short status per kid: whether they've finished the day's new
language lessons, language XP, other subjects' XP, minutes, and streak. The email is HTML with a plain-text part,
a verdict line first, then a status row per kid and a details section per kid. Who the kids are, their language
courses, the recipients, the send time, and `fixer` (the parent who runs the token command, optional) live in
data/config.json (gitignored).

A lesson counts when it moves the kid's progress score for their language course: one for each finished session on a
level (a skill, story, or unit review, never a chest), plus one when a level turns legendary (purple). Replaying a
finished level or the practice hub doesn't move it. Passing means at least required_lessons new ones since the
day's baseline.

lookout only runs interval agents, so the agent runs every 5 minutes and this module decides what to do:
  - First run of a new local day: snapshot every kid (language score and each course's XP) as the day's baseline.
    The previous day's totals (new snapshot minus old baseline) go to data/history.jsonl, one row per kid that
    answered both times. A kid that didn't answer is retried every 30 minutes until the email goes out.
  - At or after send_at, once a day: take current snapshots, build the email, and send it, even when some or all of
    the kids' data couldn't be fetched.
  - Otherwise: exit without touching the network.
State is data/state.json. A kid whose token is missing or rejected doesn't stop the others; the email says
that kid's sign-in expired and shows the steps and command to refresh it. A rejected or missing Gmail password
stops the day's sends (the run fails, which pushes once) so the 5-minute runs don't repeat the whole fetch all
afternoon.

Keychain items:
    duolingo-token-<key>   the kid's Duolingo jwt_token cookie value (one per kid in the config). Copy the value,
                           then run token_hint(key)'s command; the prompt form of `security -w` cuts input at 128
                           characters and a token is about 145.
    gmail-app-password     an app password for the config's "from" address (`lookout`'s store_hint prompt works)

Usage:
    .venv/bin/python -I -m homeroom duolingo             # what the launchd agent runs
    .venv/bin/python -I -m homeroom duolingo --dry-run   # fetch and print the subject and plain-text part at any
                                                         # time; send nothing, save no state
    .venv/bin/python -I -m homeroom duolingo --now       # send now, whatever the time or whether it already went
    .venv/bin/lookout install duolingo                   # run every 5 minutes via launchd
"""

import base64
import datetime
import html
import http.client
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from lookout import joblog, jsonfile, keychain

from homeroom.config import load_config
from homeroom.mail import (FIX_PANEL, FONT, INK, MONO, NUDGE_AMBER, PATH_GREEN, SLATE, TRACK, MailAttempted,
                           MailRejected, page_html, send_mail, td)
from homeroom.paths import DUOLINGO_JOB, DUOLINGO_LOG, HISTORY, STATE
from homeroom.retry import KidError, Transient, with_retries

log = joblog.get(__name__)

API = "https://www.duolingo.com"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
LATE_AFTER = datetime.timedelta(minutes=30)  # a baseline taken after 00:30 may miss the day's first lessons
RETRY_EVERY = datetime.timedelta(minutes=30)  # between tries at a kid's missing baseline
OTHER_SUBJECTS = ("chess", "math", "music")  # listed first, in this order, when they have XP


def token_hint(key):
    """The command that stores a kid's token. On a Mac it reads the clipboard, since `security -w` with no value
    prompts and the prompt truncates at 128 characters, which breaks a JWT. Elsewhere it's lookout's own command."""
    if sys.platform == "darwin":
        return f'security add-generic-password -U -a "$USER" -s duolingo-token-{key} -w "$(pbpaste)"'
    return keychain.store_hint(f"duolingo-token-{key}")


# ---- Duolingo ----

def user_id(token):
    """The `sub` claim of a JWT. The signature isn't checked; the API does that."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(claims["sub"])
    except (IndexError, ValueError, KeyError, TypeError):
        raise KidError("the Duolingo token isn't a JWT with a user id; store a fresh one", token=True) from None


def progress_score(course):
    """Finished sessions on every level but chests, plus one for each level that has turned legendary."""
    score = 0
    for section in course.get("pathSectioned") or []:
        for unit in section.get("units") or []:
            for level in unit.get("levels") or []:
                if level.get("type") == "chest":
                    continue
                score += int(level.get("finishedSessions") or 0)
                if level.get("state") == "legendary":
                    score += 1
    return score


def streak_days(value):
    if isinstance(value, dict):
        value = value.get("length")
    return int(value) if isinstance(value, (int, float)) else 0


def build_snapshot(user, course, language_course):
    courses = {c["id"]: {"subject": c.get("subject") or "language", "xp": int(c.get("xp") or 0), "title": c.get("title")}
               for c in user.get("courses") or [] if c.get("id")}
    return {
        "score": progress_score(course),
        "streak": streak_days(user.get("streak")),
        "language_title": (courses.get(language_course) or {}).get("title"),
        "courses": courses,
    }


class Duolingo:
    def __init__(self, cfg, sleep=time.sleep):
        self.cfg = cfg
        self.sleep = sleep

    def _get(self, kid, path):
        try:
            token = keychain.secret(f"duolingo-token-{kid['key']}")
        except keychain.SecretError:
            raise KidError(f"no Duolingo token in the Keychain for {kid['name']}", token=True) from None
        url = API + path.replace("{id}", user_id(token))
        endpoint = path.split("?")[0].split("/")[-1]
        what = f"{kid['key']} {'user' if endpoint == '{id}' else endpoint}"
        return with_retries(lambda: self._once(url, token), what, sleep=self.sleep)

    @staticmethod
    def _once(url, token):
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT,
                                                       "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                raise KidError("Duolingo rejected the token", token=True) from None
            if err.code == 429 or err.code >= 500:
                after = err.headers.get("Retry-After") if err.headers else None
                raise Transient(f"HTTP {err.code}", float(after) if after and after.isdigit() else None) from None
            raise KidError(f"Duolingo answered HTTP {err.code}") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError, ConnectionError,
                http.client.HTTPException) as err:
            raise Transient(type(err).__name__) from None
        except ValueError:
            raise KidError("Duolingo sent something that isn't JSON") from None

    def snapshot(self, kid):
        user = self._get(kid, "/2023-05-23/users/{id}?fields=courses,streak,username")
        course = self._get(kid, f"/2017-06-30/users/{{id}}/courses/{kid['language_course']}")
        return build_snapshot(user, course, kid["language_course"])

    def day_summary(self, kid, day):
        query = urllib.parse.urlencode({"startDate": day, "endDate": day, "timezone": self.cfg["timezone"]})
        data = self._get(kid, f"/2017-06-30/users/{{id}}/xp_summaries?{query}")
        rows = data.get("summaries") or []
        return {"xp": sum(int(r.get("gainedXp") or 0) for r in rows),
                "seconds": sum(int(r.get("totalSessionTime") or 0) for r in rows)}


# ---- Totals ----

def xp_diff(base, current):
    """XP gained per course and per subject between two snapshots. A course missing from the baseline counts whole."""
    by_course, by_subject = {}, {}
    for course_id, course in current["courses"].items():
        gained = max(0, course["xp"] - (base["courses"].get(course_id) or {}).get("xp", 0))
        if gained:
            by_course[course_id] = gained
            by_subject[course["subject"]] = by_subject.get(course["subject"], 0) + gained
    return by_course, by_subject


def is_late(snapshot, day, tz):
    taken = datetime.datetime.fromisoformat(snapshot["at"]).astimezone(tz)
    midnight = datetime.datetime.combine(datetime.date.fromisoformat(day), datetime.time(), tzinfo=tz)
    return taken - midnight > LATE_AFTER


def history_rows(day, cfg, old, new, tz):
    """One row per kid for the day `old` (a baseline) covered: `new` is the snapshot taken as that day ended."""
    rows = []
    for kid in cfg["kids"]:
        before, after = old["kids"].get(kid["key"]), new.get(kid["key"])
        if not before or not after:
            continue
        by_course, by_subject = xp_diff(before, after)
        rows.append({"date": day, "kid": kid["key"], "new_lessons": max(0, after["score"] - before["score"]),
                     "xp_by_course": by_course, "xp_by_subject": by_subject, "partial": is_late(before, day, tz)})
    return rows


# ---- Email ----

STATE_COLORS = {"done": PATH_GREEN, "togo": NUDGE_AMBER, "unknown": SLATE}
LANGUAGE_NAMES = {"ES": "Spanish", "JA": "Japanese", "FR": "French", "DE": "German", "IT": "Italian",
                  "PT": "Portuguese", "KO": "Korean", "ZH": "Chinese", "RU": "Russian", "AR": "Arabic"}


def course_title(course_id):
    """A language's name from a course id like DUOLINGO_ES_EN; the id itself when it isn't a known one."""
    parts = (course_id or "").split("_")
    if len(parts) == 3 and parts[0] == "DUOLINGO" and parts[1] in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[parts[1]]
    return course_id or None


def clean_title(title):
    """A course title with its whitespace (newlines included) collapsed, since it comes from the API and lands in
    the subject line."""
    return " ".join(str(title or "").split()) or None


def clock12(when):
    return f"{when.hour % 12 or 12}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}"


def kid_result(kid, base, current, summary, tz, day):
    """What the email says about one kid. `base` and `current` are snapshots; either can be None after a failure.
    `lessons` is None when the count is unknown. `late_at` is set when the baseline came late, which makes
    `lessons` a lower bound. `extra_rows` are (label, value, style) rows the email adds after Streak."""
    result = {"name": kid["name"], "key": kid["key"], "error": None, "lessons": None, "xp": {}, "minutes": None,
              "streak": None, "title": clean_title(course_title(kid.get("language_course"))), "late_at": None, "extra_rows": []}
    if current is None:
        return result
    result["streak"] = current["streak"]
    result["title"] = clean_title(current["language_title"]) or result["title"]
    if summary is not None:
        result["minutes"] = round(summary["seconds"] / 60)
    if base is None:
        return result
    result["lessons"] = max(0, current["score"] - base["score"])
    result["xp"] = xp_diff(base, current)[1]
    if is_late(base, day, tz):
        result["late_at"] = clock12(datetime.datetime.fromisoformat(base["at"]).astimezone(tz))
    return result


def kid_state(r, required):
    if r["lessons"] is None:
        return "unknown"
    return "done" if r["lessons"] >= required else "togo"


def ordered(results, required):
    """Kids still to go (most remaining first), then the ones that can't be told, then the ones that are done."""
    rank = {"togo": 0, "unknown": 1, "done": 2}

    def key(r):
        state = kid_state(r, required)
        return rank[state], (r["lessons"] - required if state == "togo" else 0)

    return sorted(results, key=key)


def join_names(items):
    items = list(items)
    return " and ".join(items) if len(items) <= 2 else ", ".join(items[:-1]) + ", and " + items[-1]


def lessons_phrase(n, title):
    return f"{n} {title + ' ' if title else ''}lesson{'' if n == 1 else 's'}"


def remaining(r, required):
    """The lessons a kid still needs. After a late baseline the count is a lower bound, so this is an upper bound."""
    return f"{'up to ' if r['late_at'] else ''}{lessons_phrase(required - r['lessons'], r['title'])}"


def state_word(r, required):
    state = kid_state(r, required)
    return {"done": "Done", "unknown": "Can’t tell"}.get(state) or f"{required - r['lessons']} to go"


def unknown_reason(r):
    """Why a kid's count is missing, in words for both parents. The real error text goes only in the log."""
    name = r["name"]
    if r["error"] is not None and r["error"].token:
        return f"{name}’s Duolingo sign-in expired, so today’s lessons can’t be counted. Ask {name}, or check the app."
    if r["error"] is not None:
        return f"Couldn’t reach Duolingo for {name} at this check."
    return f"{name}’s lessons weren’t tracked from the start of today, so they can’t be counted."


def caveat(r):
    if r["lessons"] is None:
        return unknown_reason(r)
    return f"Lessons before {r['late_at']} weren’t seen." if r["late_at"] else None


def verdict(rows, required):
    states = {s: [r for r in rows if kid_state(r, required) == s] for s in ("togo", "unknown", "done")}
    if not states["togo"] and not states["unknown"]:
        return "Everyone finished today’s lessons."
    parts = [f"{r['name']} {'may still need' if r['late_at'] else 'still needs'} {remaining(r, required)}."
             for r in states["togo"]]
    if not states["togo"] and states["done"]:
        parts.append(f"{join_names(r['name'] for r in states['done'])} finished today’s lessons.")
    for r in states["unknown"]:
        name = r["name"]
        if r["error"] is not None and r["error"].token:
            parts.append(f"{name}’s sign-in expired, so {name}’s lessons can’t be counted.")
        elif r["error"] is not None:
            parts.append(f"Couldn’t reach Duolingo for {name}, so {name}’s lessons can’t be counted.")
        else:
            parts.append(f"{name}’s lessons can’t be counted today.")
    return " ".join(parts)


def subject_line(rows, required, day):
    states = {s: [r for r in rows if kid_state(r, required) == s] for s in ("togo", "unknown", "done")}
    prefix = f"{day:%a}: "
    if states["togo"]:
        togo = states["togo"]
        if len(togo) == 1:
            return f"{prefix}Nudge {togo[0]['name']}, {remaining(togo[0], required)} left"
        return f"{prefix}Nudge {join_names(r['name'] for r in togo)}"
    if states["unknown"]:
        unchecked = f"{join_names(r['name'] for r in states['unknown'])} unchecked"
        if not states["done"]:
            return prefix + unchecked
        return f"{prefix}{join_names(r['name'] for r in states['done'])} done, {unchecked}"
    return f"{prefix}All {len(rows)} done with Duolingo"


def detail_rows(r):
    """(label, value, style) rows for a kid's details; style is "plain", "muted", or "flag" (an amber line)."""
    rows = []
    language_xp = r["xp"].get("language", 0)
    title = r["title"] or "language"
    if r["lessons"] is not None:
        count = f"{'at least ' if r['late_at'] and r['lessons'] else ''}{r['lessons']} new lesson{'' if r['lessons'] == 1 else 's'}"
        rows.append((r["title"] or "Language", f"{language_xp} XP, {count}", "plain"))
    others = [s for s in OTHER_SUBJECTS if r["xp"].get(s)]
    others += sorted(s for s in r["xp"] if s != "language" and s not in OTHER_SUBJECTS and r["xp"][s])
    if others:
        rows.append(("Also", ", ".join(f"{s.capitalize()} {r['xp'][s]} XP" for s in others), "muted"))
        top = max(others, key=lambda s: r["xp"][s])
        if r["xp"][top] > language_xp:
            rows.append(("", f"More {top} than {title} today", "flag"))
    if r["minutes"] is not None:
        rows.append(("On Duolingo", f"{r['minutes']} min", "plain"))
    if r["streak"] is not None:
        rows.append(("Streak", f"{r['streak']} day{'' if r['streak'] == 1 else 's'}", "muted"))
    return rows + r["extra_rows"]


def fix_steps(name):
    return [f"Sign {name} in at duolingo.com in an Incognito window.",
            "Open DevTools, then Application, then Cookies.",
            "Copy the value of jwt_token.",
            "Run this in Terminal:"]


def fix_title(r, fixer):
    return f"{fixer + ': t' if fixer else 'T'}o fix {r['name']}’s sign-in"


def build_text(rows, required, fixer, headline):
    lines = [headline, "", "STATUS"]
    for r in rows:
        language = f", {r['title']}" if r["title"] else ""
        lines.append(f"{r['name']}{language}: {state_word(r, required)}")
        if caveat(r):
            lines.append(f"  {caveat(r)}")
    for r in rows:
        details = detail_rows(r)
        if details:
            lines += ["", r["name"].upper()]
            for label, value, style in details:
                lines.append(f"  {label}: {value}" if style != "flag" else f"  {value}")
    for r in rows:
        if r["error"] is not None and r["error"].token:
            lines += ["", fix_title(r, fixer).upper()]
            lines += [f"  {i}. {step}" for i, step in enumerate(fix_steps(r["name"]), 1)]
            lines.append(f"  {token_hint(r['key'])}")
    return "\n".join(lines) + "\n"


def track_html(r, required):
    """The lesson track: a pip per required lesson, filled for each counted one, then +N for extras."""
    known = r["lessons"] is not None
    filled = min(r["lessons"], required) if known else 0
    pips = []
    for i in range(required):
        if i < filled:
            look = f"background:{PATH_GREEN};border:1px solid {PATH_GREEN}"
        else:
            look = f"border:1px solid {TRACK}"
        pip = (f'<td width="12" height="12" style="width:12px;height:12px;{look};border-radius:7px;font-family:{FONT};'
               f'font-size:10px;line-height:12px;text-align:center;color:{SLATE}">{"?" if not known else "&nbsp;"}</td>')
        pips.append(pip)
    cells = '<td width="4" style="width:4px;font-size:0;line-height:0">&nbsp;</td>'.join(pips)
    extra = ""
    if known and r["lessons"] > required:
        extra = td(f"padding-left:6px;font-size:14px;font-weight:600;color:{PATH_GREEN};white-space:nowrap",
                    f"+{r['lessons'] - required}")
    return ('<table role="presentation" aria-hidden="true" cellpadding="0" cellspacing="0" border="0"><tr>'
            f"{cells}{extra}</tr></table>")


def status_html(rows, required):
    out = []
    for r in rows:
        note = caveat(r)
        state = kid_state(r, required)
        bottom = "2px" if note else "12px"
        language = f'<div style="font-size:14px;line-height:20px;color:{SLATE}">{html.escape(r["title"])}</div>' if r["title"] else ""
        out.append(
            "<tr>"
            + td(f"padding:12px 8px {bottom} 0;border-top:1px solid {TRACK};vertical-align:middle",
                  f'<div style="font-size:17px;line-height:22px;font-weight:600">{html.escape(r["name"])}</div>{language}')
            + td(f"padding:12px 8px {bottom} 0;border-top:1px solid {TRACK};vertical-align:middle", track_html(r, required))
            + td(f"padding:12px 0 {bottom} 0;border-top:1px solid {TRACK};vertical-align:middle;text-align:right;"
                  f"font-size:15px;font-weight:600;white-space:nowrap;color:{STATE_COLORS[state]}", html.escape(state_word(r, required)))
            + "</tr>")
        if note:
            out.append("<tr>" + td(f"padding:0 0 12px 0;font-size:14px;line-height:20px;color:{SLATE}",
                                    html.escape(note), 'colspan="3" ') + "</tr>")
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="border-collapse:collapse;border-bottom:1px solid {TRACK}">{"".join(out)}</table>')


def details_html(rows):
    out = []
    for r in rows:
        details = detail_rows(r)
        if not details:
            continue
        out.append("<tr>" + td(f"padding:20px 0 4px 0;font-size:15px;line-height:20px;font-weight:600",
                                html.escape(r["name"]), 'colspan="2" ') + "</tr>")
        for label, value, style in details:
            if style == "flag":
                out.append("<tr>" + td(f"padding:0 0 4px 0;font-size:14px;line-height:20px;color:{NUDGE_AMBER}",
                                        html.escape(value), 'colspan="2" ') + "</tr>")
                continue
            color = f";color:{SLATE}" if style == "muted" else ""  # plain rows inherit, so dark mode keeps them legible
            out.append("<tr>" + td(f"padding:2px 12px 2px 0;font-size:14px;line-height:20px{color}", html.escape(label))
                       + td(f"padding:2px 0;font-size:14px;line-height:20px;text-align:right{color}", html.escape(value))
                       + "</tr>")
    if not out:
        return ""
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
            f'{"".join(out)}</table>')


def fix_html(rows, fixer):
    panels = []
    for r in rows:
        if r["error"] is None or not r["error"].token:
            continue
        steps = "".join(f'<li style="margin:0 0 4px 0">{html.escape(step)}</li>' for step in fix_steps(r["name"]))
        command = (f'<div style="overflow-x:auto;white-space:nowrap;border:1px solid {TRACK};padding:8px 10px;'
                   f'font-family:{MONO};font-size:12px;line-height:18px;color:{INK}">{html.escape(token_hint(r["key"]))}</div>')
        body = (f'<div style="font-size:15px;line-height:20px;font-weight:600;margin:0 0 8px 0">{html.escape(fix_title(r, fixer))}</div>'
                f'<ol style="margin:0 0 8px 0;padding:0 0 0 20px">{steps}</ol>{command}')
        panels.append(
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="table-layout:fixed;margin-top:20px;background-color:{FIX_PANEL}"><tr>'
            + td(f"padding:14px 16px;font-size:14px;line-height:20px;color:{INK}", body) + "</tr></table>")
    return "".join(panels)


def build_html(rows, required, fixer, headline):
    return page_html(headline, f"{status_html(rows, required)}\n{details_html(rows)}\n{fix_html(rows, fixer)}")


def build_email(results, required, day, fixer=None):
    """(subject, plain text, html) for the day's check. `day` is the local date; `fixer` names the parent who runs
    the token command, or None to address the fix steps generically."""
    rows = ordered(results, required)
    headline = verdict(rows, required)
    return (subject_line(rows, required, day), build_text(rows, required, fixer, headline),
            build_html(rows, required, fixer, headline))


# ---- The run ----

class Live:
    """What tick() uses to reach the outside world."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.duolingo = Duolingo(cfg)

    def snapshot(self, kid):
        return self.duolingo.snapshot(kid)

    def day_summary(self, kid, day):
        return self.duolingo.day_summary(kid, day)

    def send(self, subject, text, html_body):
        send_mail(self.cfg, subject, text, html_body)


def snapshot_all(kids, svc, now):
    """Snapshots by kid key for the kids that answered. Each gets an `at` time."""
    snaps = {}
    for kid in kids:
        try:
            snaps[kid["key"]] = dict(svc.snapshot(kid), at=now.isoformat())
        except KidError as err:
            log.warning(f"{kid['key']}: {err}")
    return snaps


def send_time(cfg):
    return datetime.datetime.strptime(cfg["send_at"], "%H:%M").time()


def tick(cfg, paths, now, svc, *, force=False, dry_run=False):
    """One run. Returns the email's plain text when one was built, else None. A dry run always builds one."""
    state_path, history_path = paths
    tz = now.tzinfo
    today = now.date().isoformat()
    state = jsonfile.load(state_path, {})
    baseline = state.get("baseline")
    due = force or dry_run or (now.time() >= send_time(cfg) and state.get("sent") != today
                               and state.get("mail_failed") != today)
    rollover = not baseline or baseline.get("date") != today
    missing = [] if rollover else [k for k in cfg["kids"] if k["key"] not in baseline["kids"]]
    last_try = state.get("retried")
    retry = bool(missing) and state.get("sent") != today and (
        not last_try or now - datetime.datetime.fromisoformat(last_try) >= RETRY_EVERY)
    if not (rollover or retry or due):
        return None

    def save():
        if not dry_run:
            jsonfile.save(state_path, state, indent=None)

    if rollover:
        snaps = snapshot_all(cfg["kids"], svc, now)
        if baseline:
            rows = history_rows(baseline["date"], cfg, baseline, snaps, tz)
            if not dry_run and rows:
                history_path.parent.mkdir(parents=True, exist_ok=True)
                with history_path.open("a") as out:
                    out.writelines(json.dumps(row, sort_keys=True) + "\n" for row in rows)
            log.info(f"{'would record' if dry_run else 'recorded'} {len(rows)} history rows for {baseline['date']}")
        baseline = state["baseline"] = {"date": today, "taken_at": now.isoformat(), "kids": snaps}
        state["retried"] = now.isoformat()
        save()
        log.info(f"took the baseline for {today} ({len(snaps)} of {len(cfg['kids'])} kids)")
        if due and not (force or dry_run) and now.time() >= send_time(cfg):
            # The day's first run came after send_at (a fresh install, or a Mac asleep since before midnight), so
            # every kid would read 0 lessons. Skip today's email instead of sending a meaningless one.
            state["sent"] = today
            save()
            log.info(f"baseline came after {cfg['send_at']}, so no email today")
            return None
    elif retry:
        snaps = snapshot_all(missing, svc, now)
        baseline["kids"].update(snaps)
        state["retried"] = now.isoformat()
        save()
        log.info(f"took {len(snaps)} of {len(missing)} missing baselines")
    if not due:
        return None
    return send_digest(cfg, state, baseline, now, svc, force=force, dry_run=dry_run, save=save)


def send_digest(cfg, state, baseline, now, svc, *, force, dry_run, save):
    tz, today = now.tzinfo, now.date().isoformat()
    results, filled = [], False
    for kid in cfg["kids"]:
        try:
            current = dict(svc.snapshot(kid), at=now.isoformat())
            summary = svc.day_summary(kid, today)
        except KidError as err:
            log.warning(f"{kid['key']}: {err}")
            result = kid_result(kid, None, None, None, tz, today)
            result["error"] = err
            results.append(result)
            continue
        base = baseline["kids"].get(kid["key"])
        if base is None:  # its baseline failed earlier; start it now so the next day isn't blank too
            baseline["kids"][kid["key"]], filled = current, True
        results.append(kid_result(kid, base, current, summary, tz, today))
    if filled:
        save()
    subject, text, html_body = build_email(results, cfg["required_lessons"], now.date(), cfg.get("fixer"))
    if dry_run:
        print(f"Subject: {subject}\nTo: {', '.join(cfg['to'])}\n\n{text}")
        return text
    try:
        svc.send(subject, text, html_body)
    except MailRejected:
        if not force:
            state["mail_failed"] = today  # stop the 5-minute runs from refetching everything until tomorrow
            save()
        raise
    except MailAttempted as err:
        if not force:
            state["sent"] = today  # it may have gone out; a second copy is worse than a missed one
            save()
        log.error(f"sendmail failed and may or may not have delivered: {err}")
        raise
    if not force:
        state["sent"] = today
        save()
    log.info(f"sent: {subject}")
    return text


def run(*, dry_run=False, now=False):
    """The job: one tick against the live services, inside the job's log. Returns the exit code."""

    def body():
        cfg = load_config()
        moment = datetime.datetime.now(ZoneInfo(cfg["timezone"]))
        tick(cfg, (STATE, HISTORY), moment, Live(cfg), force=now, dry_run=dry_run)

    job = joblog.Job("homeroom duolingo", DUOLINGO_LOG, title="Duolingo check", log_hint=DUOLINGO_JOB.rel(DUOLINGO_LOG),
                     quiet=True, dry_run=dry_run)
    return job.run(body)
