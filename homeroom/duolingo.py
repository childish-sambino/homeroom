"""Count each kid's Duolingo lessons for the day, push when they finish, and email the daily check.

At send_at, when the config has one, the job emails a short status per kid: whether they've finished the day's new
language lessons, language XP, other subjects' XP, minutes (split by subject), and streak. The email is HTML with a
plain-text part, a verdict line first, then a status row per kid and a details section per kid. Without send_at there
is no daily email; the pushes and the dashboard don't depend on it. Who the kids are, their language courses, the
recipients, the send time, and `fixer` (the parent who runs the token command, optional) live in data/config.json
(gitignored).

A lesson counts when it moves the kid's progress on a level of their language course: one for each finished session
on a level (a skill, story, or unit review, never a chest), plus one when a level turns legendary (purple), plus one
for a level that turns passed without a finished session (Duolingo marks a unit review passed that way). Replaying
a finished level or the practice hub doesn't move it. The count is made level by level, so each baseline keeps every
level's finished sessions and state, and a day's row in data/history.jsonl lists the levels that moved. A kid's day is
done at required_lessons new ones since the day's baseline, counting any carried over from earlier days: with a
`carry_over` block, extra lessons count toward the next day (homeroom.history). A kid whose carry covers the whole goal
is on a free day, done even when the count can't be read.

Duolingo reports one time total per day for all subjects. So that the email can split it, the agent reads each kid's
courses every run during measure_hours (07:00 to 22:00 by default), a small request. When a course's XP rose since
the last read it also fetches the day's time, and shares the new seconds among the courses whose XP rose, by XP
share. The email lists the main language course by its title, other language courses by their own, and chess, math,
and music by subject. Seconds that no XP explains (before a late baseline, or time with no XP) show as "other".

lookout only runs interval agents, so the agent runs every 5 minutes and this module decides what to do:
  - First run of a new local day: snapshot every kid (language progress per level and each course's XP) as the day's
    baseline. The previous day's totals (new snapshot minus old baseline, with the final minutes split, words
    learned, and the chess rating) go to data/history.jsonl, one row per kid that answered both times. A kid that
    didn't answer is retried every 30 minutes until the email goes out, or without an email until the end of
    measure_hours.
  - At or after send_at, once a day: take current snapshots, build the email, and send it, even when some or all of
    the kids' data couldn't be fetched.
  - Inside measure_hours: read each kid's courses to keep the minutes split, and push to the phone once a day for a kid
    whose sign-in expired. Until follow_up_until, count each kid's lessons once, then again when their language XP
    rises (and once more on the next run, since the count can trail the XP), and push once when they have done
    what the day needs.
  - After the daily step, the weekly Duolingo email (homeroom.duolingo_week) gets its turn on the same run.
  - Otherwise: exit without touching the network.
State is data/state.json. A kid whose token is missing or rejected doesn't stop the others; the email and the
dashboard say that kid's sign-in expired and show the steps and command to refresh it. A rejected or missing Gmail
password stops the day's sends (the run fails, which pushes once) so the 5-minute runs don't repeat the whole fetch all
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
    .venv/bin/python -I -m homeroom duolingo lessons     # list the lessons counted so far today, level by level
    .venv/bin/python -I -m homeroom duolingo week --dry-run   # preview the weekly email (--now sends it)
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
from lookout import push as pushover

from homeroom import history
from homeroom.config import load_config as load_kids_config
from homeroom.mail import (FIX_PANEL, FONT, INK, MONO, NUDGE_AMBER, PATH_GREEN, SLATE, TRACK, MailAttempted,
                           MailRejected, page_html, send_mail, td)
from homeroom.paths import CONFIG, DUOLINGO_JOB, DUOLINGO_LOG, HISTORY, STATE
from homeroom.retry import KidError, Transient, with_retries
from homeroom.week import WEEKDAYS

log = joblog.get(__name__)

API = "https://www.duolingo.com"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
LATE_AFTER = datetime.timedelta(minutes=30)  # a baseline taken after 00:30 may miss the day's first lessons
RETRY_EVERY = datetime.timedelta(minutes=30)  # between tries at a kid's missing baseline
OTHER_SUBJECTS = ("chess", "math", "music")  # listed first, in this order, when they have XP
DEFAULT_MEASURE_HOURS = ("07:00", "22:00")  # when each run reads the kids' courses to split the minutes
TRANSIENT = ("names", "lexeme_query")  # snapshot fields used within a run and not kept in the baseline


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


def course_map(user):
    """{course id: {"subject", "xp", "title"}} from a user's `courses`."""
    return {c["id"]: {"subject": c.get("subject") or "language", "xp": int(c.get("xp") or 0), "title": c.get("title")}
            for c in user.get("courses") or [] if c.get("id")}


def path_levels(course):
    """(key, level) for every level of a course's path, in path order. The key is the level's id, or its place."""
    for s, section in enumerate(course.get("pathSectioned") or []):
        for u, unit in enumerate(section.get("units") or []):
            for i, level in enumerate(unit.get("levels") or []):
                yield level.get("id") or f"{s}.{u}.{i}", level


FINISHED_STATES = ("passed", "legendary", "completed")


def level_progress(course):
    """({level key: [finished sessions, state]}, {level key: [name, type]}) for the levels that have progress: any
    level but a chest with a finished session or a finished state. A level not listed counts as [0, "locked"]."""
    levels, names = {}, {}
    for key, level in path_levels(course):
        if level.get("type") == "chest":
            continue
        sessions = int(level.get("finishedSessions") or 0)
        if sessions > 0 or level.get("state") in FINISHED_STATES:
            levels[key] = [sessions, level.get("state")]
            names[key] = [" ".join(str(level.get("debugName") or "").split()) or "an unnamed level", level.get("type")]
    return levels, names


def progressed_skills(course):
    """The skills with progress, as the learned-words request wants them: per skill id, its finished levels and
    finished sessions. A level's skill ids come from its client data and metadata."""
    skills = {}
    for _, level in path_levels(course):
        if level.get("type") in ("chest", "unit_review"):
            continue
        meta = {**(level.get("pathLevelClientData") or {}), **(level.get("pathLevelMetadata") or {})}
        ids = [meta["skillId"]] if meta.get("skillId") else (meta.get("skillIds") or [])
        sessions = int(level.get("finishedSessions") or 0)
        finished = level.get("state") in ("passed", "legendary", "completed")
        for skill_id in ids:
            entry = skills.setdefault(skill_id, {"finishedLevels": 0, "finishedSessions": 0, "skillId": {"id": skill_id}})
            entry["finishedSessions"] += sessions
            entry["finishedLevels"] += int(finished)
    return [e for e in skills.values() if e["finishedLevels"] or e["finishedSessions"]]


def build_snapshot(user, course, language_course):
    courses = course_map(user)
    levels, names = level_progress(course)
    return {
        "score": progress_score(course),
        "streak": streak_days(user.get("streak")),
        "language_title": (courses.get(language_course) or {}).get("title"),
        "courses": courses,
        "levels": levels,
        "names": names,
        "lexeme_query": {"learning": course.get("learningLanguage"), "from": course.get("fromLanguage"),
                         "skills": progressed_skills(course)},
    }


def stored(snap):
    """A snapshot as the baseline keeps it, without the fields only a run needs."""
    return {k: v for k, v in snap.items() if k not in TRANSIENT}


class Duolingo:
    def __init__(self, cfg, sleep=time.sleep):
        self.cfg = cfg
        self.sleep = sleep

    def _get(self, kid, path, *, body=None, attempts=4):
        try:
            token = keychain.secret(f"duolingo-token-{kid['key']}")
        except keychain.SecretError:
            raise KidError(f"no Duolingo token in the Keychain for {kid['name']}", token=True) from None
        url = API + path.replace("{id}", user_id(token))
        endpoint = path.split("?")[0].split("/")[-1]
        what = f"{kid['key']} {'user' if endpoint == '{id}' else endpoint}"
        return with_retries(lambda: self._once(url, token, body), what, attempts=attempts, sleep=self.sleep)

    @staticmethod
    def _once(url, token, body=None):
        headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method="GET" if body is None else "POST")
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

    def courses(self, kid):
        """Just the course map, a small request. Two tries, so a read every 5 minutes gives up quickly in an outage."""
        return course_map(self._get(kid, "/2023-05-23/users/{id}?fields=courses", attempts=2))

    def courses_and_streak(self, kid):
        """The course map and the streak, one small request. Two tries, like courses()."""
        user = self._get(kid, "/2023-05-23/users/{id}?fields=courses,streak", attempts=2)
        return course_map(user), streak_days(user.get("streak"))

    def day_summary(self, kid, day):
        query = urllib.parse.urlencode({"startDate": day, "endDate": day, "timezone": self.cfg["timezone"]})
        data = self._get(kid, f"/2017-06-30/users/{{id}}/xp_summaries?{query}")
        rows = data.get("summaries") or []
        return {"xp": sum(int(r.get("gainedXp") or 0) for r in rows),
                "seconds": sum(int(r.get("totalSessionTime") or 0) for r in rows)}

    def chess(self, kid):
        """The kid's chess rating and lifetime record, or None when the answer has no record. The rating sits beside
        the record, not inside it."""
        data = self._get(kid, "/chess/1/{id}/matches")
        record = data.get("record") if isinstance(data, dict) else None
        if not isinstance(record, dict):
            return None
        elo = data.get("eloRating")
        return {"elo": int(elo) if isinstance(elo, (int, float)) else None,
                "wins": int(record.get("wins") or 0), "losses": int(record.get("losses") or 0),
                "draws": int(record.get("draws") or 0)}

    def words_total(self, kid, query):
        """Words learned in the language course, or None when it can't be told. `query` is a snapshot's
        lexeme_query. The endpoint only answers for the course the kid is learning now, so a course that has
        progress but reports no words counts as unknown."""
        if not query or not query.get("learning") or not query.get("from") or not query.get("skills"):
            return None
        path = (f"/2017-06-30/users/{{id}}/courses/{query['learning']}/{query['from']}/learned-lexemes"
                "?limit=1&sortBy=LEARNED_DATE&startIndex=0")
        data = self._get(kid, path, body={"lastTotalLexemeCount": 0, "progressedSkills": query["skills"]})
        return int((data.get("pagination") or {}).get("totalLexemes") or 0) or None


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


def count_lessons(base, current):
    """(new lessons, the levels that moved) between two snapshots. A level counts its new finished sessions, plus one
    when it newly turned legendary, or one when it newly turned passed with no new session (a unit review records
    none). The moved levels are in path order, each {"name", "type", "sessions", "legendary", "passed"}. A snapshot without per-level progress (a baseline from before it was saved) counts by the score
    difference and has no list of levels, which is None."""
    if "levels" not in base or "levels" not in current:
        return max(0, current["score"] - base["score"]), None
    moved = []
    names = current.get("names", {})
    for key, (sessions, state) in current["levels"].items():
        before = base["levels"].get(key, [0, "locked"])
        gained = max(0, sessions - before[0])
        legendary = state == "legendary" and before[1] != "legendary"
        passed = not gained and not legendary and state in FINISHED_STATES and before[1] not in FINISHED_STATES
        if gained or legendary or passed:
            name, type_ = names.get(key, [key, None])
            moved.append({"name": name, "type": type_, "sessions": gained, "legendary": legendary, "passed": passed})
    return sum(m["sessions"] + m["legendary"] + m.get("passed", False) for m in moved), moved


# ---- Minutes by subject ----

def clock(text):
    return datetime.datetime.strptime(text, "%H:%M").time()


def in_measure_hours(cfg, now):
    start, end = cfg.get("measure_hours") or DEFAULT_MEASURE_HOURS
    return clock(start) <= now.time() < clock(end)


def apportion(total, weights):
    """Whole numbers that add up to `total`, in proportion to the positive weights: each gets the floor of its
    share, then the leftover units go to the largest fractions, ties in key order. {} for no total or no weights."""
    weights = {k: w for k, w in weights.items() if w > 0}
    if total <= 0 or not weights:
        return {}
    whole = sum(weights.values())
    shares = {k: total * w / whole for k, w in weights.items()}
    out = {k: int(share) for k, share in shares.items()}
    for k in sorted(shares, key=lambda k: -(shares[k] - out[k]))[:total - sum(out.values())]:
        out[k] += 1
    return out


def new_measure(snapshot, day, tz, seconds_now=None):
    """The day's running minutes split, starting from a baseline snapshot. `seconds` is how much of the day's clock is
    already accounted for: none of it when the baseline was on time, else `seconds_now` (None when that's unknown)."""
    return {"xp": {course_id: c["xp"] for course_id, c in snapshot["courses"].items()},
            "seconds": seconds_now if is_late(snapshot, day, tz) else 0, "by_course": {}, "settle": None}


def xp_rises(m, courses):
    """XP gained per course id since the last reading, over the courses that gained any. A course the reading didn't
    have counts whole, as in xp_diff."""
    rises = {}
    for course_id, course in courses.items():
        gained = course["xp"] - m["xp"].get(course_id, 0)
        if gained > 0:
            rises[course_id] = gained
    return rises


def advance(m, courses, seconds):
    """Move a running split to a new reading: `courses` is the course map now and `seconds` the day's total time. The
    new seconds go to the courses whose XP rose, by XP share. Time can post after XP, so a reading with no rise gives
    its new seconds, once, to the courses of the one before. Seconds neither explains stay unattributed."""
    rises = xp_rises(m, courses)
    if m["seconds"] is None:  # the start is unknown, so whatever is on the clock now stays unattributed
        m["seconds"], m["settle"] = seconds, None
    else:
        added = max(0, seconds - m["seconds"])
        for course_id, n in apportion(added, rises or m.get("settle") or {}).items():
            m["by_course"][course_id] = m["by_course"].get(course_id, 0) + n
        m["seconds"] = max(m["seconds"], seconds)
        m["settle"] = rises or None
    m["xp"] = {course_id: c["xp"] for course_id, c in courses.items()}


def minute_parts(seconds, by_course):
    """(total minutes, {course id: minutes}) for a day's `seconds` and the seconds attributed to each course. The
    seconds nobody claims are "other". The parts add up to the total."""
    total = round(seconds / 60)
    weights = {k: v for k, v in by_course.items() if v > 0}
    rest = seconds - sum(weights.values())
    if rest > 0:
        weights["other"] = rest
    return total, {k: n for k, n in apportion(total, weights).items() if n}


def part_key(course_id, courses, main):
    """What a course's minutes are listed under: "language" for the kid's main language course, "language:<title>"
    for any other language course, the subject (chess, math, music) for the rest, and "other" for time no course
    claims or a course the snapshot doesn't list."""
    course = courses.get(course_id)
    if course_id == "other" or course is None:
        return "other"
    if course_id == main:
        return "language"
    subject = course.get("subject") or "language"
    if subject == "language":
        return f"language:{clean_title(course.get('title')) or course_id}"
    return subject


def group_parts(by_course, courses, main):
    """Minutes by course, added up under part_key. `courses` maps course ids to {"subject", "title"}."""
    parts = {}
    for course_id, n in by_course.items():
        key = part_key(course_id, courses, main)
        parts[key] = parts.get(key, 0) + n
    return parts


def row_parts(row, main):
    """A history row's minutes grouped like the daily email's: {part key: minutes}, or None without minutes. Rows from
    before the split was per course have only `minutes_by_subject`, whose keys are already part keys."""
    if "minutes_by_course" in row:
        return group_parts(row["minutes_by_course"], row.get("course_info") or {}, main)
    return row.get("minutes_by_subject")


def ordered_parts(parts):
    """[(part key, minutes)]: the main language, other languages by name, chess, math, music, any other subject by
    name, then "other"."""
    shown = {k: n for k, n in parts.items() if n}
    languages = sorted(k for k in shown if k.startswith("language:"))
    rest = sorted(k for k in shown if k not in ("language", "other") + OTHER_SUBJECTS and k not in languages)
    keys = ["language"] + languages + list(OTHER_SUBJECTS) + rest + ["other"]
    return [(k, shown[k]) for k in keys if k in shown]


def part_label(key, title):
    if key == "language":
        return title or "Language"
    if key.startswith("language:"):
        return key[len("language:"):]
    return key if key == "other" else key.capitalize()


def minutes_line(total, parts, title):
    """"77 min: Spanish 52, Chess 25"; just the total when the time can't be split."""
    shown = ordered_parts(parts or {})
    if all(k == "other" for k, _ in shown):
        return f"{total} min"
    if len(shown) == 1:
        return f"{total} min, all {part_label(shown[0][0], title)}"
    return f"{total} min: " + ", ".join(f"{part_label(k, title)} {n}" for k, n in shown)


def end_of_day(kid, snap, day, svc):
    """What the rollover reads for a finished day: its total seconds, the kid's words learned, and their chess record
    (None for a kid with no chess course). Each is None when its request fails, for any reason, and the others still
    run: the rollover saves the new baseline after this, so nothing here may stop it."""
    out = {"seconds": None, "words": None, "chess": None}
    calls = {"seconds": lambda: svc.day_summary(kid, day)["seconds"],
             "words": lambda: svc.words_total(kid, snap.get("lexeme_query"))}
    if any(c["subject"] == "chess" for c in snap["courses"].values()):
        calls["chess"] = lambda: svc.chess(kid)
    for what, call in calls.items():
        try:
            out[what] = call()
        except Exception as err:  # an odd answer shape must not keep the rollover from saving the new day
            log.warning(f"{kid['key']}: {what} for {day}: {type(err).__name__}: {err}")
    return out


def finish_measure(old, snaps, ends, tz):
    """Bring each kid's running split in the finished day's baseline `old` up to the day's final total. It reads
    nothing from the network. A baseline from before the split existed gets one here."""
    measures = old.setdefault("measure", {})
    for key, snap in snaps.items():
        if key not in old["kids"]:
            continue
        m = measures.get(key)
        if m is None:
            m = measures[key] = new_measure(old["kids"][key], old["date"], tz)
        if (ends.get(key) or {}).get("seconds") is not None:
            advance(m, snap["courses"], ends[key]["seconds"])


def history_rows(day, cfg, old, new, tz, ends):
    """One row per kid for the day `old` (a baseline) covered: `new` is the snapshot taken as that day ended and
    `ends` is end_of_day() for each kid. The minutes, words, and chess fields are left out when unknown."""
    rows = []
    for kid in cfg["kids"]:
        key = kid["key"]
        before, after = old["kids"].get(key), new.get(key)
        if not before or not after:
            continue
        by_course, by_subject = xp_diff(before, after)
        lessons, moved = count_lessons(before, after)
        row = {"date": day, "kid": key, "new_lessons": lessons,
               "xp_by_course": by_course, "xp_by_subject": by_subject, "partial": is_late(before, day, tz)}
        if moved is not None:
            row["levels"] = moved
        m = (old.get("measure") or {}).get(key)
        end = ends.get(key) or {}
        seconds = end.get("seconds")
        if seconds is None and m and m["seconds"]:  # the day's total couldn't be read: what was measured, if any
            seconds = m["seconds"]
        if seconds is not None:
            row["minutes"], row["minutes_by_course"] = minute_parts(seconds, m["by_course"] if m else {})
            row["course_info"] = {cid: {"subject": after["courses"][cid]["subject"], "title": after["courses"][cid]["title"]}
                                  for cid in row["minutes_by_course"] if cid in after["courses"]}
        if key in ends:
            row["words_total"] = end["words"]
            if end["chess"] is not None:
                row["chess"] = end["chess"]
        rows.append(row)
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


def kid_result(kid, base, current, summary, tz, day, measured=None, carried=0, carry_over=None):
    """What the email says about one kid. `base` and `current` are snapshots; either can be None after a failure.
    `lessons` is None when the count is unknown. `carried` is the lessons carried into the day, and `carry_over` the
    config's block, or None. `late_at` is set when the baseline came late, which makes `lessons` a lower bound. `measured` is the day's running minutes split, already advanced to `summary`; `parts` is
    the minutes by part (see part_key), or None when there's no split. `extra_rows` are (label, value, style) rows the email
    adds after Streak."""
    result = {"name": kid["name"], "key": kid["key"], "error": None, "lessons": None, "xp": {}, "minutes": None,
              "parts": None, "streak": None, "title": clean_title(course_title(kid.get("language_course"))),
              "late_at": None, "extra_rows": [], "carried": carried, "carry_over": carry_over}
    if current is None:
        return result
    result["streak"] = current["streak"]
    result["title"] = clean_title(current["language_title"]) or result["title"]
    if summary is not None:
        result["minutes"] = round(summary["seconds"] / 60)
        if measured is not None:
            result["minutes"], per_course = minute_parts(summary["seconds"], measured["by_course"])
            result["parts"] = group_parts(per_course, current["courses"], kid.get("language_course"))
    if base is None:
        return result
    result["lessons"] = count_lessons(base, current)[0]
    result["xp"] = xp_diff(base, current)[1]
    if is_late(base, day, tz):
        result["late_at"] = clock12(datetime.datetime.fromisoformat(base["at"]).astimezone(tz))
    return result


def short_by(r, required):
    """The lessons a kid with a known count still needs today, the carried ones counted."""
    return history.still_needed(r["lessons"], r["carried"], required)


def extra_lessons(r, required):
    """The "+N" for a kid with a known count: what will carry to tomorrow as things stand, or without carry-over every
    lesson past the goal."""
    over = r["carried"] + r["lessons"] - required
    if over <= 0:
        return 0
    if not r["carry_over"]:
        return over
    return history.carry_after(r["carried"], r["lessons"], required, r["carry_over"], partial=bool(r["late_at"]))


def carried_note(r):
    return f"{r['carried']} carried over from yesterday" if r["carried"] else None


def carries_note(r, required, when=" to tomorrow"):
    """"2 extra carry over to tomorrow", saying so when the extras are more than the cap lets through; None when
    nothing carries."""
    if not r["carry_over"] or r["lessons"] is None:
        return None
    n = extra_lessons(r, required)
    if not n:
        return None
    capped = ", the most allowed" if r["carried"] + r["lessons"] - required > r["carry_over"]["max"] else ""
    return f"{n} extra {'carries' if n == 1 else 'carry'} over{when}{capped}"


def free_day(r, required):
    """Whether the carried lessons alone cover today, so the kid is done however many are counted, or if none can be."""
    return not history.still_needed(0, r["carried"], required)


def kid_state(r, required):
    if free_day(r, required):
        return "done"
    if r["lessons"] is None:
        return "unknown"
    return "togo" if short_by(r, required) else "done"


def ordered(results, required):
    """Kids still to go (most remaining first), then the ones that can't be told, then the ones that are done."""
    rank = {"togo": 0, "unknown": 1, "done": 2}

    def key(r):
        state = kid_state(r, required)
        return rank[state], (-short_by(r, required) if state == "togo" else 0)

    return sorted(results, key=key)


def join_names(items):
    items = list(items)
    return " and ".join(items) if len(items) <= 2 else ", ".join(items[:-1]) + ", and " + items[-1]


def lessons_phrase(n, title):
    return f"{n} {title + ' ' if title else ''}lesson{'' if n == 1 else 's'}"


def remaining(r, required):
    """The lessons a kid still needs. After a late baseline the count is a lower bound, so this is an upper bound."""
    return f"{'up to ' if r['late_at'] else ''}{lessons_phrase(short_by(r, required), r['title'])}"


def state_word(r, required):
    state = kid_state(r, required)
    return {"done": "Done", "unknown": "Can’t tell"}.get(state) or f"{short_by(r, required)} to go"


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
        if any(free_day(r, required) and not r["lessons"] for r in rows):
            return "Everyone is done for today."
        return "Everyone finished today’s lessons."
    parts = [f"{r['name']} {'may still need' if r['late_at'] else 'still needs'} {remaining(r, required)}."
             for r in states["togo"]]
    if not states["togo"] and states["done"]:
        names = join_names(r["name"] for r in states["done"])
        if any(free_day(r, required) and not r["lessons"] for r in states["done"]):
            parts.append(f"{names} {'is' if len(states['done']) == 1 else 'are'} done for today.")
        else:
            parts.append(f"{names} finished today’s lessons.")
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


def detail_rows(r, required):
    """(label, value, style) rows for a kid's details; style is "plain", "muted", or "flag" (an amber line)."""
    rows = []
    language_xp = r["xp"].get("language", 0)
    title = r["title"] or "language"
    if r["lessons"] is not None:
        count = f"{'at least ' if r['late_at'] and r['lessons'] else ''}{r['lessons']} new lesson{'' if r['lessons'] == 1 else 's'}"
        rows.append((r["title"] or "Language", f"{language_xp} XP, {count}", "plain"))
    if r["carried"]:
        rows.append(("Carried over", f"{r['carried']} from yesterday", "muted"))
    if carries_note(r, required):
        rows.append(("For tomorrow", carries_note(r, required, when=""), "muted"))
    others = [s for s in OTHER_SUBJECTS if r["xp"].get(s)]
    others += sorted(s for s in r["xp"] if s != "language" and s not in OTHER_SUBJECTS and r["xp"][s])
    if others:
        rows.append(("Also", ", ".join(f"{s.capitalize()} {r['xp'][s]} XP" for s in others), "muted"))
        top = max(others, key=lambda s: r["xp"][s])
        if r["xp"][top] > language_xp:
            rows.append(("", f"More {top} than {title} today", "flag"))
    if r["minutes"] is not None:
        rows.append(("On Duolingo", minutes_line(r["minutes"], r.get("parts"), r["title"]), "plain"))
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
        details = detail_rows(r, required)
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
    """The lesson track: a pip per required lesson, a ring for each one carried over and then a filled pip for each
    counted today, and +N for extras (see extra_lessons)."""
    known = r["lessons"] is not None
    carried = min(r["carried"], required)
    filled = min(carried + r["lessons"], required) if known else carried
    pips = []
    for i in range(required):
        size = 12
        if i < carried:
            size, look = 10, f"border:2px solid {PATH_GREEN}"  # the thicker border keeps the pip the same size
        elif i < filled:
            look = f"background:{PATH_GREEN};border:1px solid {PATH_GREEN}"
        else:
            look = f"border:1px solid {TRACK}"
        mark = "&nbsp;" if known or i < carried else "?"
        pip = (f'<td width="{size}" height="{size}" style="width:{size}px;height:{size}px;{look};border-radius:7px;'
               f'font-family:{FONT};font-size:10px;line-height:{size}px;text-align:center;color:{SLATE}">{mark}</td>')
        pips.append(pip)
    cells = '<td width="4" style="width:4px;font-size:0;line-height:0">&nbsp;</td>'.join(pips)
    extra = ""
    if known and extra_lessons(r, required):
        extra = td(f"padding-left:6px;font-size:14px;font-weight:600;color:{PATH_GREEN};white-space:nowrap",
                    f"+{extra_lessons(r, required)}")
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


def details_html(rows, required):
    out = []
    for r in rows:
        details = detail_rows(r, required)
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
    return page_html(headline, f"{status_html(rows, required)}\n{details_html(rows, required)}\n{fix_html(rows, fixer)}")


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

    def courses(self, kid):
        return self.duolingo.courses(kid)

    def day_summary(self, kid, day):
        return self.duolingo.day_summary(kid, day)

    def chess(self, kid):
        return self.duolingo.chess(kid)

    def words_total(self, kid, query):
        return self.duolingo.words_total(kid, query)

    def send(self, subject, text, html_body):
        send_mail(self.cfg, subject, text, html_body)

    def push(self, title, message):
        """Push to the phone through the job's Pushover app, or the shared jobs one. False when it didn't go."""
        try:
            pushover.send(title, message, app=DUOLINGO_JOB.push_app or joblog.JOBS_APP)
        except pushover.PushError as err:
            log.warning(f"push failed: {err}")
            return False
        return True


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


def measure_end(cfg):
    return clock((cfg.get("measure_hours") or DEFAULT_MEASURE_HOURS)[1])


def follow_ups_open(cfg, now):
    """Whether finish pushes can still go out today: follow_up_until is set and it isn't that time yet."""
    until = cfg.get("follow_up_until")
    return bool(until) and now.time() < clock(until)


def follow_up_entries(state, today):
    """Today's finish-push entries by kid key, each {"lessons", "pushed"} and, while a count is owed, "recount", with
    "rose" when it is owed for an XP rise."""
    follow = state.get("follow_up") or {}
    return follow.get("kids", {}) if follow.get("date") == today else {}


def start_follow_ups(cfg, state, baseline, carried, today):
    """Give an entry to each kid who has a baseline and something left to do today and has none yet. A new entry owes a
    count, since the kid may have done lessons before it was made. Returns whether the state changed."""
    changed = (state.get("follow_up") or {}).get("date") != today
    if changed:
        state["follow_up"] = {"date": today, "kids": {}}
    entries = state["follow_up"]["kids"]
    for kid in cfg["kids"]:
        key = kid["key"]
        if key in entries or key not in baseline["kids"]:
            continue
        if history.still_needed(0, carried[key], cfg["required_lessons"]):
            entries[key], changed = {"lessons": 0, "pushed": False, "recount": True}, True
    return changed


def finish_message(cfg, kid, base, lessons, carried, today, tz):
    title = clean_title(base["language_title"]) or course_title(kid["language_course"])
    text = f"{kid['name']} finished: {lessons_phrase(lessons, title)}"
    if carried:
        text += f", plus {carried} carried over"
    carry_over = cfg.get("carry_over")
    if carry_over and carried + lessons > cfg["required_lessons"]:
        n = history.carry_after(carried, lessons, cfg["required_lessons"], carry_over, partial=is_late(base, today, tz))
        if n:
            text += f". {n} {'carries' if n == 1 else 'carry'} over to tomorrow"
    return text


def follow_up(cfg, kid, base, follow, language_rose, carried, now, svc):
    """Push once when a kid has done what today needs. `follow` is the kid's entry and `carried` the lessons carried
    into today; a kid they cover entirely gets no push. The lessons are counted when the entry is owed a count
    ("recount") and again when the kid's language XP rose. The read that saw a rise is spent, so a count that failed
    stays owed and the next read counts again without a new rise. Duolingo's lesson count can trail its XP, so each
    rise is owed one more count on the next read. A push that failed is retried on the next read without
    another count. Returns whether the entry changed."""
    required = cfg["required_lessons"]
    if not follow or follow.get("pushed") or base is None or not history.still_needed(0, carried, required):
        return False
    before = dict(follow)
    if history.still_needed(follow["lessons"], carried, required):
        rose = language_rose or follow.get("rose")
        if not (rose or follow.get("recount")):
            return False
        try:
            current = svc.snapshot(kid)
        except KidError as err:
            log.warning(f"{kid['key']}: {err}")
            follow["recount"] = True
            if rose:
                follow["rose"] = True
            return follow != before
        lessons = count_lessons(base, current)[0]
        follow.pop("recount", None)
        follow.pop("rose", None)
        follow["lessons"] = lessons
        if rose:
            follow["recount"] = True
        if history.still_needed(lessons, carried, required):
            return follow != before
    message = finish_message(cfg, kid, base, follow["lessons"], carried, now.date().isoformat(), now.tzinfo)
    follow["pushed"] = bool(svc.push("Duolingo", message))
    if follow["pushed"]:
        follow.pop("recount", None)
        follow.pop("rose", None)
        log.info(f"pushed: {message}")
    return follow != before


def push_sign_in(state, kid, today, svc):
    """Tell the parents, once a day per kid, that a sign-in needs redoing. It is recorded only when the push went, so a
    failed one is tried again on the next read. Returns whether the state changed."""
    if (state.get("signin_pushed") or {}).get(kid["key"]) == today:
        return False
    if not svc.push("Duolingo", f"{kid['name']}’s Duolingo sign-in expired, so lessons can’t be counted. The steps to "
                                "fix it are on the dashboard."):
        return False
    state.setdefault("signin_pushed", {})[kid["key"]] = today
    log.info(f"pushed: {kid['name']}'s sign-in expired")
    return True


def measure_step(cfg, state, baseline, now, svc, history_path, *, read, fresh):
    """Keep each kid's minutes split going, and send the pushes. Returns whether the state changed.

    Always: a kid with a baseline but no running split gets one (a late baseline reads the day's seconds so far).
    When `read`: each kid not in `fresh` (snapshotted this run) has their courses read, and when their XP rose, or a
    reading is waiting to settle, the day's time is read and shared out. A read that finds the sign-in expired pushes,
    for a kid with no baseline too."""
    tz, today = now.tzinfo, now.date().isoformat()
    measure, changed = baseline.setdefault("measure", {}), False
    for kid in cfg["kids"]:
        key, base = kid["key"], baseline["kids"].get(kid["key"])
        if base is None or key in measure:
            continue
        seconds = None
        if is_late(base, today, tz):
            try:
                seconds = svc.day_summary(kid, today)["seconds"]
            except KidError as err:
                log.warning(f"{key}: {err}")
        measure[key], changed = new_measure(base, today, tz, seconds), True
    if not read:
        return changed
    carried, entries = {}, {}
    if follow_ups_open(cfg, now):
        carried = history.carried_by_kid(history_path, cfg, now.date())
        changed = start_follow_ups(cfg, state, baseline, carried, today) or changed
        entries = follow_up_entries(state, today)
    for kid in cfg["kids"]:
        key = kid["key"]
        m = measure.get(key)
        if key in fresh:
            continue
        if m is None:  # no baseline, so nothing to measure; the read only looks for an expired sign-in
            if (state.get("signin_pushed") or {}).get(key) != today:
                try:
                    svc.courses(kid)
                except KidError as err:
                    if err.token:
                        changed = push_sign_in(state, kid, today, svc) or changed
            continue
        try:
            courses = svc.courses(kid)
        except KidError as err:
            if not m.get("failing"):
                log.warning(f"{key}: {err}")
                m["failing"], changed = True, True
            if err.token:
                changed = push_sign_in(state, kid, today, svc) or changed
            continue
        if m.pop("failing", None):
            changed = True
        language_rose = (courses.get(kid["language_course"]) or {}).get("xp", 0) > m["xp"].get(kid["language_course"], 0)
        if xp_rises(m, courses) or m.get("settle") or m["seconds"] is None:
            try:
                advance(m, courses, svc.day_summary(kid, today)["seconds"])
            except KidError as err:
                log.warning(f"{key}: {err}")
                continue
            changed = True
        if key in entries:
            changed = follow_up(cfg, kid, baseline["kids"].get(key), entries[key], language_rose, carried[key], now,
                                svc) or changed
    return changed


def tick(cfg, paths, now, svc, *, force=False, dry_run=False):
    """One run. Returns the email's plain text when one was built, else None. A dry run always builds one."""
    state_path, history_path = paths
    tz = now.tzinfo
    today = now.date().isoformat()
    state = jsonfile.load(state_path, {})
    baseline = state.get("baseline")
    emails = bool(cfg.get("send_at"))
    due = force or dry_run or (emails and now.time() >= send_time(cfg) and state.get("sent") != today
                               and state.get("mail_failed") != today)
    rollover = not baseline or baseline.get("date") != today
    missing = [] if rollover else [k for k in cfg["kids"] if k["key"] not in baseline["kids"]]
    last_try = state.get("retried")
    waiting = state.get("sent") != today if emails else now.time() < measure_end(cfg)
    retry = bool(missing) and waiting and (
        not last_try or now - datetime.datetime.fromisoformat(last_try) >= RETRY_EVERY)
    reading = not dry_run and in_measure_hours(cfg, now)
    if not (rollover or retry or due or reading):
        return None

    def save():
        if not dry_run:
            jsonfile.save(state_path, state, indent=None)

    fresh = set()
    if rollover:
        snaps = snapshot_all(cfg["kids"], svc, now)
        if baseline:
            ends = {} if dry_run else {k["key"]: end_of_day(k, snaps[k["key"]], baseline["date"], svc)
                                       for k in cfg["kids"] if k["key"] in snaps and k["key"] in baseline["kids"]}
            finish_measure(baseline, snaps, ends, tz)
            rows = history_rows(baseline["date"], cfg, baseline, snaps, tz, ends)
            if not dry_run and rows:
                history_path.parent.mkdir(parents=True, exist_ok=True)
                with history_path.open("a") as out:
                    out.writelines(json.dumps(row, sort_keys=True) + "\n" for row in rows)
            log.info(f"{'would record' if dry_run else 'recorded'} {len(rows)} history rows for {baseline['date']}")
        baseline = state["baseline"] = {"date": today, "taken_at": now.isoformat(),
                                        "kids": {k: stored(snap) for k, snap in snaps.items()}}
        fresh = set(snaps)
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
        baseline["kids"].update({k: stored(snap) for k, snap in snaps.items()})
        fresh = set(snaps)
        state["retried"] = now.isoformat()
        save()
        log.info(f"took {len(snaps)} of {len(missing)} missing baselines")
    read = reading and not due
    if not dry_run and measure_step(cfg, state, baseline, now, svc, history_path, read=read, fresh=fresh):
        save()
    if not due:
        return None
    return send_digest(cfg, state, baseline, now, svc, history_path, force=force, dry_run=dry_run, save=save)


def send_digest(cfg, state, baseline, now, svc, history_path, *, force, dry_run, save):
    tz, today = now.tzinfo, now.date().isoformat()
    required = cfg["required_lessons"]
    carried = history.carried_by_kid(history_path, cfg, now.date())
    entries = follow_up_entries(state, today)
    measure = baseline.setdefault("measure", {})
    results, filled = [], False
    for kid in cfg["kids"]:
        key = kid["key"]
        carry = {"carried": carried[key], "carry_over": cfg.get("carry_over")}
        try:
            current = dict(svc.snapshot(kid), at=now.isoformat())
            summary = svc.day_summary(kid, today)
        except KidError as err:
            log.warning(f"{key}: {err}")
            result = kid_result(kid, None, None, None, tz, today, **carry)
            result["error"] = err
            results.append(result)
            continue
        base = baseline["kids"].get(key)
        if base is None:  # its baseline failed earlier; start it now so the next day isn't blank too
            baseline["kids"][key], filled = stored(current), True
            m = measure[key] = new_measure(current, today, tz, summary["seconds"])
        else:
            m = measure.get(key)
            if m is None:  # a dry run over a baseline from before the split existed
                m = measure[key] = new_measure(base, today, tz)
            # Advancing the split uses up the XP rise the next read would have counted on, so that count stays owed.
            if key in entries and not entries[key]["pushed"] and kid["language_course"] in xp_rises(m, current["courses"]):
                entries[key].update(recount=True, rose=True)
            advance(m, current["courses"], summary["seconds"])
        results.append(kid_result(kid, base, current, summary, tz, today, measured=m, **carry))
    if filled:
        save()
    subject, text, html_body = build_email(results, required, now.date(), cfg.get("fixer"))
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


def level_line(m):
    """One moved level from count_lessons, like "Unit 21, skill 1 (skill): 2 sessions"."""
    bits = ([f"{m['sessions']} session{'' if m['sessions'] == 1 else 's'}"] if m["sessions"] else []) + (
        ["turned legendary"] if m["legendary"] else []) + (["passed"] if m.get("passed") else [])
    label = f"{m['name']} ({m['type']})" if m["type"] else m["name"]
    return f"{label}: {', '.join(bits)}"


def lessons_report(cfg, state, now, svc, history_path=HISTORY):
    """Print the lessons counted so far today for each kid, level by level, and any carried into today. Saves nothing.
    Returns the exit code."""
    tz, today = now.tzinfo, now.date().isoformat()
    baseline = state.get("baseline")
    if not baseline or baseline.get("date") != today:
        print("No baseline for today yet; the job takes one after midnight.")
        return 1
    carried = history.carried_by_kid(history_path, cfg, now.date())
    for kid in cfg["kids"]:
        name, base = kid["name"], baseline["kids"].get(kid["key"])
        brought = f"  {carried[kid['key']]} carried over from yesterday" if carried[kid["key"]] else None
        current, problem = None, "no baseline today, so nothing to count"
        if base is not None:
            try:
                current = svc.snapshot(kid)
            except KidError as err:
                problem = f"couldn't reach Duolingo ({err})"
        if current is None:
            print(f"{name}: {problem}")
            if brought:
                print(brought)
            continue
        count, moved = count_lessons(base, current)
        title = clean_title(current["language_title"]) or course_title(kid["language_course"])
        since = clock12(datetime.datetime.fromisoformat(base["at"]).astimezone(tz))
        print(f"{name}, {title}: {count} new lesson{'' if count == 1 else 's'} since {since}")
        if brought:
            print(brought)
        if moved is None:
            print("  This baseline came from before levels were saved, so only the total is known.")
        for m in moved or []:
            print(f"  {level_line(m)}")
    return 0


def load_config():
    cfg = load_kids_config()
    if cfg.get("send_at") is not None:
        try:
            clock(cfg["send_at"])
        except (TypeError, ValueError):
            sys.exit(f"{CONFIG}: send_at must be an HH:MM time like \"13:55\", or left out for no daily email")
    carry = cfg.get("carry_over")
    if carry is not None:
        cap = carry.get("max") if isinstance(carry, dict) else None
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            sys.exit(f"{CONFIG}: the 'carry_over' block needs a max of 1 or more, like {{\"max\": 4, \"since\": "
                     "\"2026-12-21\"}")
        try:
            history.since(carry)
        except (KeyError, TypeError, ValueError):
            sys.exit(f"{CONFIG}: the 'carry_over' block needs a since date like \"2026-12-21\", the first day whose "
                     "extra lessons count")
    hours = cfg.get("measure_hours")
    if hours is not None:
        try:
            start, end = hours
            if clock(start) >= clock(end):
                raise ValueError
        except (TypeError, ValueError):
            sys.exit(f"{CONFIG}: measure_hours must be two HH:MM times, the start before the end, like [\"07:00\", \"22:00\"]")
    until = cfg.get("follow_up_until")
    if until is not None:
        try:
            clock(until)
        except (TypeError, ValueError):
            sys.exit(f"{CONFIG}: follow_up_until must be an HH:MM time like \"21:00\"")
        end = (cfg.get("measure_hours") or DEFAULT_MEASURE_HOURS)[1]
        if clock(until) > clock(end):  # the finish push only goes on the measuring reads
            sys.exit(f"{CONFIG}: follow_up_until ({until}) is later than the end of measure_hours ({end}), "
                     "so the last of it would never run")
    weekly = cfg.get("weekly")
    if weekly is not None:
        if not isinstance(weekly, dict) or weekly.get("send_day") not in WEEKDAYS:
            sys.exit(f"{CONFIG}: the 'weekly' block needs a send_day that is a weekday name like 'Saturday'")
        try:
            clock(weekly.get("send_at"))
        except (TypeError, ValueError):
            sys.exit(f"{CONFIG}: the 'weekly' block needs a send_at time like \"08:00\"")
    return cfg


def run(command=None, *, dry_run=False, now=False):
    """The job, or `lessons` or `week`. Returns the exit code."""
    from homeroom import duolingo_week  # imported here: duolingo_week imports this module

    def body():
        cfg = load_config()
        moment = datetime.datetime.now(ZoneInfo(cfg["timezone"]))
        svc = Live(cfg)
        if command == "lessons":
            return lessons_report(cfg, jsonfile.load(STATE, {}), moment, svc)
        if command == "week":
            duolingo_week.tick(cfg, STATE, HISTORY, moment, svc, force=now, dry_run=dry_run)
            return None
        tick(cfg, (STATE, HISTORY), moment, svc, force=now, dry_run=dry_run)
        if not (now or dry_run):
            duolingo_week.tick(cfg, STATE, HISTORY, moment, svc)  # after the rollover wrote Friday's row

    job = joblog.Job("homeroom duolingo", DUOLINGO_LOG, title="Duolingo check", log_hint=DUOLINGO_JOB.rel(DUOLINGO_LOG),
                     quiet=True, dry_run=dry_run or command == "lessons")
    return job.run(body)
