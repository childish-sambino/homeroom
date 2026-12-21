"""Tests for homeroom.duolingo_panel, the read-only "Duolingo today" card: a mix of done, to-go, push, and token-error
kids, the 2-minute cache, the missing-baseline message, a kid that never answers, and that lookout accepts the answer.
Synthetic data only, and nothing touches the network or the Keychain.

    python -m unittest discover -s tests -p 'test_duolingo_panel.py' -v
"""

import contextlib
import copy
import datetime
import io
import json
import pathlib
import shutil
import subprocess
import tempfile
import threading
import types
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from lookout.dashboard import panels

from homeroom import duolingo as kd
from homeroom import duolingo_panel as dp

TZ = ZoneInfo("America/Chicago")
TODAY = "2026-12-18"
KIDS = [{"name": "Ann", "key": "ann", "language_course": "LANG"},
        {"name": "Ben", "key": "ben", "language_course": "LANG"},
        {"name": "Cy", "key": "cy", "language_course": "LANG"},
        {"name": "Dee", "key": "dee", "language_course": "LANG"}]
CFG = {"timezone": "America/Chicago", "send_at": "13:55", "required_lessons": 4, "follow_up_until": "21:00",
       "kids": KIDS}


def at(hour, minute=0, second=0):
    return datetime.datetime(2026, 12, 18, hour, minute, second, tzinfo=TZ)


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
    """A snapshot or KidError for each kid key; counts the snapshots and day summaries it served."""

    def __init__(self, snaps, seconds=25 * 60):
        self.snaps = snaps
        self.seconds = seconds
        self.snapshots = 0
        self.summaries = 0
        self.summary_error = None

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


def by_id(result):
    return {item["id"]: item for item in result["items"]}


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.cache = self.dir / "panel-cache.json"

    def status(self, svc, st=None, now=None, **kw):
        return dp.status(CFG, st or state(), now or at(19, 0), svc, cache=self.cache, **kw)

    def test_done_to_go_and_token_error_kids_each_get_their_line(self):
        items = by_id(self.status(day_of_lessons()))
        self.assertEqual(list(items), ["ann", "ben", "cy", "dee"])
        self.assertEqual((items["ann"]["on"], items["ann"]["state"]),
                         (True, "4 of 4 Spanish lessons, done · 25 min: Spanish 20, Chess 5 · streak 7"))
        self.assertEqual((items["ben"]["on"], items["ben"]["state"]),
                         (False, "1 of 4 Spanish lessons, 3 to go · 25 min, all Spanish · streak 7 · evening push pending"))
        self.assertEqual(items["dee"]["state"],
                         "4 of 4 Spanish lessons, done · 25 min, all Spanish · streak 7 · evening push sent")
        self.assertEqual(items["cy"]["problem"],
                         "Cy’s Duolingo sign-in expired, so today’s lessons can’t be counted. Ask Cy, or check the app.")
        self.assertNotIn("state", items["cy"])

    def test_the_push_line_says_none_went_once_the_follow_up_window_closed(self):
        items = by_id(self.status(day_of_lessons(), now=at(21, 30)))
        self.assertTrue(items["ben"]["state"].endswith("no evening push"))
        self.assertTrue(items["ann"]["state"].endswith("streak 7"))  # the email never showed Ann short

    def test_reading_the_card_leaves_the_days_baseline_and_minutes_split_alone(self):
        st = state()
        before = copy.deepcopy(st)
        self.status(day_of_lessons(), st)
        self.assertEqual(st, before)

    def test_minutes_that_cant_be_read_leave_out_the_minutes_but_keep_the_lessons(self):
        svc = day_of_lessons()
        svc.summary_error = kd.KidError("Duolingo answered HTTP 500")
        ann = by_id(self.status(svc))["ann"]
        self.assertEqual(ann["state"], "4 of 4 Spanish lessons, done · streak 7")

    def test_a_kid_with_no_baseline_is_named_and_not_fetched(self):
        st = state()
        del st["baseline"]["kids"]["ben"]
        svc = day_of_lessons()
        items = by_id(self.status(svc, st))
        self.assertEqual(items["ben"]["problem"], "Ben’s lessons weren’t tracked from the start of today, so they can’t be counted.")
        self.assertEqual(svc.snapshots, 3)

    def test_a_late_baseline_says_which_lessons_weren_t_seen(self):
        st = state()
        st["baseline"]["kids"]["ann"]["at"] = at(7, 12).isoformat()
        self.assertIn("lessons before 7:12 AM weren’t seen", by_id(self.status(day_of_lessons(), st))["ann"]["state"])

    def test_a_kid_that_never_answers_shows_an_error_while_the_others_still_show(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class Stuck(FakeServices):
            def snapshot(self, kid):
                if kid["key"] == "ben":
                    release.wait(10)
                return super().snapshot(kid)

        svc = Stuck({"ann": snap(104, 1120, 230), "ben": snap(101), "cy": snap(100), "dee": snap(102)})
        items = by_id(self.status(svc, deadline=0.2))
        self.assertEqual(items["ben"]["problem"], "Couldn’t reach Duolingo for Ben at this check.")
        self.assertEqual(items["ann"]["on"], True)
        self.assertEqual(items["dee"]["state"].split(",")[0], "2 of 4 Spanish lessons")


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.cache = self.dir / "panel-cache.json"

    def status(self, svc, now):
        return dp.status(CFG, state(), now, svc, cache=self.cache)

    def test_a_reload_within_two_minutes_reads_nothing_and_one_after_that_reads_again(self):
        svc = day_of_lessons()
        first = self.status(svc, at(19, 0))
        self.assertEqual((svc.snapshots, svc.summaries), (4, 3))
        self.assertEqual(self.status(svc, at(19, 1, 59)), first)
        self.assertEqual((svc.snapshots, svc.summaries), (4, 3))
        svc.snaps["ben"] = snap(103, 1100)
        later = self.status(svc, at(19, 2, 0))
        self.assertEqual((svc.snapshots, svc.summaries), (8, 6))
        self.assertTrue(by_id(later)["ben"]["state"].startswith("3 of 4"))

    def test_a_cache_from_another_day_is_ignored(self):
        svc = day_of_lessons()
        self.cache.write_text(json.dumps({"date": "2026-12-17", "at": at(19, 0).isoformat(),
                                          "items": [{"id": "old", "title": "Old", "on": False, "busy": None}]}))
        self.assertEqual(list(by_id(self.status(svc, at(19, 0, 30)))), ["ann", "ben", "cy", "dee"])

    def test_a_cache_file_that_isnt_json_is_replaced(self):
        self.cache.write_text("{half a file")
        svc = day_of_lessons()
        self.assertEqual(len(self.status(svc, at(19, 0))["items"]), 4)
        self.assertEqual(json.loads(self.cache.read_text())["at"], at(19, 0).isoformat())

    def test_no_baseline_today_is_a_message_and_costs_nothing(self):
        svc = day_of_lessons()
        for st in ({}, {"baseline": {"date": "2026-12-17", "kids": {}}}):
            result = dp.status(CFG, st, at(0, 2), svc, cache=self.cache)
            self.assertEqual(len(result["items"]), 1)
            self.assertEqual(result["items"][0]["state"], "No baseline for today yet; the job takes one after midnight.")
        self.assertEqual((svc.snapshots, svc.summaries), (0, 0))
        self.assertFalse(self.cache.exists())


class RunTest(unittest.TestCase):
    def run_panel(self, verb, svc=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(dp.kd, "load_config", return_value=CFG), \
                mock.patch.object(dp.jsonfile, "load", return_value=state()), \
                mock.patch.object(dp.jsonfile, "save"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dp.run(verb, now=at(19, 0), svc=svc or day_of_lessons())
        return code, out.getvalue(), err.getvalue()

    def test_the_status_is_what_lookouts_page_reads(self):
        code, out, _ = self.run_panel("status")
        self.assertEqual(code, 0)
        panel = types.SimpleNamespace(title="Duolingo today")
        runner = lambda *args: subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
        items = panels.items(panel, runner)
        self.assertEqual([i["id"] for i in items], ["ann", "ben", "cy", "dee"])
        self.assertEqual(items[2]["problem"][:6], "Cy’s D")

    def test_switching_anything_fails_with_a_reason_and_reads_nothing(self):
        svc = day_of_lessons()
        for verb in ("on", "off", "cancel"):
            code, out, err = self.run_panel(verb, svc)
            self.assertEqual((code, out), (1, ""))
            self.assertEqual(err, f"error: {dp.READ_ONLY}\n")
        self.assertEqual(svc.snapshots, 0)
