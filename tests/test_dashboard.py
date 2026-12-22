"""Tests for homeroom.dashboard, the family dashboard: today's cards for a mix of done, to-go, push, and token-error kids,
carry-over, the 2-minute cache and the courses-first read, the missing-baseline message, the last three weeks, the Xbox week, the
week so far, and the sign-in banners, and the server (localhost only, GET only, changes nothing). Synthetic data only, and nothing
touches the network or the Keychain.

    python -m unittest discover -s tests -p 'test_dashboard.py' -v
"""

import copy
import datetime
import http.client
import json
import logging
import pathlib
import shutil
import tempfile
import threading
import time
import unittest
from zoneinfo import ZoneInfo

from homeroom import dashboard
from homeroom import duolingo as kd

TZ = ZoneInfo("America/Chicago")
TODAY = "2026-12-18"  # a Friday
KIDS = [{"name": "Ann", "key": "ann", "language_course": "LANG"},
        {"name": "Ben", "key": "ben", "language_course": "LANG"},
        {"name": "Cy", "key": "cy", "language_course": "LANG"},
        {"name": "Dee", "key": "dee", "language_course": "LANG"}]
CFG = {"timezone": "America/Chicago", "send_at": "13:55", "required_lessons": 4, "follow_up_until": "21:00",
       "fixer": "Pat", "weekly": {"send_day": "Saturday", "send_at": "08:00"},
       "xbox": {"to": ["parent1@example.com"], "send_day": "Saturday", "send_at": "08:00"}, "kids": KIDS}


CFG_REFRESH = dict(CFG, xbox=dict(CFG["xbox"], refresh_at=["12:30", "16:00", "18:30"]))


def at(hour, minute=0, second=0, day=18):
    return datetime.datetime(2026, 12, day, hour, minute, second, tzinfo=TZ)


def snap(score, lang_xp=1000, chess_xp=200, streak=7):
    return {"score": score, "streak": streak, "language_title": "Spanish",
            "courses": {"LANG": {"subject": "language", "xp": lang_xp, "title": "Spanish"},
                        "CHESS": {"subject": "chess", "xp": chess_xp, "title": "Chess"}},
            "at": at(0, 5).isoformat()}


def baseline():
    base = snap(100)
    return {"date": TODAY, "taken_at": at(0, 5).isoformat(), "kids": {k["key"]: dict(base) for k in KIDS},
            "measure": {k["key"]: kd.new_measure(base, TODAY, TZ) for k in KIDS}}


def state(**extra):
    return dict({"baseline": baseline(),
                 "follow_up": {"date": TODAY, "kids": {"ben": {"lessons": 1, "pushed": False},
                                                       "dee": {"lessons": 2, "pushed": True}}}}, **extra)


class FakeServices:
    """A snapshot or KidError for each kid key. Counts the small reads (`light`), the full snapshots, and the day
    summaries it served."""

    def __init__(self, snaps, seconds=25 * 60):
        self.snaps = snaps
        self.seconds = seconds
        self.light = 0
        self.snapshots = 0
        self.summaries = 0
        self.summary_error = None

    def courses_and_streak(self, kid):
        self.light += 1
        value = self.snaps[kid["key"]]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value["courses"]), value["streak"]

    def snapshot(self, kid):
        self.snapshots += 1
        value = self.snaps[kid["key"]]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)

    def day_summary(self, kid, day):
        self.summaries += 1
        if self.summary_error:
            raise self.summary_error
        return {"xp": 90, "seconds": self.seconds}


def day_of_lessons():
    """Ann finished (4 lessons, 120 language XP and 30 chess XP), Ben has 1, Cy's token fails, Dee has 4."""
    return FakeServices({"ann": snap(104, 1120, 230), "ben": snap(101, 1020), "cy": kd.KidError("rejected", token=True),
                         "dee": snap(104, 1100)})


def by_key(payload):
    return {card["key"]: card for card in payload["kids"]}


class TodayTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.cache = self.dir / "dashboard-cache.json"

    def today(self, svc, st=None, now=None, **kw):
        return dashboard.today(CFG, st or state(), now or at(19, 0), svc, cache=self.cache, **kw)

    def test_done_to_go_and_token_error_kids_each_get_their_card(self):
        result = self.today(day_of_lessons())
        cards = by_key(result)
        self.assertEqual(list(cards), ["ann", "ben", "cy", "dee"])
        ann, ben, cy, dee = cards["ann"], cards["ben"], cards["cy"], cards["dee"]
        self.assertEqual((ann["state"], ann["count_text"], ann["minutes_text"], ann["streak_text"], ann["push_text"]),
                         ("done", "4 Spanish lessons", "25 min: Spanish 20, Chess 5", "7-day streak", None))
        self.assertEqual((ben["state"], ben["status"], ben["count_text"], ben["minutes_text"], ben["push_text"]),
                         ("togo", "3 to go", "1 of 4 Spanish lessons", "25 min, all Spanish", None))
        self.assertEqual(result["push_note"], "You’ll get a push when Ben finishes, until 9\u00a0PM.")
        self.assertEqual(dee["push_text"], "Pushed when Dee finished")
        self.assertEqual((cy["state"], cy["status"]), ("unknown", "Can’t count"))
        self.assertEqual(cy["problem"], {"kind": "token", "text": "Cy’s Duolingo sign-in expired.",
                                         "detail": "Cy’s Duolingo sign-in expired, so today’s lessons can’t be counted. "
                                                   "Ask Cy, or check the app."})
        self.assertEqual(result["verdict"], "Ben still needs 3 Spanish lessons. Cy’s sign-in expired, so Cy’s lessons "
                                            "can’t be counted.")
        self.assertEqual(result["verdict_state"], "togo")
        self.assertEqual((result["check_text"], result["check_ok"]), ("Duolingo checked 7:00 PM", True))
        (fix,) = result["fixes"]
        self.assertEqual((fix["kind"], fix["key"], fix["title"]), ("duolingo_token", "cy", "How to fix Cy’s sign-in"))
        self.assertEqual(fix["intro"], "Cy’s Duolingo sign-in expired, so Cy’s lessons can’t be counted. Pat needs to "
                                       "sign Cy in again.")
        self.assertEqual(len(fix["steps"]), 4)
        self.assertTrue(fix["steps"][-1].startswith("Run this in Terminal: `") and fix["steps"][-1].endswith("`"))
        self.assertIn("duolingo-token-cy", fix["steps"][-1])

    def test_the_push_note_is_gone_once_the_watch_closes(self):
        result = self.today(day_of_lessons(), now=at(21, 30))
        self.assertIsNone(result["push_note"])
        self.assertEqual(by_key(result)["dee"]["push_text"], "Pushed when Dee finished")

    def test_a_push_that_went_out_is_not_mentioned_while_the_count_is_below_the_goal(self):
        svc = day_of_lessons()
        svc.snaps["dee"] = snap(102, 1050)
        dee = by_key(self.today(svc))["dee"]
        self.assertEqual((dee["status"], dee["push_text"]), ("2 to go", None))

    def test_reading_leaves_the_days_baseline_and_minutes_split_alone(self):
        st = state()
        before = copy.deepcopy(st)
        self.today(day_of_lessons(), st)
        self.assertEqual(st, before)

    def test_minutes_that_cant_be_read_leave_out_the_minutes_but_keep_the_lessons(self):
        svc = day_of_lessons()
        svc.summary_error = kd.KidError("Duolingo answered HTTP 500")
        ann = by_key(self.today(svc))["ann"]
        self.assertIsNone(ann["minutes_text"])
        self.assertEqual(ann["count_text"], "4 Spanish lessons")

    def test_a_kid_with_no_baseline_gets_only_the_small_read(self):
        st = state()
        del st["baseline"]["kids"]["ben"]
        svc = day_of_lessons()
        cards = by_key(self.today(svc, st))
        self.assertEqual(cards["ben"]["problem"],
                         {"kind": "untracked", "text": "Today’s count didn’t start for Ben.",
                          "detail": "Ben’s lessons weren’t tracked from the start of today, so they can’t be counted."})
        self.assertEqual(cards["ben"]["status"], "Not counted today")
        self.assertEqual((svc.snapshots, svc.light), (2, 4))  # Ann and Dee; Cy failed on the small read
        svc.snaps["ben"] = kd.KidError("rejected", token=True)
        self.cache.unlink()
        result = self.today(svc, st)
        self.assertEqual(by_key(result)["ben"]["problem"]["kind"], "token")
        self.assertEqual([f["key"] for f in result["fixes"]], ["ben", "cy"])

    def test_a_late_baseline_says_which_lessons_weren_t_seen(self):
        st = state()
        st["baseline"]["kids"]["ann"]["at"] = at(7, 12).isoformat()
        ann = by_key(self.today(day_of_lessons(), st))["ann"]
        self.assertEqual(ann["late_text"], "Lessons before 7:12 AM weren’t seen")
        self.assertEqual(ann["count_text"], "At least 4 Spanish lessons")

    def test_a_kid_that_never_answers_shows_a_problem_while_the_others_still_show(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class Stuck(FakeServices):
            def courses_and_streak(self, kid):
                if kid["key"] == "ben":
                    release.wait(10)
                return super().courses_and_streak(kid)

        svc = Stuck({"ann": snap(104, 1120, 230), "ben": snap(101), "cy": snap(100), "dee": snap(102)})
        cards = by_key(self.today(svc, deadline=0.2))
        self.assertEqual(cards["ben"]["problem"], {"kind": "unreachable", "text": "Couldn’t reach Duolingo.",
                                                   "detail": "Couldn’t reach Duolingo for Ben at this check."})
        self.assertEqual(cards["ann"]["state"], "done")

    def test_every_kid_unreachable_reads_as_a_duolingo_outage(self):
        err = kd.KidError("Duolingo answered HTTP 503")
        svc = FakeServices({k["key"]: err for k in KIDS})
        result = self.today(svc)
        self.assertEqual(result["verdict"], "Couldn’t reach Duolingo at 7:00 PM, so today’s lessons can’t be counted. "
                                            "It tries again in about 2 minutes.")
        self.assertEqual((result["verdict_state"], result["fixes"], result["check_ok"]), ("unknown", [], False))
        self.assertEqual(result["check_text"], "Duolingo didn’t answer at 7:00 PM")

    def test_an_outage_after_a_good_check_says_when_the_last_good_one_was(self):
        self.today(day_of_lessons(), now=at(18, 58))
        outage = FakeServices({k["key"]: kd.KidError("Duolingo answered HTTP 503") for k in KIDS})
        result = self.today(outage, now=at(19, 0, 30))
        self.assertEqual(result["check_text"], "Duolingo last checked 6:58 PM; it didn’t answer at 7:00 PM")
        again = self.today(outage, now=at(19, 3))  # the next outage check still points at the same good one
        self.assertEqual(again["check_text"], "Duolingo last checked 6:58 PM; it didn’t answer at 7:03 PM")

    def test_everyone_done_says_so(self):
        result = self.today(FakeServices({k["key"]: snap(104, 1100) for k in KIDS}))
        self.assertEqual((result["verdict"], result["verdict_state"]), ("Everyone finished today’s lessons.", "done"))
        self.assertIsNone(result["push_note"])  # nobody is left to push for

    def test_the_lessons_that_counted_are_listed_level_by_level(self):
        st = state()
        st["baseline"]["kids"]["ann"].update(levels={"a": [1, "active"]}, names={})
        current = snap(104, 1120, 230)
        current.update(levels={"a": [3, "active"], "b": [1, "legendary"]},
                       names={"a": ["Food", "skill"], "b": ["Travel", "story"]})
        svc = day_of_lessons()
        svc.snaps["ann"] = current
        ann = by_key(self.today(svc, st))["ann"]
        self.assertEqual(ann["levels"], ["Food (skill): 2 sessions", "Travel (story): 1 session, turned legendary"])


CARRY = {"max": 4, "since": "2026-12-14"}
CFG_CARRY = dict(CFG, carry_over=CARRY)


class CarryTodayTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.history = self.dir / "history.jsonl"

    def today(self, yesterday, scores, cfg=CFG_CARRY, st=None, **errors):
        """The page's cards for kids who did `yesterday`'s lessons the day before and are at `scores` over 100 now."""
        day = datetime.date(2026, 12, 17)
        self.history.write_text("".join(json.dumps(row(kid, day, n)) + "\n" for kid, n in yesterday.items()))
        snaps = {k["key"]: snap(100 + scores.get(k["key"], 0), 1100) for k in KIDS}
        snaps.update(errors)
        return dashboard.today(cfg, st or {"baseline": baseline()}, at(19, 0), FakeServices(snaps),
                               cache=self.dir / "cache.json", history_path=self.history)

    def test_carried_lessons_count_toward_the_goal_and_are_named(self):
        result = self.today({"ann": 6, "ben": 8, "cy": 4}, {"ann": 1, "cy": 6, "dee": 4})
        cards = by_key(result)
        pick = lambda k, *fields: tuple(cards[k][f] for f in fields)
        self.assertEqual(pick("ann", "state", "status", "lessons", "carried", "extra"), ("togo", "1 to go", 1, 2, 0))
        self.assertEqual(pick("ann", "carried_text", "carries_text", "count_text"),
                         ("2 carried over from yesterday", None, "1 Spanish lesson today"))
        self.assertEqual(pick("ben", "state", "status", "lessons", "carried", "extra", "push_text"),
                         ("done", "Free day", 0, 4, 0, None))
        self.assertEqual(pick("cy", "status", "carried", "extra", "carries_text", "count_text"),
                         ("Done", 0, 2, "2 extra carry over to tomorrow", "6 Spanish lessons"))
        self.assertEqual(pick("dee", "status", "extra", "carried_text", "carries_text"), ("Done", 0, None, None))
        self.assertEqual(result["verdict"], "Ann still needs 1 Spanish lesson.")

    def test_only_what_carries_is_counted_as_extra(self):
        cards = by_key(self.today({"cy": 6}, {"ann": 9, "cy": 3}))
        self.assertEqual((cards["ann"]["extra"], cards["ann"]["carries_text"]),
                         (4, "4 extra carry over to tomorrow, the most allowed"))
        self.assertEqual((cards["cy"]["extra"], cards["cy"]["carries_text"]), (1, "1 extra carries over to tomorrow"))

    def test_without_carry_over_every_lesson_past_the_goal_is_an_extra(self):
        ann = by_key(self.today({"ann": 9}, {"ann": 9}, cfg=CFG))["ann"]
        self.assertEqual((ann["carried"], ann["extra"], ann["carries_text"], ann["count_text"]),
                         (0, 5, None, "9 Spanish lessons"))

    def test_a_kid_whose_carry_covers_the_day_is_done_even_when_nothing_can_be_counted(self):
        st = {"baseline": baseline()}
        del st["baseline"]["kids"]["cy"]
        result = self.today({"ann": 8, "ben": 8, "cy": 8}, {"dee": 4}, st=st, ann=kd.KidError("rejected", token=True),
                            ben=kd.KidError("Duolingo answered HTTP 503"))
        cards = by_key(result)
        for key, problem in (("ann", "token"), ("ben", "unreachable"), ("cy", "untracked")):
            card = cards[key]
            self.assertEqual((card["state"], card["status"], card["problem"]["kind"], card["lessons"], card["extra"]),
                             ("done", "Free day", problem, None, 0))
        self.assertEqual([f["key"] for f in result["fixes"]], ["ann"])
        self.assertEqual((result["verdict"], result["verdict_state"], result["push_note"]),
                         ("Everyone is done for today.", "done", None))

    def test_an_outage_still_says_so_unless_every_kid_is_on_a_free_day(self):
        down = kd.KidError("Duolingo answered HTTP 503")
        errors = {k["key"]: down for k in KIDS}
        some = self.today({"ann": 8}, {}, **errors)
        self.assertEqual((some["verdict_state"], by_key(some)["ann"]["status"]), ("unknown", "Free day"))
        self.assertTrue(some["verdict"].startswith("Couldn’t reach Duolingo at 7:00 PM"))
        (self.dir / "cache.json").unlink()
        everyone = self.today({k["key"]: 8 for k in KIDS}, {}, **errors)
        self.assertEqual((everyone["verdict"], everyone["verdict_state"], everyone["check_ok"]),
                         ("Everyone is done for today.", "done", False))

    def test_a_kid_that_cant_be_counted_still_shows_what_was_carried_in(self):
        cy = by_key(self.today({"cy": 7}, {}, cy=kd.KidError("rejected", token=True)))["cy"]
        self.assertEqual((cy["state"], cy["carried"], cy["carried_text"], cy["extra"]),
                         ("unknown", 3, "3 carried over from yesterday", 0))


class CacheTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.cache = self.dir / "dashboard-cache.json"

    def today(self, svc, now, st=None):
        return dashboard.today(CFG, st if st is not None else state(), now, svc, cache=self.cache)

    def test_a_reload_within_two_minutes_reads_nothing(self):
        svc = day_of_lessons()
        first = self.today(svc, at(19, 0))
        self.assertEqual((svc.light, svc.snapshots, svc.summaries), (4, 3, 3))
        self.assertEqual(self.today(svc, at(19, 1, 59)), first)
        self.assertEqual((svc.light, svc.snapshots, svc.summaries), (4, 3, 3))

    def test_the_full_read_happens_only_for_a_kid_whose_language_xp_moved(self):
        svc = day_of_lessons()
        self.today(svc, at(19, 0))
        svc.snaps["ann"] = snap(999, 1120, 260)  # same language XP, chess up; a re-fetch would count 899 lessons
        svc.snaps["ben"] = snap(103, 1100)
        later = by_key(self.today(svc, at(19, 2, 0)))
        self.assertEqual(later["ann"]["count_text"], "4 Spanish lessons")  # from the cached snapshot
        self.assertEqual(later["ann"]["minutes_text"], "25 min: Spanish 17, Chess 8")  # from the fresh courses
        self.assertEqual(later["ben"]["count_text"], "3 of 4 Spanish lessons")
        self.assertEqual((svc.snapshots, svc.light), (4, 8))  # only Ben was read in full again

    def test_a_reused_snapshot_is_read_in_full_again_after_fifteen_minutes(self):
        svc = day_of_lessons()
        self.today(svc, at(19, 0))
        self.today(svc, at(19, 2))
        self.assertEqual(svc.snapshots, 3)  # reused: nothing moved
        svc.snaps["ann"] = snap(105, 1120, 230)  # a level count that lagged behind the XP and caught up
        self.assertEqual(by_key(self.today(svc, at(19, 14)))["ann"]["count_text"], "4 Spanish lessons")
        later = by_key(self.today(svc, at(19, 16)))
        self.assertEqual((svc.snapshots, later["ann"]["count_text"]), (6, "5 Spanish lessons"))

    def test_a_malformed_cached_snapshot_is_ignored_and_read_fresh(self):
        svc = day_of_lessons()
        broken = {"date": TODAY, "at": at(18, 0).isoformat(), "today": {"kids": []},
                  "snapshots": {"ann": {"course": "LANG"}, "ben": {"course": "LANG", "snapshot": "x"},
                                "dee": {"course": "LANG", "snapshot": {"courses": {"LANG": {"xp": 1100}},
                                                                       "read_at": "not a time"}}}}
        self.cache.write_text(json.dumps(broken))
        result = self.today(svc, at(19, 0))
        self.assertEqual((svc.snapshots, by_key(result)["ann"]["state"]), (3, "done"))

    def test_a_cache_from_another_day_is_ignored(self):
        svc = day_of_lessons()
        stale = {"date": "2026-12-17", "at": at(19, 0, day=17).isoformat(), "today": {"kids": []},
                 "snapshots": {"ann": {"course": "LANG", "snapshot": snap(104, 1120, 230)}}}
        self.cache.write_text(json.dumps(stale))
        result = self.today(svc, at(19, 0, 30))
        self.assertEqual(list(by_key(result)), ["ann", "ben", "cy", "dee"])
        self.assertEqual(svc.snapshots, 3)

    def test_a_cache_file_that_isnt_json_is_replaced(self):
        self.cache.write_text("{half a file")
        self.today(day_of_lessons(), at(19, 0))
        self.assertEqual(json.loads(self.cache.read_text())["at"], at(19, 0).isoformat())

    def test_no_baseline_today_reads_nothing(self):
        svc = day_of_lessons()
        for st in ({}, {"baseline": {"date": "2026-12-17", "kids": {}}}):
            early = self.today(svc, at(0, 2), st)
            self.assertEqual((early["message"], early["message_problem"], early["fixes"]),
                             ("Today’s count starts a few minutes after midnight.", False, []))
            self.assertEqual([(k["name"], k["status"], k["state"]) for k in early["kids"]],
                             [(k["name"], "Not counted yet", "unknown") for k in KIDS])
            later = self.today(svc, at(14, 0), st)
            self.assertEqual((later["message"], later["message_problem"]),
                             ("Today’s lessons aren’t being counted: the day’s count hasn’t started. Pat needs to look "
                              "into it; the steps are below.", True))
            self.assertEqual([(k["name"], k["status"]) for k in later["kids"]],
                             [(k["name"], "Not counted today") for k in KIDS])
            self.assertEqual([(f["kind"], "Pat" in f["intro"]) for f in later["fixes"]], [("count_not_started", True)])
        self.assertEqual((svc.light, svc.snapshots, svc.summaries), (0, 0, 0))
        self.assertFalse(self.cache.exists())


def row(kid, day, lessons, minutes=None):
    out = {"date": day.isoformat(), "kid": kid, "new_lessons": lessons, "xp_by_course": {}, "xp_by_subject": {},
           "partial": False}
    if minutes is not None:
        out.update(minutes=minutes, minutes_by_course={"LANG": minutes}, course_info={"LANG": {"subject": "language"}})
    return out


class RecentTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.history = self.dir / "history.jsonl"

    def write(self, rows):
        self.history.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def test_three_weeks_start_on_the_weekly_send_day_and_end_today(self):
        friday = dashboard.recent_days(CFG, at(14, 0), self.history)
        self.assertEqual(len(friday["kids"]), 4)
        days = friday["kids"][0]["days"]
        self.assertEqual((len(days), days[0]["date"], days[-1]["when"]), (21, "2026-11-28", "today"))
        self.assertEqual({d["when"] for d in days[:-1]}, {"past"})
        self.assertEqual((friday["weekdays"][:2], friday["range_text"]), (["Sa", "Su"], "Nov 28–Dec 18"))
        self.assertEqual(friday["week_starts"], ["Nov 28", "Dec 5", "Dec 12"])
        saturday = dashboard.recent_days(CFG, at(10, 0, day=19), self.history)
        days = saturday["kids"][0]["days"]
        self.assertEqual(days[0]["date"], "2026-12-05")
        self.assertEqual([d["when"] for d in days[-7:]], ["today"] + ["future"] * 6)

    def test_each_day_shows_lessons_goal_and_minutes(self):
        first = datetime.date(2026, 11, 28)
        rows = []
        for n in range(20):  # Nov 28 through Dec 17
            day = first + datetime.timedelta(days=n)
            if day.isoformat() != "2026-12-03":
                rows.append(row("ann", day, 2 if day.day in (9, 15) else 4, 30))
            rows.append(row("cy", day, 4))
        self.write(rows)
        kids = {k["key"]: k for k in dashboard.recent_days(CFG, at(14, 0), self.history)["kids"]}
        self.assertEqual(kids["ann"]["summary"], "Goal met 17 of 19 days · 30\u00a0min a day")
        self.assertEqual(kids["cy"]["summary"], "Goal met 20 of 20 days")
        self.assertEqual(kids["dee"]["summary"], "No days recorded yet")
        cells = {d["date"]: d for d in kids["ann"]["days"]}
        self.assertEqual({k: cells["2026-12-09"][k] for k in ("lessons", "goal", "minutes")},
                         {"lessons": 2, "goal": False, "minutes": 30})
        self.assertEqual({k: cells["2026-12-03"][k] for k in ("lessons", "goal", "minutes")},
                         {"lessons": None, "goal": None, "minutes": None})
        self.assertEqual({k: cells[TODAY][k] for k in ("lessons", "goal", "minutes")},
                         {"lessons": None, "goal": None, "minutes": None})
        self.assertEqual(cells["2026-12-09"]["label"], "Wed, Dec 9")


class RecentCarryTest(unittest.TestCase):
    def ann(self, days, cfg):
        """Ann's three weeks, read on Dec 18, from {date: lessons}."""
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "history.jsonl"
            path.write_text("".join(json.dumps(row("ann", day, n)) + "\n" for day, n in days.items()))
            return dashboard.recent_days(cfg, at(14, 0), path)["kids"][0]

    def test_a_days_goal_counts_what_was_carried_into_it_from_since_on(self):
        lessons = {12: 9, 13: 2, 14: 8, 15: 0, 16: 6, 17: 1}
        ann = self.ann({datetime.date(2026, 12, d): n for d, n in lessons.items()}, CFG_CARRY)
        cells = {int(d["date"][-2:]): (d["lessons"], d["goal"], d["carried"], d["by_carry"]) for d in ann["days"]}
        self.assertEqual(cells[12], (9, True, None, False))  # before since, so its extras go nowhere
        self.assertEqual(cells[13], (2, False, None, False))
        self.assertEqual(cells[14], (8, True, None, False))
        self.assertEqual(cells[15], (0, True, 4, True))  # a free day
        self.assertEqual(cells[16], (6, True, None, False))
        self.assertEqual(cells[17], (1, False, 2, False))  # short, with the carry counted
        self.assertEqual(cells[18], (None, None, None, False))
        self.assertEqual(ann["summary"], "Goal met 4 of 6 days")

    def test_a_carry_from_before_the_weeks_shown_reaches_their_first_day(self):
        cfg = dict(CFG, carry_over={"max": 4, "since": "2026-11-01"})
        ann = self.ann({datetime.date(2026, 11, 10): 7, datetime.date(2026, 11, 28): 1}, cfg)
        first = ann["days"][0]
        self.assertEqual((first["date"], first["goal"], first["carried"]), ("2026-11-28", True, 3))


def saved_week(kids):
    return {"window": [(datetime.date(2026, 12, 12) + datetime.timedelta(days=n)).isoformat() for n in range(7)],
            "kids": kids}


class XboxTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.weeks = self.dir / "xbox"
        self.weeks.mkdir()
        self.state = self.dir / "xbox-state.json"

    def test_the_newest_saved_week_shows_each_kids_games_in_config_order(self):
        (self.weeks / "2026-12-12.json").write_text("not even json")
        days = [(datetime.date(2026, 12, 12) + datetime.timedelta(days=n)).isoformat() for n in range(7)]
        kids = {"Ben": {d: {"Blocks": 60} if d == days[0] else {} for d in days},
                "Eve": {d: {} for d in days},
                "Ann": {d: {"Blocks": 130, "Racer": 120} if i == 0 else {} for i, d in enumerate(days)}}
        (self.weeks / "2026-12-19.json").write_text(json.dumps(saved_week(kids)))
        result = dashboard.xbox_week(CFG, self.weeks)
        self.assertEqual((result["week_of"], [k["name"] for k in result["kids"]]),
                         ("Dec 12–18", ["Ann", "Ben", "Eve"]))
        ann, ben, eve = result["kids"]
        self.assertEqual((ann["total_text"], ann["average_text"]), ("4 h 10 min", "36 min a day"))
        self.assertEqual(ann["games"], [{"name": "Blocks", "text": "2 h 10 min", "percent": 100},
                                        {"name": "Racer", "text": "2 h", "percent": 92}])
        self.assertEqual(ben["games"][0]["percent"], 46)
        self.assertEqual((ann["total_percent"], ben["total_percent"]), (100, 24))
        self.assertEqual((eve["total_text"], eve["games"]), ("No Xbox", []))

    def test_no_saved_week_or_no_xbox_block_shows_nothing(self):
        self.assertIsNone(dashboard.xbox_week(CFG, self.weeks))
        (self.weeks / "2026-12-19.json").write_text(json.dumps(saved_week({"Ann": {}})))
        self.assertIsNone(dashboard.xbox_week({k: v for k, v in CFG.items() if k != "xbox"}, self.weeks))
        self.assertIsNotNone(dashboard.xbox_week(CFG, self.weeks))

    def test_an_expired_sign_in_shows_while_the_week_can_still_be_sent(self):
        weeks = {"2026-12-12": {"attempt_at": "2026-12-12T08:00:00-06:00", "sent_at": "2026-12-12T08:01:00-06:00"},
                 "2026-12-19": {"attempt_at": "2026-12-19T09:00:00-06:00", "signin_expired": "2026-12-19T09:00:00-06:00"}}
        self.state.write_text(json.dumps({"weeks": weeks}))
        problem = dashboard.xbox_problem(CFG, at(10, 0, day=19), self.state)
        self.assertEqual({k: problem[k] for k in ("kind", "text", "title", "intro")},
                         {"kind": "xbox_signin", "title": "How to fix the Xbox sign-in",
                          "text": "The Microsoft sign-in for Xbox expired, so the Xbox email for Dec 12–18 hasn’t "
                                  "gone out.",
                          "intro": "Pat needs to sign in to Microsoft again."})
        self.assertEqual(problem["steps"], [
            "On a computer with a screen, run `.venv/bin/homeroom xbox login` and sign in as the family organizer.",
            "If homeroom runs on a server, run `.venv/bin/homeroom xbox export-session` on that computer, then redeploy "
            "the xbox job with `--update-secrets` (for example `lookout deploy <host> --job xbox --update-secrets`)."])
        self.assertIsNone(dashboard.xbox_problem(CFG, at(8, 1, day=22), self.state))
        weeks["2026-12-19"]["sent_at"] = "2026-12-19T11:00:00-06:00"
        self.state.write_text(json.dumps({"weeks": weeks}))
        self.assertIsNone(dashboard.xbox_problem(CFG, at(12, 0, day=19), self.state))

    def so_far(self, first, days, fetched_at, name=None, per_day=None):
        """Write a refresh's file for the week that began on `first` (a Saturday), with `days` days of play: Ann
        `per_day` minutes of Blocks each day (30 by default), Ben none."""
        window = [first + datetime.timedelta(days=n) for n in range(days)]
        saved = {"window": [d.isoformat() for d in window], "partial": True, "fetched_at": fetched_at.isoformat(),
                 "kids": {"Ann": {d.isoformat(): {"Blocks": per_day or 30} for d in window},
                          "Ben": {d.isoformat(): {} for d in window}}}
        name = name or (first + datetime.timedelta(days=7)).isoformat()
        (self.weeks / f"{name}.json").write_text(json.dumps(saved))

    def last_week(self):
        days = [(datetime.date(2026, 12, 12) + datetime.timedelta(days=n)).isoformat() for n in range(7)]
        (self.weeks / "2026-12-19.json").write_text(json.dumps(saved_week({"Ann": {d: {"Racer": 60} for d in days}})))

    def files(self):
        return dashboard.Files(None, self.dir / "history.jsonl", self.state, self.weeks, None)

    def status(self, now, fetched, **state):
        """The week so far's status for a refresh at `fetched`, as the page reads at `now`."""
        self.so_far(datetime.date(2026, 12, 19), 5, fetched)
        self.state.write_text(json.dumps(state))
        return dashboard.xbox_so_far(CFG_REFRESH, now, self.weeks, self.state)

    def test_the_week_so_far_comes_first_and_last_week_stays_available(self):
        self.last_week()
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))
        result = dashboard.recent(CFG_REFRESH, at(16, 20, day=21), self.files())
        so_far = result["xbox_so_far"]
        self.assertEqual((so_far["week_of"], [k["name"] for k in so_far["kids"]]), ("Dec 19–21", ["Ann", "Ben"]))
        self.assertEqual((so_far["kids"][0]["total_text"], so_far["kids"][0]["today_text"], so_far["kids"][0]["average_text"]),
                         ("1 h 30 min", "today 30 min", None))
        self.assertEqual((so_far["state"], so_far["status"]), ("fresh", "Updated 4:00 PM. Next update 6:30 PM."))
        self.assertEqual((result["xbox"]["week_of"], result["xbox"]["summary"]), ("Dec 12–18", "Last week, Dec 12–18"))
        self.assertEqual(result["xbox"]["kids"][0]["total_text"], "7 h")
        self.assertEqual(result["xbox"]["kids"][0]["average_text"], "1 h a day")
        self.assertIsNone(result["xbox_note"])

    def test_both_weeks_share_one_bar_scale(self):
        self.last_week()  # Ann 7 h
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))  # Ann 1 h 30 min
        result = dashboard.recent(CFG_REFRESH, at(16, 20, day=21), self.files())
        self.assertEqual((result["xbox"]["kids"][0]["total_percent"], result["xbox_so_far"]["kids"][0]["total_percent"]),
                         (100, 21))

    def test_a_week_that_is_not_the_one_just_before_this_one_is_not_called_last_week(self):
        (self.weeks / "2026-12-12.json").write_text(json.dumps(
            {"window": [(datetime.date(2026, 12, 5) + datetime.timedelta(days=n)).isoformat() for n in range(7)],
             "kids": {"Ann": {}}}))
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))
        result = dashboard.recent(CFG_REFRESH, at(16, 20, day=21), self.files())
        self.assertEqual(result["xbox"]["summary"], "Dec 5–11")

    def test_the_day_so_far_names_the_weekday_when_the_fetch_was_an_earlier_day(self):
        card = self.status(at(9, 0, day=21), at(18, 30, day=20))
        self.assertEqual(card["status"], "Updated Sunday 6:30 PM. Next update 12:30 PM.")

    def test_after_the_last_slot_there_is_no_next_update(self):
        self.assertEqual(self.status(at(19, 0, day=21), at(18, 30, day=21))["status"], "Updated 6:30 PM.")

    def test_a_slot_that_did_not_run_says_so_once_it_is_late(self):
        card = self.status(at(16, 20, day=21), at(12, 30, day=21))  # 4:00 is 20 minutes old
        self.assertEqual(card["state"], "fresh")
        card = self.status(at(16, 21, day=21), at(12, 30, day=21))
        self.assertEqual((card["state"], card["status"]), ("missed", "Updated 12:30 PM. The 4:00 PM update didn’t run."))
        self.assertEqual(self.status(at(16, 21, day=21), at(16, 0, day=21))["state"], "fresh")
        card = self.status(at(13, 10, day=22), at(18, 30, day=21))  # yesterday's last fetch, today's first slot missed
        self.assertEqual(card["status"], "Updated Monday 6:30 PM. The 12:30 PM update didn’t run.")

    def test_an_expired_sign_in_says_so_with_the_fix_and_replaces_the_separate_banner(self):
        refresh = {"signin_expired": "2026-12-21T16:00:00-06:00"}
        card = self.status(at(16, 20, day=21), at(12, 30, day=21), refresh=refresh)
        self.assertEqual((card["state"], card["status"]),
                         ("signin", "Updated 12:30 PM. The Microsoft sign-in expired, so this isn’t updating."))
        self.assertEqual((card["fix"]["title"], card["fix"]["intro"]),
                         ("How to fix the Xbox sign-in", "Pat needs to sign in to Microsoft again."))
        self.assertEqual(dashboard.recent(CFG_REFRESH, at(16, 20, day=21), self.files())["problems"], [])

    def test_a_partial_week_that_has_ended_is_not_this_week(self):
        self.last_week()
        self.so_far(datetime.date(2026, 12, 19), 6, at(18, 30, day=24))  # saved for the Dec 26 email
        self.assertIsNotNone(dashboard.xbox_so_far(CFG_REFRESH, at(9, 0, day=25), self.weeks))
        self.assertIsNone(dashboard.xbox_so_far(CFG_REFRESH, at(10, 0, day=26), self.weeks))  # Dec 26 starts a new week
        self.assertIsNone(dashboard.xbox_so_far(CFG_REFRESH, at(9, 0, day=29), self.weeks))
        # a file whose name fits but whose days belong to an older week is no better
        self.so_far(datetime.date(2026, 12, 12), 6, at(18, 30, day=18), name="2026-12-26")
        self.assertIsNone(dashboard.xbox_so_far(CFG_REFRESH, at(10, 0, day=22), self.weeks))

    def test_a_partial_file_is_never_the_last_sent_week(self):
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))
        self.assertIsNone(dashboard.xbox_week(CFG_REFRESH, self.weeks))
        self.last_week()
        self.assertEqual(dashboard.xbox_week(CFG_REFRESH, self.weeks)["week_of"], "Dec 12–18")

    def test_a_kid_with_no_play_reads_none_yet_or_no_report_yet(self):
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))
        window = ["2026-12-19", "2026-12-20", "2026-12-21"]
        saved = json.loads((self.weeks / "2026-12-26.json").read_text())
        saved["kids"]["Cy"] = {}  # the report covered none of Cy's days
        (self.weeks / "2026-12-26.json").write_text(json.dumps(saved))
        ann, ben, cy = dashboard.xbox_so_far(CFG_REFRESH, at(16, 20, day=21), self.weeks)["kids"]
        self.assertEqual((ben["total_text"], ben["none"], ben["today_text"]), ("None yet", True, None))
        self.assertEqual((cy["total_text"], cy["none"]), ("No report yet", True))
        self.assertEqual(window, saved["window"])

    def test_a_single_day_is_one_date(self):
        self.so_far(datetime.date(2026, 12, 19), 1, at(12, 30, day=19))
        self.assertEqual(dashboard.xbox_so_far(CFG_REFRESH, at(13, 0, day=19), self.weeks)["week_of"], "Dec 19")

    def test_without_a_week_so_far_the_page_is_what_it_was(self):
        self.last_week()
        now = at(7, 0, day=19)  # Saturday morning, before the first slot
        plain = dashboard.recent(CFG, now, self.files())
        refreshing = dashboard.recent(CFG_REFRESH, now, self.files())
        self.assertEqual(refreshing["xbox_so_far"], None)
        self.assertEqual(dict(refreshing, xbox_note=None), dict(plain, xbox_note=None))
        self.assertEqual(plain["xbox"]["week_of"], "Dec 12–18")
        # a refresh that is switched off shows nothing even when its file is there
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))
        self.assertIsNone(dashboard.xbox_so_far(CFG, at(16, 20, day=21), self.weeks))

    def test_the_note_names_the_first_update_when_refreshing_and_the_send_day_when_not(self):
        self.last_week()
        now = at(7, 0, day=19)
        self.assertEqual(dashboard.recent(CFG_REFRESH, now, self.files())["xbox_note"],
                         {"text": "This week’s play shows here after the 12:30 PM update.", "late": False})
        self.assertEqual(dashboard.recent(CFG, now, self.files())["xbox_note"],
                         {"text": "This week’s play shows here after Saturday’s Xbox email.", "late": False})

    def test_a_first_update_that_never_ran_says_so_instead_of_promising_it(self):
        self.last_week()
        sent = {"weeks": {"2026-12-19": {"sent_at": "x"}}}
        self.state.write_text(json.dumps(sent))
        note = lambda now: dashboard.recent(CFG_REFRESH, now, self.files())["xbox_note"]
        self.assertFalse(note(at(12, 50, day=19))["late"])  # inside the grace
        self.assertEqual(note(at(12, 51, day=19)), {"late": True, "text": "The 12:30 PM update didn’t run, so this "
                                                                           "week’s play isn’t here yet."})
        self.assertEqual(note(at(9, 0, day=22))["text"], "The Saturday 12:30 PM update didn’t run, so this week’s "
                                                         "play isn’t here yet.")
        self.state.write_text(json.dumps({"weeks": {"2026-12-19": {"attempt_at": "2026-12-19T12:20:00-06:00"}}}))
        self.assertEqual(note(at(9, 0, day=21)), {"late": True, "text": "This week’s play isn’t here yet: updates wait "
                                                                        "until the weekly email goes out."})

    def test_a_slot_missed_on_an_earlier_day_reads_as_missed(self):
        fetched = at(18, 30, day=21)  # Monday, the last slot of the day
        card = self.status(at(11, 0, day=23), fetched)
        self.assertEqual((card["state"], card["status"]),
                         ("missed", "Updated Monday 6:30 PM. The Tuesday 12:30 PM update didn’t run."))
        card = self.status(at(11, 0, day=22), fetched)  # Tuesday morning: the next slot isn't due yet
        self.assertEqual((card["state"], card["status"]), ("fresh", "Updated Monday 6:30 PM. Next update 12:30 PM."))

    def test_a_one_day_week_does_not_repeat_the_total_as_today(self):
        self.so_far(datetime.date(2026, 12, 19), 1, at(12, 30, day=19))
        ann = dashboard.xbox_so_far(CFG_REFRESH, at(13, 0, day=19), self.weeks)["kids"][0]
        self.assertEqual((ann["total_text"], ann["today_text"]), ("30 min", None))

    def test_a_bad_refresh_at_loses_only_the_week_so_far(self):
        self.last_week()
        self.so_far(datetime.date(2026, 12, 19), 3, at(16, 0, day=21))
        for bad in ("12:30", [1230], ["noon"], {"a": 1}):
            cfg = dict(CFG, xbox=dict(CFG["xbox"], refresh_at=bad))
            result = dashboard.recent(cfg, at(16, 20, day=21), self.files())
            self.assertIsNone(result["xbox_so_far"])
            self.assertEqual(result["xbox"]["week_of"], "Dec 12–18")
            self.assertEqual(len(result["recent"]["kids"]), 4)

    def test_a_sign_in_that_expired_for_the_refresh_shows_a_note_when_there_is_no_week_so_far(self):
        self.state.write_text(json.dumps({"weeks": {"2026-12-12": {"sent_at": "x"}},
                                          "refresh": {"date": "2026-12-21", "signin_expired": "2026-12-21T12:30:00-06:00"}}))
        problem = dashboard.xbox_problem(CFG_REFRESH, at(13, 0, day=21), self.state)
        self.assertEqual((problem["kind"], problem["text"], problem["intro"]),
                         ("xbox_signin", "The Microsoft sign-in for Xbox expired, so this week’s Xbox time isn’t "
                                         "updating.", "Pat needs to sign in to Microsoft again."))
        self.assertEqual(problem["steps"][0][:35], "On a computer with a screen, run `.")
        self.assertIsNone(dashboard.xbox_problem(CFG, at(13, 0, day=21), self.state))
        self.assertIsNone(dashboard.xbox_problem(CFG_REFRESH, at(13, 0, day=21), self.state, refresh_note=False))


class ServerTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        (self.dir / "xbox").mkdir()
        self.files = dashboard.Files(self.dir / "state.json", self.dir / "history.jsonl", self.dir / "xbox-state.json",
                                     self.dir / "xbox", self.dir / "dashboard-cache.json")
        self.files.state.write_text(json.dumps(state()))
        self.svc = day_of_lessons()
        self.config = lambda: CFG

    def serve(self, services=None):
        server = dashboard.build(0, files=self.files, config=lambda: self.config(),
                                 services=lambda cfg: services or self.svc, clock=lambda tz: at(19, 0))
        self.server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def ask(self, method, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        host = {"Host": f"localhost:{self.server.server_port}"}
        connection.request(method, path, headers=host if headers is None else headers)
        response = connection.getresponse()
        return response.status, response.read()

    def test_the_page_and_both_reads_answer_only_on_localhost_and_change_nothing(self):
        self.serve()
        before = self.files.state.read_bytes()
        status, page = self.ask("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Homeroom</title>", page)
        status, body = self.ask("GET", "/api/today")
        self.assertEqual((status, [k["key"] for k in json.loads(body)["kids"]]), (200, ["ann", "ben", "cy", "dee"]))
        self.assertEqual(self.ask("GET", "/api/recent")[0], 200)
        for path in ("/", "/api/today", "/api/recent"):
            self.assertEqual(self.ask("GET", path, {"Host": "evil.example"})[0], 403)
        self.assertEqual(self.ask("GET", "/elsewhere")[0], 404)
        self.assertEqual(self.ask("POST", "/api/today")[0], 501)  # no write route at all
        self.assertEqual(self.files.state.read_bytes(), before)

    def test_both_reads_count_the_carry_over_from_the_history_file(self):
        self.files.history.write_text(json.dumps(row("ben", datetime.date(2026, 12, 17), 7)) + "\n")
        self.config = lambda: CFG_CARRY
        self.serve()
        ben = by_key(json.loads(self.ask("GET", "/api/today")[1]))["ben"]
        self.assertEqual((ben["carried"], ben["status"]), (3, "Done"))
        self.assertEqual(json.loads(self.ask("GET", "/api/recent")[1])["carry_max"], 4)

    def test_the_clock_is_read_while_holding_the_lock_so_a_waiting_request_sees_the_fresh_cache(self):
        held = []
        server = dashboard.build(0, files=self.files, config=lambda: CFG, services=lambda cfg: self.svc,
                                 clock=lambda tz: held.append(server.read_lock.locked()) or at(19, 0))
        self.server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(self.ask("GET", "/api/today")[0], 200)
        self.assertEqual(held, [True])

    def test_settings_that_cant_be_read_answer_500_with_a_plain_message(self):
        self.serve()

        def broken():
            raise SystemExit("bad")

        self.config = broken
        status, body = self.ask("GET", "/api/today")
        self.assertEqual((status, json.loads(body)), (500, {"error": dashboard.SETTINGS_ERROR}))

    def test_two_pages_asking_at_once_read_duolingo_once(self):
        class Slow(FakeServices):
            def courses_and_streak(self, kid):
                time.sleep(0.2)
                return super().courses_and_streak(kid)

        slow = Slow({"ann": snap(104, 1120, 230), "ben": snap(101, 1020), "cy": kd.KidError("rejected", token=True),
                     "dee": snap(104, 1100)})
        self.serve(slow)
        answers = []
        pages = [threading.Thread(target=lambda: answers.append(self.ask("GET", "/api/today")[0])) for _ in range(2)]
        for page in pages:
            page.start()
        for page in pages:
            page.join()
        self.assertEqual(answers, [200, 200])
        self.assertEqual(slow.light, 4)  # not 8


if __name__ == "__main__":
    unittest.main()
