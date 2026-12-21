"""Email a weekly Xbox summary: per kid, which games were played each day and for how long.

On send_day at send_at (Saturday 8:00 AM by default) the job emails the previous seven local days, Saturday through
Friday. The email is HTML with a plain-text part. It opens with one sentence naming the most-played game and the
biggest day, then a summary row per kid (week total, daily average, top game), then a section per kid: a bar for each
day, the games with their week totals, and a day-by-day list. The recipients and the schedule are the "xbox" block
in data/config.json (gitignored), next to the Duolingo settings it shares: `from`, `timezone`, and the kids. A
kid whose Microsoft first name differs from `name` has an `xbox_name`; a child on the family roster with no match is
still included under the Microsoft first name.

Microsoft has no public API for this, so the job drives the installed Google Chrome with Playwright, on a saved
sign-in in its own profile (data/xbox/chrome-profile; HOMEROOM_XBOX_PROFILE names another for manual runs), and
reads the same JSON account.microsoft.com/family loads for each child's app report. Playwright is imported only
where a browser launches, so the rest of the module loads without it. The saved sign-in is used headlessly, at each send and each refresh; when it has
expired the run fails with the login command, which pushes once a day.

A browser profile only opens on the machine that made it, so a server with no display gets its sign-in from one that
has it: `xbox export-session` saves the profile's Microsoft cookies as the xbox-session secret, `lookout deploy`
copies the secret, and the server's next run loads them into its own profile, once per export.

lookout only runs interval agents, so the agent runs every 15 minutes and this module decides what to do:
  - Before this week's send time, or after the week was sent: exit without launching a browser (unless a refresh
    slot is due, below).
  - At or after send time, within a few days of it (a Mac asleep Saturday morning sends on wake): fetch, build, send,
    record the week in data/xbox-state.json, and keep the week's minutes in data/xbox/<saturday>.json.
    A failing week retries at most once an hour; a run that finds the sign-in expired records `signin_expired` on
    the week, which the family dashboard shows, and a later fetch that works clears it.
  - Between sends, when the xbox block has `refresh_at` (local "HH:MM" times, like ["12:30", "16:00", "18:30"]; none by
    default): once a slot's time has passed today, fetch the week under way (the latest send_day through today) and
    save it for the dashboard to data/xbox/<the week's send day>.json, marked `partial` with a `fetched_at` time. One
    fetch covers every slot due, so a machine asleep through 12:30 that wakes at 4:15 fetches once, and today's
    finished slots are kept in data/xbox-state.json under `refresh`. A failing slot retries at most once an hour and
    is dropped when the next slot comes due; an expired sign-in is recorded as `signin_expired` on `refresh` and
    cleared by a fetch that works, here or in a send. A week whose email hasn't gone out waits for it first, and the
    Saturday send replaces the week's partial file with the final one. A refresh never overwrites a file that isn't
    partial.
The report covers the current and previous Monday-to-Sunday weeks (UTC days, rolling over when it is Monday in the
requested time zone). A Sunday send still covers its whole window, but a send on Monday or later is missing the
window's Saturday and Sunday; the email shows those days as "No data".

Usage:
    .venv/bin/python -I -m homeroom xbox login      # one time: sign in as the family organizer
    .venv/bin/python -I -m homeroom xbox export-session  # save the sign-in as a secret, for a server to load
    .venv/bin/python -I -m homeroom xbox fetch      # print each kid's minutes per day and game, as JSON
    .venv/bin/python -I -m homeroom xbox            # what the launchd agent runs
    .venv/bin/python -I -m homeroom xbox --dry-run  # fetch, print the subject and plain text, write the HTML to
                                                    # tmp/email-preview/xbox-weekly.html; send and save nothing,
                                                    # whatever the day
    .venv/bin/python -I -m homeroom xbox --now      # send the latest Saturday's week now, whatever the time or
                                                    # whether it already went; it never refreshes the week so far
    .venv/bin/lookout install xbox                  # run every 15 minutes via launchd
"""

import base64
import binascii
import datetime
import getpass
import gzip
import hashlib
import pathlib
import html
import json
import re
import subprocess
import sys
import time
import urllib.parse
import zlib
from zoneinfo import ZoneInfo

from lookout import joblog, jsonfile, keychain, machine

from homeroom.config import load_config as load_kids_config
from homeroom.mail import FONT, PATH_GREEN, SLATE, TRACK, MailAttempted, page_html, send_mail, td
from homeroom.paths import CONFIG, PREVIEW, PROFILE, WEEKS, XBOX_JOB, XBOX_LOG, XBOX_STATE as STATE
from homeroom.retry import KidError, Transient, with_retries
# KEEP_WEEKS and PATH_GREEN are imported for tests/test_xbox.py, which reads them from this module.
from homeroom.week import (ATTEMPT_EVERY, KEEP_WEEKS, TABLE, WEEKDAYS, bar_html, bar_percent, date_range, day_label,
                           due_week, in_progress, latest_saturday, minutes_text, pending_week, record, refresh_slots,
                           window_dates)

log = joblog.get(__name__)

FAMILY = "https://account.microsoft.com/family/home"
# Headless Chrome's own user agent says "HeadlessChrome", which Microsoft's front door resets with an HTTP/2 error,
# so the job sends a normal Chrome one for this platform, built from the browser's version (the fallback's when it
# can't read it). Chrome reports the same platform token on every Linux machine, ARM included.
PLATFORMS = {"darwin": "Macintosh; Intel Mac OS X 10_15_7", "linux": "X11; Linux x86_64"}
USER_AGENT = "Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36"
# The browser, first found: Google Chrome where Playwright looks for it, the system's Chromium (Debian's `chromium`
# package, for a server or Linux on ARM, where Google ships no Chrome), else Playwright's own Chromium build from
# `.venv/bin/playwright install chromium`. All three run Chrome's own headless mode. Playwright's default headless
# shell gets an HTTP/2 reset from Microsoft whatever the user agent says, so it's never used.
CHROME_PATHS = {"darwin": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "linux": "/opt/google/chrome/chrome"}
SYSTEM_CHROMIUM = {"linux": "/usr/bin/chromium"}
FALLBACK_VERSION = "159.0.8154.108"
LOGIN_COMMAND = ".venv/bin/homeroom xbox login"
EXPORT_COMMAND = ".venv/bin/homeroom xbox export-session"
SESSION_SECRET = "xbox-session"
# The sign-in cookies worth exporting: Microsoft's account site and its two sign-in services. The profile's ad and
# analytics cookies stay behind.
SESSION_DOMAINS = ("microsoft.com", "live.com", "microsoftonline.com")
SESSION_MARK = "homeroom-session.sha256"  # in the profile: the export it last loaded, so it loads each one once
NAV_TIMEOUT_MS = 60_000
API_TIMEOUT_MS = 30_000

UTC = datetime.timezone.utc


class XboxError(Exception):
    """The usage couldn't be fetched."""


class SignInExpired(XboxError):
    """The saved Microsoft sign-in no longer works."""

    def __init__(self):
        super().__init__(f"the Microsoft sign-in expired; run {LOGIN_COMMAND} and sign in as the family organizer "
                         f"(for a server, do that on a machine with a display, run {EXPORT_COMMAND} there, and "
                         "redeploy with --update-secrets)")


# ---- Usage data ----

TIMESPAN = re.compile(r"^(?:(\d+)\.)?(\d+):(\d{2}):(\d{2})(?:\.(\d+))?$")


def parse_timespan(text):
    """Seconds in a .NET TimeSpan string: [d.]HH:MM:SS[.fffffff]."""
    match = TIMESPAN.match(str(text).strip())
    if not match:
        raise ValueError(f"not a duration: {text!r}")
    days, hours, minutes, seconds, fraction = match.groups()
    return (int(days or 0) * 86400 + int(hours) * 3600 + int(minutes) * 60 + int(seconds)
            + (float(f"0.{fraction}") if fraction else 0.0))


def game_names(data):
    """Display names by app id across both report weeks. An id that has none maps to nothing."""
    names = {}
    for key in ("previousWeekUsage", "currentWeekUsage"):
        for app in (data.get(key) or {}).get("applications") or []:
            name = " ".join(str(app.get("displayName") or app.get("appName") or "").split())
            if name:
                for app_id in (app.get("appId"), app.get("preferredAppId")):
                    if app_id:
                        names[app_id] = name
    return names


def week_usage(data, window, tz, until=None):
    """{date: {game: minutes}} for the local days of `window` that the two weeks of an app report cover. A day with
    no play is {}; a day the report doesn't fully cover is left out, so the caller can tell it from a quiet one.

    The report buckets by the offset in its `utcOffsetMinutes` (0 for this report, so UTC), and a daily bucket's
    `date` is that offset's date, so a Chicago evening lands in the next day's bucket. Each hourly entry is moved to
    UTC with that offset, then to `tz`, and summed under its local date; `tz` is a zone, not a fixed offset, so a
    day that has a clock change works out. Time is summed per game name in seconds and rounded once, and a game
    under half a minute is dropped.

    A day counts when the report covers all of it. With `until` (a moment, for a week still under way) the local day
    that contains `until` counts when the report covers it unbroken from local midnight to some point inside it, and
    holds the play up to where the coverage ends. The report's weeks are Monday to Sunday in UTC and roll over only
    once it is Monday in the requested zone, so on a local Sunday evening (after 00:00 UTC Monday) the report ends
    at midnight UTC, hours before `until`. The evening fills in once the report rolls over and the day is whole."""
    names = game_names(data)
    wanted = set(window)
    seconds, spans = {}, []
    for key in ("previousWeekUsage", "currentWeekUsage"):
        week = data.get(key)
        if not week:
            continue
        offset = datetime.timedelta(minutes=week.get("utcOffsetMinutes") or 0)
        first = datetime.date.fromisoformat(week["beginDate"][:10])
        last = datetime.date.fromisoformat(week["endDate"][:10]) + datetime.timedelta(days=1)
        spans.append((utc_midnight(first) - offset, utc_midnight(last) - offset))
        for app in week.get("appUsage") or []:
            name = names.get(app.get("preferredAppId")) or "An unnamed app"
            for entry in app.get("dailyApplicationUsages") or []:
                for hour in entry.get("hourlyApplicationUsages") or []:
                    begun = datetime.datetime.fromisoformat(hour["dateTime"]).replace(tzinfo=UTC) - offset
                    day = begun.astimezone(tz).date()
                    if day in wanted:
                        per_game = seconds.setdefault(day.isoformat(), {})
                        per_game[name] = per_game.get(name, 0.0) + parse_timespan(hour["usage"])
    covered = merge_spans(spans)
    under_way = until.astimezone(tz).date() if until is not None else None
    usage = {}
    for day in window:
        start = datetime.datetime.combine(day, datetime.time(), tzinfo=tz).astimezone(UTC)
        end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), tzinfo=tz).astimezone(UTC)
        if any(low <= start and (start < high if day == under_way else end <= high) for low, high in covered):
            minutes = {name: round(secs / 60) for name, secs in seconds.get(day.isoformat(), {}).items()}
            usage[day.isoformat()] = {name: m for name, m in minutes.items() if m > 0}
    return usage


def utc_midnight(day):
    return datetime.datetime.combine(day, datetime.time(), tzinfo=UTC)


def merge_spans(spans):
    """The (start, end) spans with any that touch or overlap joined, so two back-to-back report weeks are one."""
    merged = []
    for low, high in sorted(spans):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def xbox_name(kid):
    return kid.get("xbox_name") or kid["name"]


def collect(cfg, children, window, until=None):
    """[{"name", "usage"}] for each child on the roster: the config name when a kid's `xbox_name` (or `name`) matches
    the child's first name, else the roster first name. `until` is week_usage's."""
    by_name = {xbox_name(k).casefold(): k["name"] for k in cfg["kids"]}
    tz = ZoneInfo(cfg["timezone"])
    kids = []
    for child in children:
        first = " ".join(str(child["first_name"]).split())
        kids.append({"name": by_name.get(first.casefold(), first),
                     "usage": week_usage(child["report"], window, tz, until)})
    return kids


# ---- The week ----

def kid_week(kid, window):
    """One kid's week from collect()'s {"name", "usage"}: a row per day (`known` is False for a day the report didn't
    cover), the games with week totals, and the headline numbers."""
    days, games = [], {}
    for day in window:
        played = kid["usage"].get(day.isoformat())
        ranked = sorted((played or {}).items(), key=lambda g: (-g[1], g[0]))
        days.append({"date": day, "known": played is not None, "games": ranked, "total": sum(m for _, m in ranked)})
        for name, minutes in ranked:
            games[name] = games.get(name, 0) + minutes
    ranked_games = sorted(games.items(), key=lambda g: (-g[1], g[0]))
    total = sum(d["total"] for d in days)
    known = sum(1 for d in days if d["known"])
    return {"name": kid["name"], "days": days, "games": ranked_games, "total": total,
            "average": round(total / known) if known else 0, "top": ranked_games[0] if ranked_games else None}


def ordered(weeks):
    """Most time first; ties by name."""
    return sorted(weeks, key=lambda w: (-w["total"], w["name"].casefold()))


def biggest_day(weeks):
    """(kid week, day) with the most minutes across everyone; the first of a tie. None when nobody played."""
    best = None
    for week in weeks:
        for day in week["days"]:
            if day["total"] > 0 and (best is None or day["total"] > best[1]["total"]):
                best = (week, day)
    return best


def game_totals(weeks):
    totals = {}
    for week in weeks:
        for name, minutes in week["games"]:
            totals[name] = totals.get(name, 0) + minutes
    return sorted(totals.items(), key=lambda g: (-g[1], g[0]))


def hours_text(minutes):
    """Subject-line time: minutes under an hour, else hours to the nearest half."""
    if 0 < minutes < 60:
        return f"{minutes} min"
    halves = int(minutes / 30 + 0.5)
    return f"{halves // 2} h" if halves % 2 == 0 else f"{halves / 2:g} h"


def headline(weeks):
    totals = game_totals(weeks)
    if not totals:
        return "No Xbox play this week."
    top, minutes = totals[0]
    everything = sum(m for _, m in totals)
    first = f"{top} was most of the week." if minutes * 2 > everything else f"{top} was the most played game."
    week, day = biggest_day(weeks)
    return f"{first} {week['name']}’s biggest day was {WEEKDAYS[day['date'].weekday()]} at {minutes_text(day['total'])}."


def subject_line(weeks, window):
    prefix = f"Xbox week of {date_range(window)}: "
    if not any(w["total"] for w in weeks):
        return prefix + "no Xbox"
    return prefix + ", ".join(f"{w['name']} {hours_text(w['total'])}" for w in weeks)


def day_text(day):
    if not day["known"]:
        return "No data"
    if not day["games"]:
        return "No Xbox"
    return ", ".join(f"{name} {minutes_text(m)}" for name, m in day["games"])


def day_html(day):
    """day_text with each duration kept on one line, so a wrapped list never strands a lone "min"."""
    if not day["known"] or not day["games"]:
        return html.escape(day_text(day))
    return ", ".join(f'{html.escape(name)} <span style="white-space:nowrap">{minutes_text(m)}</span>' for name, m in day["games"])


def top_text(week):
    return week["top"][0] if week["top"] else "No Xbox"


# ---- Email ----

def build_text(weeks, window, lead):
    lines = [lead, "", f"WEEK OF {date_range(window).upper()}"]
    for w in weeks:
        lines.append(f"{w['name']}: {minutes_text(w['total'])}, {minutes_text(w['average'])} a day, most played {top_text(w)}")
    for w in weeks:
        lines += ["", w["name"].upper(), "  Days"]
        lines += [f"    {day_label(d['date'])}  {minutes_text(d['total']) if d['known'] else 'No data'}" for d in w["days"]]
        lines.append("  Games this week")
        lines += [f"    {name}  {minutes_text(m)}" for name, m in w["games"]] or ["    No Xbox"]
        lines.append("  Day by day")
        lines += [f"    {day_label(d['date'])}  {day_text(d)}" for d in w["days"]]
    return "\n".join(lines) + "\n"


def summary_html(weeks):
    head = "padding:0 0 4px 0;font-size:12px;line-height:16px;color:" + SLATE
    rows = ["<tr>" + td(head, "") + td(head + ";text-align:right;padding-left:12px", "Week")
            + td(head + ";text-align:right;padding-left:12px", "Per day") + "</tr>"]
    for w in weeks:
        top = html.escape(top_text(w))
        cell = f"padding:10px 0;border-top:1px solid {TRACK};vertical-align:top"
        right = f"{cell};text-align:right;padding-left:12px;font-size:15px;line-height:22px;white-space:nowrap"
        rows.append("<tr>"
                    + td(cell, f'<div style="font-size:17px;line-height:22px;font-weight:600">{html.escape(w["name"])}</div>'
                                f'<div style="font-size:14px;line-height:20px;color:{SLATE}">{top}</div>')
                    + td(right + ";font-weight:600", minutes_text(w["total"]))
                    + td(right + f";color:{SLATE}", minutes_text(w["average"])) + "</tr>")
    return f'<table {TABLE} style="border-collapse:collapse;border-bottom:1px solid {TRACK}">{"".join(rows)}</table>'


def kid_html(w, scale):
    label = f"font-size:13px;line-height:20px;color:{SLATE}"
    days = []
    for d in w["days"]:
        percent = bar_percent(d["total"], scale)
        days.append("<tr>" + td(f"padding:3px 0;{label};width:34px", day_label(d["date"]))
                    + td("padding:3px 0;vertical-align:middle", bar_html(percent) if d["known"] else "")
                    + td(f"padding:3px 0 3px 10px;{label};text-align:right;white-space:nowrap;width:72px",
                          minutes_text(d["total"]) if d["known"] else "No data") + "</tr>")
    games = "".join("<tr>" + td("padding:2px 12px 2px 0;font-size:14px;line-height:20px", html.escape(name))
                    + td("padding:2px 0;font-size:14px;line-height:20px;text-align:right;white-space:nowrap", minutes_text(m))
                    + "</tr>" for name, m in w["games"])
    if not games:
        games = "<tr>" + td(f"padding:2px 0;font-size:14px;line-height:20px;color:{SLATE}", "No Xbox", 'colspan="2" ') + "</tr>"
    by_day = "".join(
        "<tr>" + td(f"padding:2px 0;vertical-align:top;{label};width:34px", day_label(d["date"]))
        + td("padding:2px 0;font-size:14px;line-height:20px"
              + (f";color:{SLATE}" if not d["games"] else ""), day_html(d)) + "</tr>"
        for d in w["days"])
    sub = f"padding:14px 0 4px 0;font-size:13px;line-height:18px;font-weight:600;color:{SLATE}"
    return (
        f'<table {TABLE} style="margin-top:28px"><tr>'
        + td("padding:0 0 8px 0;font-size:17px;line-height:22px;font-weight:600", html.escape(w["name"]))
        + td(f"padding:0 0 8px 0;font-size:15px;line-height:22px;text-align:right;color:{SLATE}", minutes_text(w["total"]))
        + f'</tr></table><table {TABLE}>{"".join(days)}</table>'
        + f'<div style="font-family:{FONT};{sub}">Games this week</div><table {TABLE}>{games}</table>'
        + f'<div style="font-family:{FONT};{sub}">Day by day</div><table {TABLE}>{by_day}</table>')


def build_html(weeks, lead):
    scale = max((d["total"] for w in weeks for d in w["days"]), default=0)
    return page_html(lead, summary_html(weeks) + "".join(kid_html(w, scale) for w in weeks))


def build_email(kids, window):
    """(subject, plain text, html) for a week. `kids` is collect()'s list."""
    weeks = ordered([kid_week(k, window) for k in kids])
    lead = headline(weeks)
    return subject_line(weeks, window), build_text(weeks, window, lead), build_html(weeks, lead)


# ---- Microsoft ----

API_JS = """async ([path, ms]) => {
  const tok = (document.querySelector('input[name="__RequestVerificationToken"]') || {}).value || null;
  const headers = {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'x-amc-jsonmode': 'CamelCase'};
  if (tok) headers['__RequestVerificationToken'] = tok;
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ms);
  try {
    const r = await fetch(path, {credentials: 'include', headers, signal: ctl.signal});
    return {status: r.status, body: r.ok ? await r.json() : null};
  } catch (e) {
    return {status: 0, error: String(e)};
  } finally {
    clearTimeout(timer);
  }
}"""


def signed_in(url):
    """Whether a page URL is the family site, not a Microsoft sign-in page."""
    parts = urllib.parse.urlparse(url)
    return parts.hostname == "account.microsoft.com" and parts.path.startswith("/family")


def user_agent(version, platform=None):
    """The normal Chrome user agent for a Chrome `version` like 159.0.8154.108 on `platform` (sys.platform by
    default); the fallback version's when it isn't one."""
    ok = re.fullmatch(r"\d+(\.\d+){3}", str(version or ""))
    token = PLATFORMS.get(platform or sys.platform, PLATFORMS["linux"])
    return USER_AGENT.format(platform=token, version=version if ok else FALLBACK_VERSION)


def browser_choice(platform=None):
    """The launch arguments for the browser to use: {"channel": "chrome"} for an installed Google Chrome, else
    {"executable_path": ...} for the system's Chromium, else {"channel": "chromium"} for Playwright's."""
    platform = platform or sys.platform
    chrome = CHROME_PATHS.get(platform)
    if chrome and pathlib.Path(chrome).exists():
        return {"channel": "chrome"}
    system = SYSTEM_CHROMIUM.get(platform)
    if system and pathlib.Path(system).exists():
        return {"executable_path": system}
    return {"channel": "chromium"}


def installed_user_agent(playwright, choice):
    """user_agent() for the browser the job launches, read from a throwaway launch."""
    try:
        browser = playwright.chromium.launch(**choice, headless=True, timeout=NAV_TIMEOUT_MS)
        try:
            return user_agent(browser.version)
        finally:
            browser.close()
    except Exception as err:  # the real launch comes next and reports a missing Chrome properly
        log.warning(f"couldn't read the browser's version ({type(err).__name__}); using {FALLBACK_VERSION}")
        return user_agent(None)


def launch(playwright, headless):
    PROFILE.mkdir(parents=True, exist_ok=True)
    choice = browser_choice()
    if choice.get("channel") != "chrome":
        log.info(f"Google Chrome isn't installed, so using {choice.get('executable_path') or 'Playwright’s Chromium'}")
    return playwright.chromium.launch_persistent_context(
        str(PROFILE), **choice, headless=headless, viewport={"width": 1280, "height": 900},
        user_agent=installed_user_agent(playwright, choice) if headless else None,
        args=["--disable-blink-features=AutomationControlled"], timeout=NAV_TIMEOUT_MS)


# ---- The saved sign-in, for a server ----

def session_cookies(cookies):
    """The cookies from a storage state that belong to SESSION_DOMAINS or their subdomains."""
    def wanted(domain):
        host = domain.lstrip(".").lower()
        return any(host == d or host.endswith("." + d) for d in SESSION_DOMAINS)
    return [c for c in cookies if wanted(str(c.get("domain") or ""))]


def encode_session(cookies):
    """The cookies as one line of base64 (gzipped JSON), which fits any secret store."""
    raw = json.dumps(cookies, separators=(",", ":"), sort_keys=True).encode()
    return base64.b64encode(gzip.compress(raw, mtime=0)).decode()


def decode_session(value):
    """encode_session's cookies back. Raises XboxError when the secret isn't one."""
    try:
        cookies = json.loads(gzip.decompress(base64.b64decode(value, validate=True)))
    except (binascii.Error, OSError, EOFError, ValueError, zlib.error):
        cookies = None
    if not (isinstance(cookies, list) and cookies
            and all(isinstance(c, dict) and {"name", "value", "domain"} <= c.keys() for c in cookies)):
        raise XboxError(f"the {SESSION_SECRET} secret isn't a saved sign-in; run {EXPORT_COMMAND} on a signed-in "
                        "machine and redeploy with --update-secrets")
    return cookies


def session_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def mark_loaded(value, profile=None):
    (profile or PROFILE).joinpath(SESSION_MARK).write_text(session_digest(value) + "\n")


def import_session(context, profile=None):
    """Load the xbox-session secret's cookies into the profile, unless this export was loaded already. Returns the
    secret when it loaded one, for mark_loaded() once the sign-in has worked and the browser has closed; until then a
    crash or a failed sign-in leaves the export to load again. After that the profile keeps whatever Microsoft
    refreshes, and a later export replaces it."""
    profile = profile or PROFILE
    try:
        if not keychain.exists(SESSION_SECRET):
            return None
        value = keychain.secret(SESSION_SECRET)
    except keychain.SecretError as err:
        log.warning(f"couldn't read the {SESSION_SECRET} secret: {err}")
        return None
    mark = profile / SESSION_MARK
    if mark.exists() and mark.read_text().strip() == session_digest(value):
        return None
    cookies = decode_session(value)
    context.add_cookies(cookies)
    log.info(f"loaded the saved Microsoft sign-in ({len(cookies)} cookies) from the {SESSION_SECRET} secret")
    return value


def mark_current(profile=None):
    """Mark the xbox-session secret, if there is one, as loaded: after a sign-in here, so a fresh sign-in isn't
    replaced by an older export."""
    try:
        if keychain.exists(SESSION_SECRET):
            mark_loaded(keychain.secret(SESSION_SECRET), profile)
    except keychain.SecretError as err:
        log.warning(f"couldn't read the {SESSION_SECRET} secret: {err}")


def store_session(value):
    """Write the xbox-session secret here: the Keychain on a Mac, lookout's private file store elsewhere."""
    if not machine.is_mac():
        keychain.store(SESSION_SECRET, value)
        return
    # `security -i` would keep the value off the command line but cuts lines at 4 KB, so for the moment `security`
    # runs, `ps` shows the value to any account on this Mac. The README's Duolingo token commands do the same.
    result = subprocess.run([keychain.SECURITY, "add-generic-password", "-U", "-a", getpass.getuser(),
                             "-s", SESSION_SECRET, "-w", value], capture_output=True, text=True)
    if result.returncode != 0:
        raise XboxError(f"couldn't store the {SESSION_SECRET} Keychain item: {result.stderr.strip() or 'no output'}")
    keychain.secret.cache_clear()


def save_session(cookies, profile=None):
    """Store the cookies as the xbox-session secret and mark them loaded here, so this machine's profile never takes
    its own export back over cookies Microsoft has refreshed since. Returns the cookie count."""
    value = encode_session(cookies)
    store_session(value)
    mark_loaded(value, profile)
    return len(cookies)


def export_session():
    """Save the profile's Microsoft sign-in as the xbox-session secret. Returns the exit code."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        context = launch(p, headless=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(FAMILY, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
            if not signed_in(page.url):
                print(f"Not signed in here; run {LOGIN_COMMAND} first.", file=sys.stderr)
                return 1
            cookies = session_cookies(context.storage_state()["cookies"])
        finally:
            context.close()
    if not cookies:
        print("The profile has no Microsoft cookies to save.", file=sys.stderr)
        return 1
    count = save_session(cookies)
    print(f"Saved the Microsoft sign-in ({count} cookies) as the {SESSION_SECRET} secret in {keychain.where()}.\n"
          "Send it to a server with: .venv/bin/lookout deploy <host> --job xbox --update-secrets")
    return 0


def api_get(page, path):
    """The JSON at a family-site path, fetched from inside the page so it carries the page's cookies and token."""
    result = page.evaluate(API_JS, [path, API_TIMEOUT_MS])
    status = result["status"]
    endpoint = path.split("?")[0]
    if status == 200:
        return result["body"]
    if status in (401, 403):
        raise SignInExpired()
    if status == 0:
        raise Transient(f"{endpoint}: {result.get('error') or 'network error'}")
    if status == 429 or status >= 500:
        raise Transient(f"{endpoint}: HTTP {status}")
    raise XboxError(f"Microsoft answered HTTP {status} for {endpoint}")


class Live:
    """What tick() uses to reach the outside world."""

    def __init__(self, cfg, sleep=time.sleep):
        self.cfg = cfg
        self.sleep = sleep

    def fetch(self):
        """[{"first_name", "puid", "report"}] for each child on the family roster, with a retry for a transient
        failure."""
        try:
            return with_retries(self._once, "xbox fetch", attempts=2, sleep=self.sleep)
        except KidError as err:  # with_retries' exhausted-retries error
            raise XboxError(str(err)) from None

    def _once(self):
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        zone = urllib.parse.quote(self.cfg["timezone"], safe="")
        try:
            with sync_playwright() as p:
                context = launch(p, headless=True)
                loaded = None
                try:
                    loaded = import_session(context)
                    page = context.pages[0] if context.pages else context.new_page()
                    page.set_default_timeout(NAV_TIMEOUT_MS)
                    page.goto(FAMILY, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
                    if not signed_in(page.url):
                        raise SignInExpired()
                    roster = api_get(page, "/family/api/roster")
                    children = []
                    for member in roster.get("members") or []:
                        if not member.get("isChild"):
                            continue
                        report = api_get(page, f"/family/api/xbox/app-limits/app-report-v3?childId={member['puid']}&timeZone={zone}")
                        children.append({"first_name": member["firstName"], "puid": member["puid"], "report": report.get("data") or {}})
                finally:
                    try:
                        context.close()
                    except PlaywrightError as err:
                        log.warning(f"closing the browser failed ({str(err).splitlines()[0] if str(err) else err})")
                if loaded:  # the sign-in worked, and closing wrote the cookies into the profile
                    mark_loaded(loaded)
                return children
        except PlaywrightError as err:
            raise Transient((str(err).splitlines() or [type(err).__name__])[0]) from None

    def send(self, subject, text, html_body):
        send_mail(dict(self.cfg, to=self.cfg["xbox"]["to"]), subject, text, html_body)


def login():
    """Open Chrome on the saved profile so the organizer can sign in; then report whether it worked."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        context = launch(p, headless=False)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(FAMILY)
            input("Sign in as the family organizer in the Chrome window (tick 'Stay signed in'), wait until the family "
                  "page shows, then press Return here: ")
            where = page.url.split("?")[0]
            ok = signed_in(page.url)
            print("Signed in." if ok else f"Not signed in yet (the window is at {where}).")
        finally:
            context.close()
    if ok:
        mark_current()


# ---- The run ----

def raw_week(kids, window):
    return {"window": [d.isoformat() for d in window], "kids": {k["name"]: k["usage"] for k in kids}}


def refresh_due(xbox, state, now):
    """(the slot to fetch for, every slot due) for a refresh due now, else None. A slot is due once its time today has
    passed and it isn't in today's `done` list. Only the latest due slot is fetched for, and a fetch that works marks
    them all done, so a machine that slept through 12:30 and woke at 4:15 makes one fetch, not two. A slot that
    failed is tried again after ATTEMPT_EVERY, and a slot that comes due after it is tried at once."""
    clock = now.strftime("%H:%M")
    rec = state.get("refresh") or {}
    today = rec if rec.get("date") == now.date().isoformat() else {}
    due = [slot for slot in refresh_slots(xbox) if slot <= clock and slot not in (today.get("done") or [])]
    if not due:
        return None
    last = today.get("attempt_at")
    if last and today.get("attempt_slot") == due[-1] and now - datetime.datetime.fromisoformat(last) < ATTEMPT_EVERY:
        return None
    return due[-1], due


def refresh_week(cfg, state_path, state, now, svc, *, weeks_dir=WEEKS):
    """Save the week under way so far, when a refresh slot is due, for the dashboard. The weekly send comes first: a
    week whose email is still to go leaves the refresh for a later run. The minutes go to <the week's send day>.json
    with `partial` and `fetched_at`, which the Saturday send replaces with the final week; a file that isn't partial
    is never overwritten."""
    xbox = cfg["xbox"]
    if pending_week(xbox, state, now) is not None:
        return
    due = refresh_due(xbox, state, now)
    if due is None:
        return
    slot, slots = due
    today = now.date().isoformat()
    old = state.get("refresh") or {}
    rec = {"date": today, "done": list(old.get("done") or []) if old.get("date") == today else []}
    if old.get("signin_expired"):
        rec["signin_expired"] = old["signin_expired"]
    rec.update(attempt_at=now.isoformat(), attempt_slot=slot)
    state["refresh"] = rec
    jsonfile.save(state_path, state, indent=None)
    try:
        children = svc.fetch()
    except SignInExpired:
        rec["signin_expired"] = now.isoformat()
        jsonfile.save(state_path, state, indent=None)
        raise
    first, send_day = in_progress(xbox, now.date())
    window = [first + datetime.timedelta(days=n) for n in range((now.date() - first).days + 1)]
    kids = collect(cfg, children, window, until=now)
    if not kids:
        raise XboxError("the family roster has no children")
    target = weeks_dir / f"{send_day.isoformat()}.json"
    try:
        saved = jsonfile.load(target, {})
    except ValueError:
        saved = {}  # a broken file holds nothing worth keeping
    sent = (state.get("weeks") or {}).get(send_day.isoformat(), {}).get("sent_at")
    if (saved and not saved.get("partial")) or sent:
        log.warning(f"{target.name} is a sent week, so the refresh leaves it alone")
    else:
        jsonfile.save(target, dict(raw_week(kids, window), partial=True, fetched_at=now.isoformat()))
    rec["done"] = sorted(set(rec["done"]) | set(slots))
    for key in ("attempt_at", "attempt_slot", "signin_expired"):
        rec.pop(key, None)
    jsonfile.save(state_path, state, indent=None)
    log.info(f"refreshed the week so far ({slot}): {target.name}")


def tick(cfg, state_path, now, svc, *, force=False, dry_run=False, weeks_dir=WEEKS, preview=PREVIEW):
    """One run. Returns the email's plain text when one was built, else None."""
    xbox = cfg["xbox"]
    state = jsonfile.load(state_path, {})
    if force or dry_run:
        day = latest_saturday(xbox, now.date())
    else:
        day = due_week(xbox, state, now)
        if day is None:
            refresh_week(cfg, state_path, state, now, svc, weeks_dir=weeks_dir)
            return None
        record(state, day, attempt_at=now.isoformat())
        jsonfile.save(state_path, state, indent=None)
    window = window_dates(day)
    try:
        children = svc.fetch()
    except SignInExpired:
        if not (force or dry_run):  # the dashboard shows this until the week sends or is skipped
            record(state, day, signin_expired=now.isoformat())
            jsonfile.save(state_path, state, indent=None)
        raise
    if not (force or dry_run):
        cleared = (state.get("weeks") or {}).get(day.isoformat(), {}).pop("signin_expired", None)
        cleared = (state.get("refresh") or {}).pop("signin_expired", None) or cleared
        if cleared:
            jsonfile.save(state_path, state, indent=None)  # the sign-in works again, so the dashboard's banner clears
    kids = collect(cfg, children, window)
    if not kids:
        raise XboxError("the family roster has no children")
    subject, text, html_body = build_email(kids, window)
    if dry_run:
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_text(html_body)
        print(f"Subject: {subject}\nTo: {', '.join(xbox['to'])}\n\n{text}\nHTML preview: {preview}")
        return text
    if not force:
        jsonfile.save(weeks_dir / f"{day.isoformat()}.json", raw_week(kids, window))
    try:
        svc.send(subject, text, html_body)
    except MailAttempted as err:
        if not force:
            record(state, day, sent_at=now.isoformat())  # it may have gone out; a second copy is worse than a miss
            jsonfile.save(state_path, state, indent=None)
        log.error(f"sendmail failed and may or may not have delivered: {err}")
        raise
    if not force:
        record(state, day, sent_at=now.isoformat())
        jsonfile.save(state_path, state, indent=None)
    log.info(f"sent: {subject}")
    return text


def load_config():
    cfg = load_kids_config()
    xbox = cfg.get("xbox")
    if not isinstance(xbox, dict):
        sys.exit(f"{CONFIG} has no 'xbox' block")
    for key in ("to", "send_day", "send_at"):
        if key not in xbox:
            sys.exit(f"{CONFIG}: the 'xbox' block has no {key!r}")
    if xbox["send_day"] not in WEEKDAYS:
        sys.exit(f"{CONFIG}: xbox send_day must be a weekday name like 'Saturday'")
    try:
        refresh_slots(xbox)
    except (ValueError, TypeError):
        sys.exit(f"{CONFIG}: xbox refresh_at must be a list of 'HH:MM' times like ['12:30', '16:00', '18:30']")
    return cfg


def run(command=None, *, dry_run=False, now=False):
    """The job, or `login`, `export-session`, or `fetch`. Returns the exit code."""
    if command == "login":
        login()
        return 0
    if command == "export-session":
        return export_session()

    def body():
        cfg = load_config()
        moment = datetime.datetime.now(ZoneInfo(cfg["timezone"]))
        svc = Live(cfg)
        if command == "fetch":
            window = window_dates(latest_saturday(cfg["xbox"], moment.date()))
            kids = collect(cfg, svc.fetch(), window)
            print(json.dumps({"window": [d.isoformat() for d in window],
                              "kids": {k["name"]: k["usage"] for k in kids}}, indent=1, sort_keys=True))
            return
        tick(cfg, STATE, moment, svc, force=now, dry_run=dry_run)

    job = joblog.Job("homeroom xbox", XBOX_LOG, title="Xbox week", log_hint=XBOX_JOB.rel(XBOX_LOG), quiet=True,
                     dry_run=dry_run or command == "fetch")
    return job.run(body)
