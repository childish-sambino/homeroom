"""Tests for homeroom.xbox: duration parsing, stitching the Saturday-to-Friday window across the report's two
Monday-to-Sunday weeks, roster matching, the send schedule, the email (subject, headline, ordering, bars, escaping), and
the refresh of the week so far. Synthetic data only; nothing touches the network or a browser.

    python -m unittest discover -s tests -p 'test_xbox.py' -v
"""

import contextlib
import datetime
import io
import logging
import pathlib
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from homeroom import xbox as kx
from homeroom.mail import MailAttempted

TZ = ZoneInfo("America/Chicago")
SATURDAY = datetime.date(2026, 12, 19)  # its window is Sat Dec 12 through Fri Dec 18
WINDOW = kx.window_dates(SATURDAY)
XBOX = {"to": ["parent@example.com"], "send_day": "Saturday", "send_at": "08:00"}
CFG = {"timezone": "America/Chicago", "from": "me@example.com", "to": ["a@example.com", "b@example.com"], "xbox": XBOX,
       "kids": [{"name": "Ann", "key": "ann"}, {"name": "Ben", "key": "ben", "xbox_name": "Benjamin"}]}


XBOX_REFRESH = dict(XBOX, refresh_at=["12:30", "16:00", "18:30"])
CFG_REFRESH = dict(CFG, xbox=XBOX_REFRESH)


def at(day, hour=8, minute=0):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


NAMES = {"x:game1": "Blocks", "x:game2": "Racer"}


def week(begin, hours, offset=0.0):
    """One report week from `begin` (a Monday, as Microsoft's weeks run, Monday through the Sunday six days later). `hours` is {app id: [(hour as the report writes it, usage)]}, where
    usage is "MM" minutes or a full "HH:MM:SS". The hours are grouped into daily buckets by the report's own date, as
    Microsoft does, so a Chicago evening sits in the next day's bucket."""
    first = datetime.date.fromisoformat(begin)
    usage = []
    for app_id, entries in hours.items():
        days = {}
        for stamp, usage_text in entries:
            full = usage_text if len(usage_text) == 8 else f"00:{usage_text}:00"
            days.setdefault(stamp[:10], []).append({"dateTime": stamp, "usage": full})
        usage.append({"preferredAppId": app_id, "dailyApplicationUsages": [
            {"date": f"{day}T00:00:00", "dayOfWeek": "x", "hourlyApplicationUsages": hs}
            for day, hs in sorted(days.items())]})
    return {"utcOffsetMinutes": offset, "beginDate": f"{begin}T00:00:00",
            "endDate": f"{first + datetime.timedelta(days=6)}T00:00:00", "appUsage": usage,
            "applications": [{"appId": a, "preferredAppId": a, "displayName": n} for a, n in NAMES.items()]}


def report(previous, current):
    return {"previousWeekUsage": previous, "currentWeekUsage": current}


def full_report():
    """The report as Microsoft sends it for Sat Dec 19 (UTC buckets; Chicago is six hours behind in December): the
    weeks Mon Dec 7 to Sun Dec 13 and Mon Dec 14 to Sun Dec 20. Sun Dec 13 local is split across both weeks: 11:00 CST
    in the previous week, 21:00 CST (03:00 UTC Monday) in the current one."""
    return report(
        week("2026-12-07", {"x:game1": [("2026-12-12T18:00:00", "60"), ("2026-12-12T19:00:00", "30"),
                                        ("2026-12-13T01:00:00", "10"),   # Sat Dec 12, 19:00 CST
                                        ("2026-12-13T17:00:00", "60")],  # Sun 11:00
                            "x:game2": [("2026-12-12T21:00:00", "20"), ("2026-12-13T20:00:00", "15")]}),
        week("2026-12-14", {"x:game1": [("2026-12-14T03:00:00", "30"),   # Sun 21:00, in Monday's UTC bucket
                                        ("2026-12-14T15:00:00", "45"),   # Mon 09:00
                                        ("2026-12-16T16:00:00", "60"), ("2026-12-16T17:00:00", "60"),
                                        ("2026-12-16T18:00:00", "10"),
                                        ("2026-12-17T17:00:00", "01"),
                                        ("2026-12-18T17:00:00", "30"),
                                        ("2026-12-19T05:00:00", "15")]}))  # Fri Dec 18, 23:00 CST


def kid_week(name="Ann", per_day=None):
    """A collect() kid whose days are `per_day`, a list of seven {game: minutes} dicts (Sat..Fri)."""
    return {"name": name, "usage": {d.isoformat(): m for d, m in zip(WINDOW, per_day or [{}] * 7)}}


class TimespanTest(unittest.TestCase):
    def test_plain_clock(self):
        self.assertEqual(kx.parse_timespan("01:26:00"), 5160)

    def test_fractional_seconds(self):
        self.assertAlmostEqual(kx.parse_timespan("01:18:08.5714285"), 4688.5714285)

    def test_day_prefix(self):
        self.assertEqual(kx.parse_timespan("1.02:00:00"), 86400 + 7200)

    def test_garbage_is_an_error(self):
        with self.assertRaises(ValueError):
            kx.parse_timespan("about an hour")


class WindowTest(unittest.TestCase):
    def test_the_window_is_the_seven_days_before_the_saturday(self):
        self.assertEqual([d.isoformat() for d in WINDOW],
                         ["2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"])
        self.assertEqual(WINDOW[0].weekday(), 5)  # Saturday

    def test_days_are_rebucketed_from_utc_hours_into_local_days_across_the_two_report_weeks(self):
        usage = kx.week_usage(full_report(), WINDOW, TZ)
        self.assertEqual(list(usage), [d.isoformat() for d in WINDOW])
        self.assertEqual(usage["2026-12-12"], {"Blocks": 100, "Racer": 20})  # 60 + 30 by UTC date, 10 more at 01:00 UTC
        self.assertEqual(usage["2026-12-13"], {"Blocks": 90, "Racer": 15})  # 60 from the previous week, 30 from the current
        self.assertEqual(usage["2026-12-14"], {"Blocks": 45})
        self.assertEqual(usage["2026-12-15"], {})  # a quiet day is covered and empty
        self.assertEqual(usage["2026-12-16"], {"Blocks": 130})
        self.assertEqual(usage["2026-12-18"], {"Blocks": 45})  # 30, plus 15 at 05:00 UTC the next morning

    def test_play_at_one_utc_lands_on_the_previous_local_day(self):
        data = report(week("2026-12-07", {}), week("2026-12-14", {"x:game1": [("2026-12-14T01:00:00", "40")]}))
        usage = kx.week_usage(data, WINDOW, TZ)
        self.assertEqual(usage["2026-12-13"], {"Blocks": 40})
        self.assertEqual(usage["2026-12-14"], {})

    def test_the_reports_own_offset_is_honored(self):
        local = report(week("2026-12-07", {"x:game1": [("2026-12-13T19:00:00", "40")]}, offset=-360.0),
                       week("2026-12-14", {}, offset=-360.0))
        self.assertEqual(kx.week_usage(local, WINDOW, TZ)["2026-12-13"], {"Blocks": 40})
        self.assertEqual(kx.week_usage(local, WINDOW, TZ)["2026-12-14"], {})

    def test_a_week_across_the_clock_change_uses_the_offset_in_force_each_hour(self):
        # Clocks fall back at 2 AM on Sun Nov 1 2026: CDT (UTC-5) before, CST (UTC-6) after.
        saturday = datetime.date(2026, 11, 7)
        window = kx.window_dates(saturday)
        data = report(week("2026-10-26", {"x:game1": [("2026-10-31T18:00:00", "05"),
                                                      ("2026-11-01T04:00:00", "10"),   # Sat Oct 31, 23:00 CDT
                                                      ("2026-11-01T05:00:00", "20")]}),  # Sun Nov 1, 00:00 CDT
                      week("2026-11-02", {"x:game1": [("2026-11-02T05:00:00", "30"),   # Sun Nov 1, 23:00 CST
                                                      ("2026-11-02T06:00:00", "40")]}))  # Mon Nov 2, 00:00 CST
        usage = kx.week_usage(data, window, TZ)
        self.assertEqual(usage["2026-10-31"], {"Blocks": 15})
        self.assertEqual(usage["2026-11-01"], {"Blocks": 50})  # a 25-hour day
        self.assertEqual(usage["2026-11-02"], {"Blocks": 40})

    def test_a_game_under_half_a_minute_is_dropped_and_a_minute_rounds(self):
        data = report(week("2026-12-07", {"x:game1": [("2026-12-13T17:00:00", "00:00:20")]}),
                      week("2026-12-14", {"x:game1": [("2026-12-14T17:00:00", "00:00:40")]}))
        usage = kx.week_usage(data, WINDOW, TZ)
        self.assertEqual(usage["2026-12-13"], {})
        self.assertEqual(usage["2026-12-14"], {"Blocks": 1})

    def test_one_title_under_two_app_ids_is_one_game(self):
        data = report(None, week("2026-12-14", {"x:game1": [("2026-12-14T17:00:00", "10")]}))
        data["currentWeekUsage"]["applications"].append({"appId": "x:other", "preferredAppId": "x:other", "displayName": "Blocks"})
        data["currentWeekUsage"]["appUsage"].append({"preferredAppId": "x:other", "dailyApplicationUsages": [
            {"date": "2026-12-14T00:00:00", "hourlyApplicationUsages": [{"dateTime": "2026-12-14T17:00:00", "usage": "00:05:00"}]}]})
        self.assertEqual(kx.week_usage(data, WINDOW, TZ)["2026-12-14"], {"Blocks": 15})

    def test_a_local_day_the_report_only_partly_covers_is_left_out(self):
        # Only the current week: Sun Dec 13 local began at 06:00 UTC Dec 13, before the report's first hour.
        current_only = report(None, week("2026-12-14", {"x:game1": [("2026-12-14T17:00:00", "60")]}))
        usage = kx.week_usage(current_only, WINDOW, TZ)
        self.assertNotIn("2026-12-13", usage)
        self.assertEqual(sorted(usage)[0], "2026-12-14")
        # Only the previous week: Sun Dec 13 and every day after it ends past the report's last hour.
        previous_only = report(week("2026-12-07", {"x:game1": [("2026-12-12T18:00:00", "60")]}), None)
        self.assertEqual(kx.week_usage(previous_only, WINDOW, TZ), {"2026-12-12": {"Blocks": 60}})
        # The day under way needs the report to reach into it from local midnight: Sun Dec 13 at 8:00 PM CST is
        # after the current week begins (00:00 UTC Dec 14) but the day started at 06:00 UTC Dec 13.
        self.assertNotIn("2026-12-13", kx.week_usage(current_only, WINDOW, TZ, until=at(13, 20)))

    def test_a_child_with_no_report_has_no_days(self):
        self.assertEqual(kx.week_usage({}, WINDOW, TZ), {})
        self.assertEqual(kx.week_usage({"previousWeekUsage": None, "currentWeekUsage": None}, WINDOW, TZ), {})

    def test_an_app_with_no_name_gets_a_plain_one(self):
        data = report(None, week("2026-12-14", {"x:mystery": [("2026-12-14T17:00:00", "10")]}))
        self.assertEqual(kx.week_usage(data, WINDOW, TZ)["2026-12-14"], {"An unnamed app": 10})


class UserAgentTest(unittest.TestCase):
    def test_the_installed_chrome_version_goes_into_the_user_agent(self):
        self.assertIn("Chrome/171.0.9000.12 Safari", kx.user_agent("171.0.9000.12"))

    def test_an_unreadable_version_falls_back(self):
        for version in (None, "", "Chrome", "171"):
            self.assertIn(f"Chrome/{kx.FALLBACK_VERSION} Safari", kx.user_agent(version))
        self.assertNotIn("Headless", kx.user_agent("171.0.9000.12"))


class FakeBrowser:
    version = "143.0.7499.4"

    def close(self):
        pass


class FakeChromium:
    def __init__(self):
        self.launches, self.persistent = [], []

    def launch(self, **kwargs):
        self.launches.append(kwargs)
        return FakeBrowser()

    def launch_persistent_context(self, profile, **kwargs):
        self.persistent.append(kwargs)


class BrowserChoiceTest(unittest.TestCase):
    """A server or Linux on ARM has no Google Chrome, so the job uses the system's Chromium there, else Playwright's
    full Chromium in its "chromium" channel. The default headless shell gets an HTTP/2 reset from Microsoft."""

    def launch_with(self, chrome_installed, platform, system_chromium=False):
        tmp = pathlib.Path(tempfile.mkdtemp())
        chrome, system = tmp / "chrome", tmp / "chromium"
        if chrome_installed:
            chrome.write_text("")
        if system_chromium:
            system.write_text("")
        playwright = mock.Mock(chromium=FakeChromium())
        with mock.patch.object(kx, "PROFILE", tmp / "profile"), mock.patch.object(kx.sys, "platform", platform), \
                mock.patch.dict(kx.CHROME_PATHS, {platform: str(chrome)}), \
                mock.patch.dict(kx.SYSTEM_CHROMIUM, {platform: str(system)}):
            kx.launch(playwright, headless=True)
        return playwright.chromium, str(system)

    def test_a_server_with_the_system_chromium_uses_it_for_both_launches(self):
        chromium, system = self.launch_with(chrome_installed=False, platform="linux", system_chromium=True)
        for launch in (chromium.launches[0], chromium.persistent[0]):
            self.assertEqual(launch["executable_path"], system)
            self.assertNotIn("channel", launch)
        self.assertIn("X11; Linux x86_64", chromium.persistent[0]["user_agent"])

    def test_without_chrome_or_a_system_chromium_both_launches_use_full_chromium_not_the_headless_shell(self):
        chromium, _ = self.launch_with(chrome_installed=False, platform="linux")
        self.assertEqual(chromium.launches[0]["channel"], "chromium")
        self.assertEqual(chromium.persistent[0]["channel"], "chromium")
        agent = chromium.persistent[0]["user_agent"]
        self.assertIn("X11; Linux x86_64", agent)
        self.assertIn("Chrome/143.0.7499.4 Safari", agent)

    def test_an_installed_chrome_is_used_with_a_mac_user_agent_on_a_mac(self):
        chromium, _ = self.launch_with(chrome_installed=True, platform="darwin", system_chromium=True)
        self.assertEqual(chromium.launches[0]["channel"], "chrome")
        self.assertEqual(chromium.persistent[0]["channel"], "chrome")
        self.assertIn("Macintosh", chromium.persistent[0]["user_agent"])


def cookie(domain, name="c", value="v"):
    return {"name": name, "value": value, "domain": domain, "path": "/", "expires": -1, "httpOnly": True,
            "secure": True, "sameSite": "None"}


class FakePage:
    def __init__(self, lands_on):
        self.url = None
        self.lands_on = lands_on

    def set_default_timeout(self, ms):
        pass

    def goto(self, url, **kwargs):
        self.url = self.lands_on

    def evaluate(self, script, args):
        return {"status": 200, "body": {"members": []}}


class FakeContext:
    def __init__(self, lands_on=kx.FAMILY):
        self.added, self.closed = [], False
        self.pages = [FakePage(lands_on)]

    def add_cookies(self, cookies):
        self.added.append(cookies)

    def close(self):
        self.closed = True


class SavedSessionTest(unittest.TestCase):
    """A server borrows the sign-in: export on a signed-in machine, the secret travels, the server loads it once."""

    def setUp(self):
        self.profile = pathlib.Path(tempfile.mkdtemp())
        self.store = {}
        patches = [mock.patch.object(kx.keychain, "exists", lambda name: name in self.store),
                   mock.patch.object(kx.keychain, "secret", lambda name: self.store[name]),
                   mock.patch.object(kx, "store_session", lambda value: self.store.update({kx.SESSION_SECRET: value}))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def export(self, cookies):
        """An export made on another machine: the secret changes, this profile's mark doesn't."""
        self.store[kx.SESSION_SECRET] = kx.encode_session(cookies)

    def test_only_microsoft_sign_in_cookies_are_exported(self):
        cookies = [cookie(".account.microsoft.com"), cookie("login.live.com"), cookie(".login.microsoftonline.com"),
                   cookie(".microsoft.com"), cookie(".bing.com"), cookie(".rubiconproject.com"),
                   cookie("notmicrosoft.com"), cookie(".live.com.example.net")]
        kept = [c["domain"] for c in kx.session_cookies(cookies)]
        self.assertEqual(kept, [".account.microsoft.com", "login.live.com", ".login.microsoftonline.com", ".microsoft.com"])

    def fetch(self, context):
        """Live._once against a fake browser: the real load, sign-in check, close, and mark."""
        sync_api = mock.Mock(Error=type("PlaywrightError", (Exception,), {}),
                             sync_playwright=lambda: contextlib.nullcontext(mock.Mock()))
        with mock.patch.dict(kx.sys.modules, {"playwright": mock.Mock(sync_api=sync_api), "playwright.sync_api": sync_api}), \
                mock.patch.object(kx, "launch", return_value=context), mock.patch.object(kx, "PROFILE", self.profile):
            return kx.Live(CFG, sleep=lambda s: None)._once()

    def test_the_server_loads_an_export_once_and_then_keeps_its_own_refreshed_cookies(self):
        sign_in = [cookie(".login.live.com", f"c{n}", "x" * 300) for n in range(40)]
        self.export(sign_in)
        first = FakeContext()
        self.assertEqual(self.fetch(first), [])
        self.assertEqual(first.added, [sign_in])
        later = FakeContext()  # next week's run, same secret
        self.fetch(later)
        self.assertEqual(later.added, [])

    def test_a_sign_in_that_fails_leaves_the_export_to_load_again(self):
        self.export([cookie(".live.com")])
        context = FakeContext(lands_on="https://login.live.com/oauth20_authorize.srf")
        with self.assertRaises(kx.SignInExpired):
            self.fetch(context)
        self.assertTrue(context.closed)
        self.assertFalse((self.profile / kx.SESSION_MARK).exists())
        self.fetch(retry := FakeContext())
        self.assertEqual(len(retry.added), 1)

    def test_a_new_export_is_loaded_over_the_old_one(self):
        self.export([cookie(".live.com", value="old")])
        self.fetch(FakeContext())
        self.export([cookie(".live.com", value="new")])
        context = FakeContext()
        self.fetch(context)
        self.assertEqual(context.added[0][0]["value"], "new")

    def test_the_exporting_machine_never_loads_its_own_export_back(self):
        kx.save_session([cookie(".live.com")], self.profile)
        context = FakeContext()
        self.fetch(context)
        self.assertEqual(context.added, [])

    def test_a_sign_in_here_keeps_an_older_export_from_replacing_it(self):
        self.export([cookie(".live.com", value="older")])
        kx.mark_current(self.profile)  # what `xbox login` does after it signs in
        context = FakeContext()
        self.fetch(context)
        self.assertEqual(context.added, [])

    def test_no_secret_means_the_profile_is_used_as_it_is(self):
        context = FakeContext()
        self.fetch(context)
        self.assertEqual(context.added, [])
        self.assertFalse((self.profile / kx.SESSION_MARK).exists())

    def test_a_secret_that_isnt_an_export_fails_with_the_export_command_and_closes_the_browser(self):
        corrupt = bytearray(kx.gzip.compress(b"[" + b'{"name": "c"},' * 200 + b"{}]"))
        corrupt[20:40] = b"\xff" * 20  # a gzip header over a broken deflate body
        for value in ("pasted-a-password", kx.base64.b64encode(kx.gzip.compress(b'{"cookies": []}')).decode(),
                      kx.base64.b64encode(bytes(corrupt)).decode()):
            self.store[kx.SESSION_SECRET] = value
            context = FakeContext()
            with self.assertRaises(kx.XboxError) as caught:
                self.fetch(context)
            self.assertIn(kx.EXPORT_COMMAND, str(caught.exception))
            self.assertTrue(context.closed)
            self.assertFalse((self.profile / kx.SESSION_MARK).exists())


class RosterTest(unittest.TestCase):
    def child(self, first, report_=None):
        return {"first_name": first, "puid": "1", "report": report_ or full_report()}

    def test_names_match_the_config_by_first_name_and_by_xbox_name(self):
        kids = kx.collect(CFG, [self.child("ann"), self.child("Benjamin")], WINDOW)
        self.assertEqual([k["name"] for k in kids], ["Ann", "Ben"])

    def test_a_child_with_no_config_match_keeps_the_roster_name(self):
        kids = kx.collect(CFG, [self.child("Cy")], WINDOW)
        self.assertEqual(kids[0]["name"], "Cy")
        self.assertEqual(kids[0]["usage"]["2026-12-16"], {"Blocks": 130})

    def test_a_child_whose_report_has_no_data_shows_every_day_as_unknown(self):
        week_ = kx.kid_week(kx.collect(CFG, [{"first_name": "Ann", "puid": "1", "report": {}}], WINDOW)[0], WINDOW)
        self.assertEqual([kx.day_text(d) for d in week_["days"]], ["No data"] * 7)


class ScheduleTest(unittest.TestCase):
    def due(self, state, now):
        return kx.due_week(XBOX, state, now)

    def test_nothing_before_saturday_at_eight(self):
        self.assertIsNone(self.due({}, at(19, 7, 59)))  # last Saturday's week is past the catch-up
        self.assertIsNone(self.due({}, at(16, 12)))

    def test_saturday_at_eight_is_due_once(self):
        state = {}
        self.assertEqual(self.due(state, at(19, 8, 0)), SATURDAY)
        kx.record(state, SATURDAY, sent_at=at(19).isoformat())
        self.assertIsNone(self.due(state, at(19, 8, 15)))
        self.assertIsNone(self.due(state, at(19, 23, 59)))

    def test_a_mac_asleep_saturday_morning_sends_on_wake_for_the_same_week(self):
        self.assertEqual(self.due({}, at(19, 14, 30)), SATURDAY)
        self.assertEqual(self.due({}, at(20, 9)), SATURDAY)  # Sunday wake

    def test_a_week_gone_cold_is_skipped(self):
        self.assertIsNone(self.due({}, at(23, 12)))  # Wednesday: past the catch-up

    def test_the_next_saturday_is_a_new_week(self):
        state = {}
        kx.record(state, SATURDAY, sent_at=at(19).isoformat())
        self.assertEqual(self.due(state, datetime.datetime(2026, 12, 26, 8, 0, tzinfo=TZ)), datetime.date(2026, 12, 26))

    def test_a_failing_week_waits_an_hour_between_launches(self):
        state = {}
        kx.record(state, SATURDAY, attempt_at=at(19, 8, 0).isoformat())
        self.assertIsNone(self.due(state, at(19, 8, 45)))
        self.assertEqual(self.due(state, at(19, 9, 0)), SATURDAY)

    def test_state_keeps_a_dozen_weeks(self):
        state = {}
        for n in range(20):
            kx.record(state, SATURDAY + datetime.timedelta(days=7 * n), sent_at="x")
        self.assertEqual(len(state["weeks"]), kx.KEEP_WEEKS)
        self.assertIn((SATURDAY + datetime.timedelta(days=7 * 19)).isoformat(), state["weeks"])

    def test_now_uses_the_latest_saturday_even_before_send_time(self):
        self.assertEqual(kx.latest_saturday(XBOX, datetime.date(2026, 12, 19)), SATURDAY)
        self.assertEqual(kx.latest_saturday(XBOX, datetime.date(2026, 12, 23)), SATURDAY)


class EmailTest(unittest.TestCase):
    def weeks(self, *kids):
        return kx.ordered([kx.kid_week(k, WINDOW) for k in kids])

    def test_kids_are_ordered_by_most_time_first_and_the_subject_says_so(self):
        ann = kid_week("Ann", [{"Blocks": 60}] * 7)  # 7 h
        ben = kid_week("Ben", [{"Blocks": 90}] * 7)  # 10.5 h
        cy = kid_week("Cy", [{"Blocks": 5}] + [{}] * 6)
        weeks = self.weeks(ann, ben, cy)
        self.assertEqual([w["name"] for w in weeks], ["Ben", "Ann", "Cy"])
        self.assertEqual(kx.subject_line(weeks, WINDOW), "Xbox week of Dec 12–18: Ben 10.5 h, Ann 7 h, Cy 5 min")

    def test_a_week_across_a_month_end_names_both_months(self):
        window = kx.window_dates(datetime.date(2027, 1, 2))
        self.assertEqual(kx.date_range(window), "Dec 26–Jan 1")

    def test_hours_round_to_the_nearest_half(self):
        self.assertEqual([kx.hours_text(m) for m in (0, 45, 60, 74, 76, 545, 570)],
                         ["0 h", "45 min", "1 h", "1 h", "1.5 h", "9 h", "9.5 h"])

    def test_durations_read_as_words_not_clocks(self):
        self.assertEqual([kx.minutes_text(m) for m in (0, 45, 60, 86, 130)], ["0 min", "45 min", "1 h", "1 h 26 min", "2 h 10 min"])

    def test_headline_names_the_top_game_and_the_biggest_day(self):
        ann = kid_week("Ann", [{"Blocks": 30}] * 6 + [{"Blocks": 130}])
        headline = kx.headline(self.weeks(ann, kid_week("Ben", [{"Racer": 10}] + [{}] * 6)))
        self.assertEqual(headline, "Blocks was most of the week. Ann’s biggest day was Friday at 2 h 10 min.")

    def test_headline_when_no_game_has_most_of_the_time(self):
        weeks = self.weeks(kid_week("Ann", [{"Blocks": 35, "Racer": 35, "Cards": 30}] * 7))
        self.assertTrue(kx.headline(weeks).startswith("Blocks was the most played game."))

    def test_a_week_with_no_play_says_so(self):
        weeks = self.weeks(kid_week("Ann"), kid_week("Ben"))
        self.assertEqual(kx.headline(weeks), "No Xbox play this week.")
        self.assertEqual(kx.subject_line(weeks, WINDOW), "Xbox week of Dec 12–18: no Xbox")

    def test_per_kid_numbers(self):
        w = kx.kid_week(kid_week("Ann", [{"Blocks": 60, "Racer": 30}, {"Blocks": 30}] + [{}] * 5), WINDOW)
        self.assertEqual((w["total"], w["average"], w["top"]), (120, 17, ("Blocks", 90)))
        self.assertEqual(w["games"], [("Blocks", 90), ("Racer", 30)])

    def test_the_average_skips_days_the_report_didnt_cover(self):
        usage = {d.isoformat(): {"Blocks": 60} for d in WINDOW[1:]}  # the Saturday is missing
        w = kx.kid_week({"name": "Ann", "usage": usage}, WINDOW)
        self.assertEqual(w["average"], 60)
        self.assertEqual(kx.day_text(w["days"][0]), "No data")

    def test_bars_scale_to_the_longest_day_across_all_kids(self):
        self.assertEqual([kx.bar_percent(m, 120) for m in (120, 60, 30, 1, 0)], [100, 50, 25, 3, 0])
        ann = kid_week("Ann", [{"Blocks": 60}] + [{}] * 6)
        ben = kid_week("Ben", [{"Blocks": 120}] + [{}] * 6)
        out = kx.build_html(self.weeks(ann, ben), "lead")
        self.assertIn('width="100%" height="10"', out)  # Ben's longest day
        self.assertIn('width="50%" height="10"', out)  # Ann's hour, against Ben's two

    def test_a_day_with_no_play_draws_an_empty_outline_not_a_bar(self):
        out = kx.build_html(self.weeks(kid_week("Ann", [{"Blocks": 60}] + [{}] * 6)), "lead")
        self.assertEqual(out.count(f"border:1px solid {kx.TRACK};border-radius:6px"), 6)  # the six quiet days
        self.assertEqual(out.count(f"background-color:{kx.PATH_GREEN}"), 1)

    def test_a_game_name_is_escaped_in_the_html_and_left_alone_in_the_text(self):
        name = 'Tom & "Jerry" <b>'
        subject, text, out = kx.build_email([kid_week("Ann", [{name: 45}] + [{}] * 6)], WINDOW)
        self.assertIn("Tom &amp; &quot;Jerry&quot; &lt;b&gt;", out)
        self.assertNotIn("<b>", out)
        self.assertIn(name, text)

    def test_the_text_part_mirrors_the_html_order(self):
        _, text, out = kx.build_email([kid_week("Ann", [{"Blocks": 45}] + [{}] * 6)], WINDOW)
        order = ["Blocks was most", "WEEK OF DEC 12–18", "ANN", "Games this week", "Day by day"]
        spots = [text.index(s) for s in order]
        self.assertEqual(spots, sorted(spots))
        html_order = ["Blocks was most", ">Week<", ">Ann<", "Games this week", "Day by day"]
        spots = [out.index(s) for s in html_order]
        self.assertEqual(spots, sorted(spots))


class RunTest(unittest.TestCase):
    class Svc:
        def __init__(self, children):
            self.children, self.fetches, self.sent = children, 0, []

        def fetch(self):
            self.fetches += 1
            return self.children

        def send(self, subject, text, html_body):
            self.sent.append((subject, text, html_body))

    def setUp(self):
        logging.disable(logging.CRITICAL)  # the job's log lines would land on the test run's stderr
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.state = self.dir / "state.json"
        self.svc = self.Svc([{"first_name": "Ann", "puid": "1", "report": full_report()}])

    def tick(self, now, **kwargs):
        return kx.tick(CFG, self.state, now, self.svc, weeks_dir=self.dir / "weeks", preview=self.dir / "p.html", **kwargs)

    def test_before_the_send_time_nothing_is_fetched(self):
        self.assertIsNone(self.tick(at(19, 7, 59)))
        self.assertEqual(self.svc.fetches, 0)

    def test_the_week_is_sent_once_recorded_and_its_minutes_saved(self):
        self.assertIsNotNone(self.tick(at(19, 8, 5)))
        self.assertIsNone(self.tick(at(19, 8, 20)))
        self.assertEqual((self.svc.fetches, len(self.svc.sent)), (1, 1))
        self.assertTrue(kx.jsonfile.load(self.state)["weeks"]["2026-12-19"]["sent_at"])
        saved = kx.jsonfile.load(self.dir / "weeks/2026-12-19.json")
        self.assertEqual(saved["kids"]["Ann"]["2026-12-16"], {"Blocks": 130})

    def test_a_failed_fetch_is_not_recorded_as_sent_and_waits_an_hour(self):
        def boom():
            raise kx.SignInExpired()

        self.svc.fetch = boom
        with self.assertRaises(kx.SignInExpired) as caught:
            self.tick(at(19, 8, 0))
        self.assertIn(kx.LOGIN_COMMAND, str(caught.exception))
        state = kx.jsonfile.load(self.state)["weeks"]["2026-12-19"]
        self.assertNotIn("sent_at", state)
        self.assertEqual(state["signin_expired"], at(19, 8, 0).isoformat())
        self.assertIsNone(self.tick(at(19, 8, 30)))  # inside the hour: the browser isn't relaunched
        self.assertEqual(len(self.svc.sent), 0)

    def test_a_fetch_that_fails_another_way_is_not_called_an_expired_sign_in(self):
        def boom():
            raise kx.XboxError("Microsoft answered HTTP 404 for /x")

        self.svc.fetch = boom
        with self.assertRaises(kx.XboxError):
            self.tick(at(19, 8, 0))
        week = kx.jsonfile.load(self.state)["weeks"]["2026-12-19"]
        self.assertIn("attempt_at", week)
        self.assertNotIn("signin_expired", week)

    def test_a_fetch_that_works_again_clears_the_expired_sign_in_mark(self):
        children = self.svc.children
        self.svc.fetch = lambda: (_ for _ in ()).throw(kx.SignInExpired())
        with self.assertRaises(kx.SignInExpired):
            self.tick(at(19, 8, 0))
        self.assertIn("signin_expired", kx.jsonfile.load(self.state)["weeks"]["2026-12-19"])
        self.svc.fetch = lambda: children
        self.tick(at(19, 9, 5))
        week = kx.jsonfile.load(self.state)["weeks"]["2026-12-19"]
        self.assertNotIn("signin_expired", week)
        self.assertIn("sent_at", week)

    def test_an_expired_sign_in_on_a_dry_run_or_a_forced_send_writes_no_state(self):
        def boom():
            raise kx.SignInExpired()

        self.svc.fetch = boom
        for kwargs in (dict(dry_run=True), dict(force=True)):
            with self.assertRaises(kx.SignInExpired):
                self.tick(at(19, 8, 0), **kwargs)
            self.assertFalse(self.state.exists())

    def test_a_failure_after_sendmail_counts_as_sent_and_is_not_retried(self):
        def fail(subject, text, html_body):
            raise MailAttempted("SMTPServerDisconnected: gone")

        self.svc.send = fail
        with self.assertRaises(MailAttempted):
            self.tick(at(19, 8, 0))
        self.assertTrue(kx.jsonfile.load(self.state)["weeks"]["2026-12-19"]["sent_at"])
        self.assertIsNone(self.tick(at(19, 9, 30)))  # past the hour, still not due: no second copy
        self.assertEqual(self.svc.fetches, 1)

    def test_dry_run_sends_and_saves_nothing_but_writes_the_preview(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.tick(at(19, 7), dry_run=True)
        self.assertIn("Subject: Xbox week of Dec 12–18: Ann ", out.getvalue())
        self.assertEqual(self.svc.sent, [])
        self.assertFalse(self.state.exists())
        self.assertIn("<!doctype html>", (self.dir / "p.html").read_text())

    def test_now_sends_without_using_up_the_week(self):
        self.tick(at(19, 7), force=True)
        self.assertEqual(len(self.svc.sent), 1)
        self.assertFalse(self.state.exists())

    def test_sign_in_check(self):
        self.assertTrue(kx.signed_in("https://account.microsoft.com/family/home"))
        self.assertFalse(kx.signed_in("https://login.live.com/login.srf?wa=wsignin1.0"))
        self.assertFalse(kx.signed_in("https://account.microsoft.com/auth/complete-signin"))


class RefreshTest(unittest.TestCase):
    """The week-so-far refresh. Wed Dec 23 is in the week that began Sat Dec 19 and is emailed Sat Dec 26."""

    class Svc(RunTest.Svc):
        error = None

        def fetch(self):
            self.fetches += 1
            if self.error:
                raise self.error
            return self.children

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.state, self.weeks = self.dir / "state.json", self.dir / "weeks"
        so_far = report(week("2026-12-14", {"x:game1": [("2026-12-19T17:00:00", "30")]}),  # Sat Dec 19, 11:00 CST
                        week("2026-12-21", {"x:game1": [("2026-12-22T22:00:00", "45")]}))  # Tue Dec 22, 16:00 CST
        self.svc = self.Svc([{"first_name": "Ann", "puid": "1", "report": so_far}])

    def tick(self, now, cfg=CFG_REFRESH, **kwargs):
        return kx.tick(cfg, self.state, now, self.svc, weeks_dir=self.weeks, preview=self.dir / "p.html", **kwargs)

    def saved(self, name):
        return kx.jsonfile.load(self.weeks / f"{name}.json")

    def test_a_slot_is_due_once_its_time_has_passed_and_only_once(self):
        self.tick(at(23, 12, 29))
        self.assertEqual(self.svc.fetches, 0)
        self.tick(at(23, 12, 30))
        self.tick(at(23, 12, 45))
        self.assertEqual(self.svc.fetches, 1)
        saved = self.saved("2026-12-26")
        self.assertEqual((saved["partial"], saved["fetched_at"]), (True, at(23, 12, 30).isoformat()))
        self.assertEqual(saved["window"], ["2026-12-19", "2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23"])
        self.assertEqual(saved["kids"]["Ann"], {"2026-12-19": {"Blocks": 30}, "2026-12-20": {}, "2026-12-21": {},
                                                "2026-12-22": {"Blocks": 45}, "2026-12-23": {}})
        self.tick(at(23, 16, 0))
        self.assertEqual(self.svc.fetches, 2)
        self.assertEqual(self.saved("2026-12-26")["fetched_at"], at(23, 16, 0).isoformat())
        self.assertEqual(self.svc.sent, [])

    def test_slots_are_off_unless_the_config_names_them(self):
        self.tick(at(23, 17, 0), cfg=CFG)
        self.assertEqual(self.svc.fetches, 0)
        self.assertFalse(self.weeks.exists())

    def test_slots_overdue_together_are_one_fetch(self):
        self.tick(at(23, 17, 5))  # a machine that slept through 12:30 and 16:00
        self.tick(at(23, 17, 20))
        self.assertEqual(self.svc.fetches, 1)
        self.assertEqual(kx.jsonfile.load(self.state)["refresh"]["done"], ["12:30", "16:00"])
        self.tick(at(23, 18, 30))
        self.assertEqual(self.svc.fetches, 2)
        self.tick(at(24, 12, 30))  # a new day starts with no slot done
        self.assertEqual(self.svc.fetches, 3)

    def test_a_failing_refresh_retries_hourly_and_gives_up_when_the_next_slot_is_due(self):
        self.svc.error = kx.XboxError("Microsoft answered HTTP 404 for /x")
        for now in (at(23, 12, 30), at(23, 12, 45), at(23, 13, 29), at(23, 13, 30), at(23, 14, 15), at(23, 14, 30)):
            with contextlib.suppress(kx.XboxError):
                self.tick(now)
        self.assertEqual(self.svc.fetches, 3)  # 12:30, 13:30, 14:30
        with contextlib.suppress(kx.XboxError):
            self.tick(at(23, 15, 30))
        with contextlib.suppress(kx.XboxError):
            self.tick(at(23, 16, 0))  # the 4:00 slot is new, so it doesn't wait out the hour
        self.assertEqual(self.svc.fetches, 5)
        self.svc.error = None
        self.tick(at(23, 16, 15))  # inside the hour of the 4:00 try
        self.assertEqual(self.svc.fetches, 5)
        self.tick(at(23, 17, 0))
        self.assertEqual(self.svc.fetches, 6)
        self.assertEqual(kx.jsonfile.load(self.state)["refresh"]["done"], ["12:30", "16:00"])
        self.assertTrue((self.weeks / "2026-12-26.json").exists())

    def test_a_refresh_never_overwrites_a_week_that_was_sent(self):
        self.weeks.mkdir()
        final = {"window": ["2026-12-19"], "kids": {"Ann": {"2026-12-19": {"Blocks": 1}}}}
        (self.weeks / "2026-12-26.json").write_text(kx.json.dumps(final))
        self.tick(at(23, 12, 30))
        self.assertEqual(self.saved("2026-12-26"), final)
        (self.weeks / "2026-12-26.json").unlink()
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-26": {"sent_at": "x"}}})
        self.tick(at(23, 16, 0))
        self.assertFalse((self.weeks / "2026-12-26.json").exists())
        self.assertEqual(self.svc.fetches, 2)

    def test_the_saturday_send_and_a_refresh_the_same_day_land_in_different_files(self):
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": full_report()}]
        self.tick(at(18, 18, 30))  # Friday: the week that began Dec 12
        friday = self.saved("2026-12-19")
        self.assertEqual((friday["partial"], friday["window"][0], friday["window"][-1]), (True, "2026-12-12", "2026-12-18"))
        self.tick(at(19, 8, 5))
        sent = self.saved("2026-12-19")
        self.assertNotIn("partial", sent)
        self.assertEqual((len(self.svc.sent), self.svc.fetches), (1, 2))  # the send took its own fetch, no refresh
        self.assertEqual(sent["kids"], friday["kids"])
        self.assertEqual(sent["kids"]["Ann"]["2026-12-16"], {"Blocks": 130})
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": self.saturday_report(("2026-12-19T16:00:00", "50"))}]
        self.tick(at(19, 12, 35))
        self.assertEqual(self.saved("2026-12-19"), sent)
        saturday = self.saved("2026-12-26")
        self.assertEqual((saturday["partial"], saturday["window"]), (True, ["2026-12-19"]))
        self.assertEqual(saturday["kids"], {"Ann": {"2026-12-19": {"Blocks": 50}}})
        self.assertEqual(len(self.svc.sent), 1)

    def saturday_report(self, *hours):
        """The report for a local Saturday (Dec 19) refresh, after the 8 AM send: the weeks Mon Dec 7 to Sun Dec 13
        and Mon Dec 14 to Sun Dec 20, so the whole Saturday is in the current one."""
        return report(week("2026-12-07", {}), week("2026-12-14", {"x:game1": list(hours)}))

    def test_a_saturday_refresh_counts_the_morning(self):
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-19": {"sent_at": at(19, 8, 1).isoformat()}}})
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": self.saturday_report(("2026-12-19T16:00:00", "50"))}]
        self.tick(at(19, 12, 35))  # Ann played 50 minutes at 10:00 Chicago
        self.assertEqual(self.saved("2026-12-26")["kids"], {"Ann": {"2026-12-19": {"Blocks": 50}}})

    def test_a_saturday_evening_refresh_counts_play_on_both_sides_of_utc_midnight(self):
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-19": {"sent_at": at(19, 8, 1).isoformat()}}})
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": self.saturday_report(
            ("2026-12-19T16:00:00", "50"), ("2026-12-20T00:00:00", "25"))}]  # 10:00 and 18:00 Chicago
        self.tick(at(19, 19, 30))
        self.assertEqual(self.saved("2026-12-26")["kids"], {"Ann": {"2026-12-19": {"Blocks": 75}}})

    def test_a_sunday_evening_refresh_counts_the_day_under_way_though_the_report_ends_at_midnight_utc(self):
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-19": {"sent_at": at(19, 8, 1).isoformat()}}})
        # Sun Dec 20 at 9:10 PM CST is 03:10 UTC Monday, but the report's current week still ends Dec 21 00:00 UTC.
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": report(
            week("2026-12-07", {}), week("2026-12-14", {"x:game1": [("2026-12-20T16:00:00", "50"),    # 10:00 CST
                                                                    ("2026-12-20T23:00:00", "30")]}))}]  # 5:00 PM CST
        self.tick(at(20, 21, 10))
        self.assertEqual(self.saved("2026-12-26")["kids"], {"Ann": {"2026-12-19": {}, "2026-12-20": {"Blocks": 80}}})

    def test_the_monday_refresh_fills_in_the_sunday_evening_once_the_report_rolls_over(self):
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-19": {"sent_at": at(19, 8, 1).isoformat()}}})
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": report(
            week("2026-12-14", {"x:game1": [("2026-12-20T16:00:00", "50")]}),    # Sun 10:00 CST
            week("2026-12-21", {"x:game1": [("2026-12-21T02:00:00", "25")]}))}]  # Sun 8:00 PM CST
        self.tick(at(21, 12, 35))
        self.assertEqual(self.saved("2026-12-26")["kids"],
                         {"Ann": {"2026-12-19": {}, "2026-12-20": {"Blocks": 75}, "2026-12-21": {}}})

    def test_a_weekday_refresh_counts_todays_play_so_far(self):
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": report(
            week("2026-12-14", {}), week("2026-12-21", {"x:game1": [("2026-12-23T16:00:00", "20")]}))}]  # 10:00 Chicago
        self.tick(at(23, 12, 35))
        self.assertEqual(self.saved("2026-12-26")["kids"]["Ann"]["2026-12-23"], {"Blocks": 20})

    def test_refreshes_resume_when_an_unsent_weeks_catch_up_runs_out(self):
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-19": {"attempt_at": at(21, 12, 20).isoformat()}}})
        self.tick(at(21, 12, 35))  # Monday: the email is still within its three days, so it comes first
        self.assertEqual(self.svc.fetches, 0)
        self.tick(at(22, 12, 35))  # Tuesday: past them
        self.assertEqual((self.svc.fetches, len(self.svc.sent)), (1, 0))
        self.assertTrue(self.saved("2026-12-26")["partial"])

    def test_a_week_whose_email_is_still_to_go_comes_before_the_refresh(self):
        kx.jsonfile.save(self.state, {"weeks": {"2026-12-19": {"attempt_at": at(19, 12, 20).isoformat()}}})
        self.tick(at(19, 12, 35))  # unsent, inside the hour since its last try
        self.assertEqual(self.svc.fetches, 0)
        self.tick(at(19, 13, 20))  # the email is due again, so that's the fetch
        self.assertEqual((self.svc.fetches, len(self.svc.sent)), (1, 1))

    def test_a_dry_run_or_a_forced_send_refreshes_nothing(self):
        for kwargs in (dict(dry_run=True), dict(force=True)):
            with contextlib.redirect_stdout(io.StringIO()):
                self.tick(at(23, 17, 0), **kwargs)
            self.assertFalse(self.state.exists())
            self.assertFalse(self.weeks.exists())

    def test_an_expired_sign_in_is_recorded_and_a_fetch_that_works_clears_it(self):
        self.svc.error = kx.SignInExpired()
        with self.assertRaises(kx.SignInExpired):
            self.tick(at(23, 12, 30))
        self.assertEqual(kx.jsonfile.load(self.state)["refresh"]["signin_expired"], at(23, 12, 30).isoformat())
        self.assertFalse(self.weeks.exists())
        with self.assertRaises(kx.SignInExpired):
            self.tick(at(23, 13, 30))
        self.svc.error = None
        self.tick(at(23, 14, 30))
        refresh = kx.jsonfile.load(self.state)["refresh"]
        self.assertNotIn("signin_expired", refresh)
        self.assertEqual(refresh["done"], ["12:30"])

    def test_the_mark_survives_midnight_and_the_saturday_send_clears_it(self):
        self.svc.error = kx.SignInExpired()
        with self.assertRaises(kx.SignInExpired):
            self.tick(at(18, 18, 30))
        self.svc.error = None
        self.svc.children = [{"first_name": "Ann", "puid": "1", "report": full_report()}]
        self.assertIn("signin_expired", kx.jsonfile.load(self.state)["refresh"])
        self.tick(at(19, 8, 5))
        self.assertNotIn("signin_expired", kx.jsonfile.load(self.state)["refresh"])


class ConfigTest(unittest.TestCase):
    def load(self, refresh_at):
        cfg = dict(CFG, xbox=dict(XBOX, **({} if refresh_at is None else {"refresh_at": refresh_at})))
        with mock.patch.object(kx, "load_kids_config", return_value=cfg):
            return kx.load_config()

    def test_refresh_at_is_optional_and_must_be_a_list_of_clock_times(self):
        self.assertEqual(kx.refresh_slots(self.load(None)["xbox"]), [])
        self.assertEqual(kx.refresh_slots(self.load([])["xbox"]), [])
        self.assertEqual(kx.refresh_slots(dict(XBOX, refresh_at=None)), [])
        with mock.patch.object(kx, "load_kids_config", return_value=dict(CFG, xbox=dict(XBOX, refresh_at=None))):
            kx.load_config()  # null is the same as leaving it out
        self.assertEqual(kx.refresh_slots(self.load(["18:30", "9:05", "12:30"])["xbox"]), ["09:05", "12:30", "18:30"])
        for bad in ("12:30", ["12:30", "noon"], ["25:00"], [1230], [None]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as stop:
                self.load(bad)
            self.assertIn("refresh_at", str(stop.exception))


if __name__ == "__main__":
    unittest.main()
