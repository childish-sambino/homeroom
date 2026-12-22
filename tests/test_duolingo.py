"""Tests for homeroom.duolingo: the progress score, the run decision, a kid's token failing, the finish and sign-in
pushes, carry-over in a run, and the email (its states, ordering, subject, and plain-text and HTML parts). Synthetic data only, and nothing touches the network or
the Keychain.

    python -m unittest discover -s tests -p 'test_duolingo.py' -v
"""

import base64
import contextlib
import copy
import datetime
import email.message
import io
import json
import pathlib
import shutil
import ssl
import tempfile
import unittest
import urllib.error
from unittest import mock
from zoneinfo import ZoneInfo

from homeroom import duolingo as kd
from homeroom import duolingo_week

TZ = ZoneInfo("America/Chicago")


def at(hour, minute=0, day=18):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def level(type_="skill", state="passed", done=1, total=1, **extra):
    return {"type": type_, "state": state, "finishedSessions": done, "totalSessions": total, **extra}


def realistic_course():
    """Four sections of ten units; each unit has three skills, a story, a practice, a chest, and a unit review. The
    first two sections are passed, the third has one active unit, and the rest is locked."""
    sections = []
    for s in range(4):
        units = []
        for u in range(10):
            state = "passed" if s < 2 else ("active" if (s, u) == (2, 0) else "locked")
            passed = state == "passed"
            levels = ([level("skill", state, 3 if passed else 0, 3) for _ in range(3)]
                      + [level("story", state, int(passed), 1),
                         level("practice", state, int(passed), 1),
                         level("chest", state, int(passed), 1),
                         level("unit_review", state, int(passed), 1)])
            for i, each in enumerate(levels):
                each.update(id=f"s{s}u{u}l{i}", debugName=f"Unit {10 * s + u + 1}, {each['type']} {i + 1}")
                if each["type"] in ("skill", "story", "practice"):
                    each["pathLevelMetadata"] = {"skillId": f"skill-{s}-{u}"}
            units.append({"levels": levels})
        sections.append({"units": units})
    return {"pathSectioned": sections}


class ProgressScoreTest(unittest.TestCase):
    def setUp(self):
        self.course = realistic_course()
        self.start = kd.progress_score(self.course)
        self.active = self.course["pathSectioned"][2]["units"][0]["levels"][0]

    def test_the_course_is_big_enough_to_mean_something(self):
        levels = sum(len(u["levels"]) for s in self.course["pathSectioned"] for u in s["units"])
        self.assertEqual(levels, 280)
        self.assertGreater(self.start, 100)

    def test_a_session_on_the_active_level_adds_one(self):
        self.assertEqual(self.active["state"], "active")
        self.active["finishedSessions"] += 1
        self.assertEqual(kd.progress_score(self.course), self.start + 1)

    def test_a_level_turning_legendary_adds_one(self):
        passed = self.course["pathSectioned"][0]["units"][3]["levels"][1]
        passed["state"] = "legendary"  # finishedSessions stays 3: legendary practice doesn't add to it
        self.assertEqual(kd.progress_score(self.course), self.start + 1)

    def test_replaying_a_passed_level_adds_nothing(self):
        replay = self.course["pathSectioned"][1]["units"][4]["levels"][0]
        self.assertEqual((replay["state"], replay["finishedSessions"], replay["totalSessions"]), ("passed", 3, 3))
        self.assertEqual(kd.progress_score(self.course), self.start)

    def test_chests_never_count(self):
        chest = self.course["pathSectioned"][2]["units"][0]["levels"][5]
        chest.update(state="legendary", finishedSessions=4)
        self.assertEqual(chest["type"], "chest")
        self.assertEqual(kd.progress_score(self.course), self.start)


def snap(score, xp=None, streak=3, taken=None, title="Spanish"):
    courses = {"LANG": {"subject": "language", "xp": 1000, "title": title},
               "CHESS": {"subject": "chess", "xp": 200, "title": "Chess"},
               "MATH": {"subject": "math", "xp": 50, "title": "Math"}}
    for course_id, value in (xp or {}).items():
        courses[course_id]["xp"] = value
    return {"score": score, "streak": streak, "language_title": title, "courses": courses,
            "at": (taken or at(0, 5)).isoformat()}


def token_error():
    return kd.KidError("Duolingo rejected the token", token=True)


CFG = {"timezone": "America/Chicago", "send_at": "13:55", "required_lessons": 4, "from": "a@example.com",
       "to": ["a@example.com", "b@example.com"],
       "kids": [{"name": "Ann", "key": "ann", "language_course": "LANG"},
                {"name": "Ben", "key": "ben", "language_course": "LANG"},
                {"name": "Cy", "key": "cy", "language_course": "LANG"}]}


class FakeServices:
    """Snapshots by kid key (or a KidError to raise); counts fetches, course reads, and day summaries, and records
    sends and pushes."""

    def __init__(self, snaps):
        self.snaps = snaps
        self.fetches = 0
        self.reads = 0
        self.summaries = {}
        self.seconds = {}
        self.sent = []
        self.pushes = []
        self.push_ok = True
        self.fail_snapshots = set()  # kids whose full snapshot fails while their courses read still works

    def snapshot(self, kid):
        self.fetches += 1
        if kid["key"] in self.fail_snapshots:
            raise kd.KidError("Duolingo answered HTTP 500")
        value = self.snaps[kid["key"]]
        if isinstance(value, Exception):
            raise value
        return dict(value)

    def courses(self, kid):
        self.reads += 1
        value = self.snaps[kid["key"]]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value["courses"])

    def day_summary(self, kid, day):
        self.summaries[kid["key"]] = self.summaries.get(kid["key"], 0) + 1
        return {"xp": 90, "seconds": self.seconds.get(kid["key"], 20 * 60)}

    def chess(self, kid):
        return {"elo": 600, "wins": 3, "losses": 2, "draws": 1}

    def words_total(self, kid, query):
        return 50

    def push(self, title, message):
        self.pushes.append((title, message))
        return self.push_ok

    def send(self, subject, text, html_body):
        self.sent.append((subject, text))
        self.html = html_body


def everyone(score):
    return FakeServices({k: snap(score) for k in ("ann", "ben", "cy")})


class TickTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.paths = (self.dir / "state.json", self.dir / "history.jsonl")

    def state(self):
        return json.loads(self.paths[0].read_text())

    def run_tick(self, now, svc, **kw):
        return kd.tick(CFG, self.paths, now, svc, **kw)

    def day_one(self):
        """A baseline for Dec 18 with every kid at score 100."""
        self.run_tick(at(0, 5, day=18), everyone(100))

    def test_first_run_takes_a_baseline_and_writes_no_history(self):
        self.day_one()
        state = self.state()
        self.assertEqual(state["baseline"]["date"], "2026-12-18")
        self.assertEqual(sorted(state["baseline"]["kids"]), ["ann", "ben", "cy"])
        self.assertFalse(self.paths[1].exists())

    def test_next_day_writes_history_from_the_old_baseline_then_replaces_it(self):
        self.day_one()
        svc = FakeServices({"ann": snap(106, xp={"LANG": 1140, "CHESS": 230}), "ben": snap(100), "cy": token_error()})
        self.run_tick(at(0, 4, day=19), svc)
        rows = [json.loads(line) for line in self.paths[1].read_text().splitlines()]
        self.assertEqual([r["kid"] for r in rows], ["ann", "ben"])  # cy's token failed, so no row
        ann = rows[0]
        self.assertEqual((ann["date"], ann["new_lessons"]), ("2026-12-18", 6))
        self.assertEqual(ann["xp_by_course"], {"LANG": 140, "CHESS": 30})
        self.assertEqual(ann["xp_by_subject"], {"language": 140, "chess": 30})
        self.assertFalse(ann["partial"])
        baseline = self.state()["baseline"]
        self.assertEqual(baseline["date"], "2026-12-19")
        self.assertEqual(baseline["kids"]["ann"]["score"], 106)
        self.assertNotIn("cy", baseline["kids"])

    def test_an_odd_answer_from_an_optional_call_leaves_that_field_unknown_and_the_day_goes_on(self):
        self.day_one()
        svc = FakeServices({k: snap(100) for k in ("ann", "ben", "cy")})
        svc.chess = mock.Mock(side_effect=ValueError("odd shape"))
        svc.words_total = mock.Mock(side_effect=AttributeError("no pagination"))
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING") as logs:
            self.run_tick(at(0, 4, day=19), svc)
        self.assertTrue(any("chess for 2026-12-18: ValueError: odd shape" in line for line in logs.output))
        self.assertTrue(any("words for 2026-12-18: AttributeError" in line for line in logs.output))
        rows = [json.loads(line) for line in self.paths[1].read_text().splitlines()]
        self.assertEqual([r["kid"] for r in rows], ["ann", "ben", "cy"])
        self.assertEqual((rows[0]["words_total"], "chess" in rows[0], rows[0]["minutes"]), (None, False, 20))
        self.assertEqual(self.state()["baseline"]["date"], "2026-12-19")
        self.run_tick(at(13, 55, day=19), svc)
        self.assertEqual(len(svc.sent), 1)

    def test_a_day_whose_total_time_could_not_be_read_has_no_minutes_rather_than_zero(self):
        self.day_one()
        svc = everyone(100)
        svc.day_summary = mock.Mock(side_effect=kd.KidError("Duolingo answered HTTP 500"))
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(0, 4, day=19), svc)
        rows = [json.loads(line) for line in self.paths[1].read_text().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertFalse([r for r in rows if "minutes" in r or "minutes_by_course" in r])

    def test_a_rollover_row_lists_the_levels_that_moved(self):
        self.run_tick(at(0, 5), FakeServices({k: course_snap(realistic_course()) for k in ("ann", "ben", "cy")}))
        self.run_tick(at(0, 4, day=19), FakeServices({k: course_snap(busy_course()) for k in ("ann", "ben", "cy")}))
        ann = json.loads(self.paths[1].read_text().splitlines()[0])
        self.assertEqual(ann["new_lessons"], 4)
        self.assertEqual(ann["levels"], [
            {"name": "Unit 4, story 4", "type": "story", "sessions": 0, "legendary": True, "passed": False},
            {"name": "Unit 21, skill 1", "type": "skill", "sessions": 2, "legendary": False, "passed": False},
            {"name": "Unit 22, story 4", "type": "story", "sessions": 1, "legendary": False, "passed": False}])

    def test_a_baseline_after_half_past_midnight_is_late(self):
        self.run_tick(at(7, 10, day=18), everyone(100))
        self.assertTrue(kd.is_late(self.state()["baseline"]["kids"]["ann"], "2026-12-18", TZ))
        self.assertFalse(kd.is_late(snap(1, taken=at(0, 30)), "2026-12-18", TZ))

    def test_idle_runs_read_only_the_small_courses_call_and_nothing_outside_measure_hours(self):
        self.day_one()
        svc = everyone(100)
        self.assertIsNone(self.run_tick(at(6, 0), svc))
        self.assertEqual((svc.reads, svc.fetches), (0, 0))
        self.assertIsNone(self.run_tick(at(9, 0), svc))
        self.assertEqual((svc.reads, svc.fetches, svc.summaries), (3, 0, {}))  # no XP rose, so no time reads either
        self.assertIsNone(self.run_tick(at(13, 54), svc))
        self.assertEqual((svc.reads, svc.fetches, svc.summaries), (6, 0, {}))

    def test_sends_once_after_send_at_and_not_again(self):
        self.day_one()
        svc = FakeServices({"ann": snap(104), "ben": snap(101), "cy": snap(100)})
        self.run_tick(at(13, 55), svc)
        self.assertEqual(len(svc.sent), 1)
        self.assertEqual(svc.sent[0][0], "Fri: Nudge Cy and Ben")  # Dec 18, most lessons left first
        self.assertEqual(self.state()["sent"], "2026-12-18")
        fetches = svc.fetches
        self.run_tick(at(14, 0), svc)
        self.run_tick(at(20, 0), svc)
        self.assertEqual((len(svc.sent), svc.fetches), (1, fetches))

    def test_the_email_still_goes_out_when_no_baseline_could_be_taken(self):
        self.day_one()
        svc = FakeServices({k: kd.KidError("couldn't reach Duolingo") for k in ("ann", "ben", "cy")})
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(0, 5, day=19), svc)  # the rollover finds nobody
            self.assertEqual(self.state()["baseline"], {"date": "2026-12-19", "taken_at": at(0, 5, day=19).isoformat(), "kids": {}})
            svc.snaps = {k: token_error() for k in svc.snaps}  # and by send time the tokens are dead
            self.run_tick(at(14, 0, day=19), svc)
        subject, body = svc.sent[0]
        self.assertEqual(subject, "Sat: Ann, Ben, and Cy unchecked")
        self.assertEqual(body.count("sign-in expired, so today’s lessons can’t be counted"), 3)
        self.assertIn('-s duolingo-token-cy -w "$(pbpaste)"', body)
        self.assertEqual(self.state()["sent"], "2026-12-19")

    def test_a_kid_missing_from_the_baseline_is_retried_every_half_hour_and_noted_late(self):
        svc = FakeServices({"ann": snap(100), "ben": snap(100), "cy": token_error()})
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(0, 5), svc)
            self.assertEqual(svc.fetches, 3)
            self.run_tick(at(0, 20), svc)  # too soon
            self.assertEqual(svc.fetches, 3)
            self.run_tick(at(0, 40), svc)  # cy's token is still bad
            self.assertEqual(svc.fetches, 4)
        svc.snaps["cy"] = snap(100)
        self.run_tick(at(7, 10), svc)
        self.assertEqual(svc.fetches, 5)  # only cy was fetched
        self.assertTrue(kd.is_late(self.state()["baseline"]["kids"]["cy"], "2026-12-18", TZ))
        self.run_tick(at(8, 0), svc)
        self.assertEqual(svc.fetches, 5)  # nobody is missing now
        svc.snaps["cy"] = snap(104)
        self.run_tick(at(14, 0), svc)
        self.assertIn("Cy, Spanish: Done", svc.sent[0][1])
        self.assertIn("Lessons before 7:10 AM weren’t seen.", svc.sent[0][1])

    def test_a_refused_mail_login_stops_the_days_retries(self):
        self.day_one()
        svc = everyone(101)
        svc.send = mock.Mock(side_effect=kd.MailRejected("Gmail refused the login"))
        with self.assertRaises(kd.MailRejected):
            self.run_tick(at(14, 0), svc)
        self.assertEqual(self.state()["mail_failed"], "2026-12-18")
        fetches = svc.fetches
        self.assertIsNone(self.run_tick(at(14, 5), svc))
        self.assertEqual((svc.fetches, svc.send.call_count), (fetches, 1))

    def test_a_token_failure_for_one_kid_leaves_the_others_in_the_email(self):
        self.day_one()
        svc = FakeServices({"ann": snap(105), "ben": token_error(), "cy": snap(102)})
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(14, 1), svc)
        subject, body = svc.sent[0]
        self.assertEqual(subject, "Fri: Nudge Cy, 2 Spanish lessons left")
        self.assertIn("Ann, Spanish: Done", body)
        self.assertIn("Ben, LANG: Can’t tell", body)
        self.assertIn('-s duolingo-token-ben -w "$(pbpaste)"', body)
        self.assertIn("Cy, Spanish: 2 to go", body)

    def test_a_first_run_after_send_at_skips_the_day_instead_of_sending_zeros(self):
        svc = FakeServices({"ann": snap(100), "ben": snap(100), "cy": snap(100)})
        self.run_tick(at(17, 30), svc)  # installed in the evening
        self.run_tick(at(17, 35), svc)
        self.assertEqual(svc.sent, [])
        self.assertEqual(self.state()["baseline"]["date"], "2026-12-18")
        self.run_tick(at(0, 5, day=19), svc)  # the next day runs normally
        svc.snaps["ann"] = snap(104)
        self.run_tick(at(13, 55, day=19), svc)
        self.assertEqual([s for s, _ in svc.sent], ["Sat: Nudge Ben and Cy"])

    def test_a_kid_still_missing_at_send_time_gets_a_late_baseline_and_a_note(self):
        svc = FakeServices({"ann": snap(100), "ben": snap(100), "cy": token_error()})
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(0, 5), svc)
        svc.snaps["cy"] = snap(150)
        self.run_tick(at(14, 0), svc)
        self.assertIn("Lessons before 2:00 PM weren’t seen.", svc.sent[0][1])
        self.assertEqual(self.state()["baseline"]["kids"]["cy"]["score"], 150)

    def test_the_html_part_sent_with_the_email_is_the_html_email(self):
        self.day_one()
        svc = FakeServices({"ann": snap(104), "ben": snap(101), "cy": token_error()})
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(14, 0), svc)
        _, text = svc.sent[0]
        self.assertTrue(svc.html.startswith("<!doctype html>"))
        self.assertIn(text.splitlines()[0], svc.html)  # the same verdict leads both parts
        self.assertIn("<table", svc.html)
        self.assertNotIn("<table", text)
        self.assertIn("duolingo-token-cy", svc.html)

    def test_dry_run_prints_at_any_time_without_sending_or_saving(self):
        self.day_one()
        before = self.paths[0].read_text()
        svc = FakeServices({k: snap(104) for k in ("ann", "ben", "cy")})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_tick(at(9, 0), svc, dry_run=True)
        self.assertEqual(svc.sent, [])
        self.assertIn("Subject: Fri: All 3 done with Duolingo", out.getvalue())
        self.assertIn("Everyone finished today’s lessons.", out.getvalue())
        self.assertNotIn("<table", out.getvalue())  # the plain-text part, not the HTML
        self.assertEqual(self.paths[0].read_text(), before)

    def test_now_sends_early_without_using_up_the_scheduled_send(self):
        self.day_one()
        svc = FakeServices({k: snap(101) for k in ("ann", "ben", "cy")})
        self.run_tick(at(9, 30), svc, force=True)
        self.assertEqual(len(svc.sent), 1)
        self.assertNotIn("sent", self.state())
        self.run_tick(at(13, 56), svc)
        self.assertEqual(len(svc.sent), 2)

    def test_a_failure_after_sendmail_is_recorded_so_it_isnt_resent(self):
        self.day_one()
        svc = everyone(101)
        svc.send = mock.Mock(side_effect=kd.MailAttempted("SMTPServerDisconnected"))
        with self.assertRaises(kd.MailAttempted), self.assertLogs("lookout.homeroom.duolingo", "ERROR"):
            self.run_tick(at(14, 0), svc)
        self.assertEqual(self.state()["sent"], "2026-12-18")


DAY = datetime.date(2026, 12, 17)  # a Thursday


def result(name, lessons=None, title="Spanish", xp=None, late_at=None, error=None, minutes=20, streak=3, carried=0,
           carry_over=None):
    return {"name": name, "key": name.lower(), "error": error, "lessons": lessons, "xp": xp or {}, "minutes": minutes,
            "streak": streak, "title": title, "late_at": late_at, "extra_rows": [], "carried": carried,
            "carry_over": carry_over}


def email_for(results, required=4, fixer=None):
    return kd.build_email(results, required, DAY, fixer)


def status_lines(text):
    """The lines of the STATUS section, up to the first blank line."""
    return text.split("STATUS\n", 1)[1].split("\n\n", 1)[0].splitlines()


class KidResultTest(unittest.TestCase):
    KID = {"name": "Ann", "key": "ann", "language_course": "DUOLINGO_ES_EN"}

    def test_a_late_baseline_keeps_the_count_and_records_when_it_was_taken_in_12_hour_time(self):
        late = kd.kid_result(self.KID, snap(100, taken=at(7, 12)), snap(103), {"xp": 0, "seconds": 0}, TZ, "2026-12-18")
        self.assertEqual((late["lessons"], late["late_at"]), (3, "7:12 AM"))
        pm = kd.kid_result(self.KID, snap(100, taken=at(14, 0)), snap(103), None, TZ, "2026-12-18")
        self.assertEqual(pm["late_at"], "2:00 PM")
        on_time = kd.kid_result(self.KID, snap(100), snap(104, xp={"LANG": 1120, "CHESS": 230}),
                                {"xp": 90, "seconds": 22 * 60 + 20}, TZ, "2026-12-18")
        self.assertEqual((on_time["lessons"], on_time["late_at"], on_time["minutes"], on_time["xp"]),
                         (4, None, 22, {"language": 120, "chess": 30}))

    def test_a_course_title_from_the_api_is_collapsed_to_one_line(self):
        r = kd.kid_result(self.KID, snap(100), snap(101, title="Span\nish\r\n  Course\t"), None, TZ, "2026-12-18")
        self.assertEqual(r["title"], "Span ish Course")
        subject, text, _ = kd.build_email([r], 4, DAY)
        self.assertNotRegex(subject, r"[\r\n]")
        self.assertIn("Nudge Ann, 3 Span ish Course lessons left", subject)

    def test_no_baseline_means_unknown_but_keeps_what_was_fetched(self):
        r = kd.kid_result(self.KID, None, snap(103), {"xp": 0, "seconds": 600}, TZ, "2026-12-18")
        self.assertEqual((r["lessons"], r["minutes"], r["streak"]), (None, 10, 3))

    def test_a_failed_fetch_names_the_language_from_the_kids_course(self):
        r = kd.kid_result(self.KID, None, None, None, TZ, "2026-12-18")
        self.assertEqual(r["title"], "Spanish")
        self.assertEqual(kd.course_title("DUOLINGO_JA_EN"), "Japanese")
        self.assertEqual(kd.course_title("DUOLINGO_XX_EN"), "DUOLINGO_XX_EN")


class EmailTest(unittest.TestCase):
    def test_states_are_ordered_most_to_go_first_then_cant_tell_then_done(self):
        results = [result("Done1", 5), result("Short", 3), result("Blind", error=kd.KidError("down")),
                   result("Far", 0), result("Done2", 4)]
        subject, text, html_ = email_for(results)
        self.assertEqual([line.split(",")[0] for line in status_lines(text) if not line.startswith("  ")],
                         ["Far", "Short", "Blind", "Done1", "Done2"])
        for name, word in (("Far", "4 to go"), ("Short", "1 to go"), ("Blind", "Can’t tell"), ("Done1", "Done")):
            self.assertIn(f"{name}, ", next(line for line in status_lines(text) if line.startswith(name)))
            self.assertIn(word, next(line for line in status_lines(text) if line.startswith(name)))
        positions = [html_.index(f">{name}</div>") for name in ("Far", "Short", "Blind", "Done1", "Done2")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(f'color:{kd.NUDGE_AMBER}">4 to go<', html_)
        self.assertIn(f'color:{kd.SLATE}">Can’t tell<', html_)
        self.assertIn(f'color:{kd.PATH_GREEN}">Done<', html_)

    def test_a_late_baseline_is_a_lower_bound_never_cant_tell(self):
        short = result("Ben", 2, xp={"language": 48}, late_at="7:40 AM")
        subject, text, html_ = email_for([short, result("Cy", 5)])
        lines = status_lines(text)
        row = lines.index("Ben, Spanish: 2 to go")
        self.assertEqual(lines[row + 1], "  Lessons before 7:40 AM weren’t seen.")  # directly under the row
        self.assertIn("Spanish: 48 XP, at least 2 new lessons", text)
        self.assertIn("Lessons before 7:40 AM weren’t seen.", html_)
        self.assertNotIn("Can’t tell", text)
        self.assertIn("Spanish: 0 XP, 0 new lessons", email_for([result("Ann", 0, late_at="7:40 AM")])[1])  # no "at least 0"
        done = result("Cy", 5, late_at="7:40 AM")  # already at the goal, so the bound is enough
        self.assertIn("Cy, Spanish: Done", email_for([done])[1])

    def test_a_lower_bound_count_never_claims_a_definite_remainder_in_the_subject_or_verdict(self):
        late = result("Cy", 0, late_at="7:40 AM")
        subject, text, html_ = email_for([late])
        self.assertEqual(subject, "Thu: Nudge Cy, up to 4 Spanish lessons left")
        self.assertEqual(text.splitlines()[0], "Cy may still need up to 4 Spanish lessons.")
        self.assertIn("Cy may still need up to 4 Spanish lessons.", html_)
        mixed = email_for([result("Ben", 2, late_at="7:40 AM"), result("Ann", 1)])
        self.assertEqual(mixed[1].splitlines()[0],
                         "Ann still needs 3 Spanish lessons. Ben may still need up to 2 Spanish lessons.")
        self.assertEqual(mixed[0], "Thu: Nudge Ann and Ben")
        self.assertEqual(email_for([result("Ben", 2)])[0], "Thu: Nudge Ben, 2 Spanish lessons left")

    def test_cant_tell_copy_for_a_rejected_token_other_errors_and_a_missing_baseline(self):
        secret = "HTTP 500 at https://example.com/secret"
        rows = [result("Ann", error=kd.KidError("Duolingo rejected the token", token=True)),
                result("Ben", error=kd.KidError(secret)), result("Cy", None)]
        subject, text, html_ = email_for(rows)
        self.assertIn("Ann’s Duolingo sign-in expired, so today’s lessons can’t be counted. Ask Ann, or check the app.", text)
        self.assertIn("Couldn’t reach Duolingo for Ben at this check.", text)
        self.assertIn("Cy’s lessons weren’t tracked from the start of today, so they can’t be counted.", text)
        for output in (text, html_):
            self.assertNotIn(secret, output)
            self.assertNotIn("401", output)
        self.assertEqual(text.splitlines()[0],
                         "Ann’s sign-in expired, so Ann’s lessons can’t be counted. Couldn’t reach Duolingo for Ben, so Ben’s lessons can’t be "
                         "counted. Cy’s lessons can’t be counted today.")

    def test_the_verdict_leads_the_text_and_the_html_and_appears_once_so_the_preview_doesnt_repeat_it(self):
        mixed = [result("Ben", 2), result("Ann", error=kd.KidError("x", token=True)), result("Cy", 5)]
        subject, text, html_ = email_for(mixed)
        verdict = "Ben still needs 2 Spanish lessons. Ann’s sign-in expired, so Ann’s lessons can’t be counted."
        self.assertEqual(text.splitlines()[0], verdict)
        self.assertEqual(html_.count(verdict), 1)
        everyone = email_for([result("Ann", 4), result("Ben", 6)])
        self.assertEqual(everyone[1].splitlines()[0], "Everyone finished today’s lessons.")
        unchecked = email_for([result("Ann", 4), result("Ben", 5), result("Cy", error=kd.KidError("x"))])
        self.assertTrue(unchecked[1].startswith("Ann and Ben finished today’s lessons. Couldn’t reach Duolingo for Cy"))

    def test_subject_variants(self):
        error = kd.KidError("x", token=True)
        cases = [
            ([result("Ben", 2), result("Ann", error=error), result("Cy", 5)], "Thu: Nudge Ben, 2 Spanish lessons left"),
            ([result("Ben", 3), result("Ann", 0), result("Cy", 5)], "Thu: Nudge Ann and Ben"),
            ([result("Ben", 3), result("Ann", 0), result("Cy", 1)], "Thu: Nudge Ann, Cy, and Ben"),
            ([result("Ben", 3, title=None), result("Cy", 5)], "Thu: Nudge Ben, 1 lesson left"),
            ([result("Cy", 5), result("Ben", 4), result("Ann", error=error)], "Thu: Cy and Ben done, Ann unchecked"),
            ([result("Ann", error=error), result("Ben", None)], "Thu: Ann and Ben unchecked"),
            ([result("Ben", 1), result("Ann", 0), result("Cy", error=error)], "Thu: Nudge Ann and Ben"),
            ([result("Cy", 5), result("Ben", 4), result("Ann", 9)], "Thu: All 3 done with Duolingo"),
        ]
        for rows, expected in cases:
            self.assertEqual(email_for(rows)[0], expected)

    def test_html_escapes_names_and_course_titles(self):
        name, title = 'A<i>&"n', 'Span<b>&"ish'
        rows = [result(name, 1, title=title), result("Ben", error=kd.KidError("x", token=True))]
        rows[1]["name"] = name + "2"
        _, text, html_ = email_for(rows, fixer='P<u>"')
        for raw in (name, title, 'P<u>"'):
            self.assertNotIn(raw, html_)
        for escaped in ('A&lt;i&gt;&amp;&quot;n', 'Span&lt;b&gt;&amp;&quot;ish', 'P&lt;u&gt;&quot;: to fix A&lt;i&gt;&amp;&quot;n2’s sign-in'):
            self.assertIn(escaped, html_)
        self.assertIn(name, text)  # the plain-text part is not HTML

    def test_other_subjects_list_only_nonzero_ones_and_flag_the_one_that_beats_the_language(self):
        busy = result("Ben", 2, xp={"language": 48, "chess": 455, "math": 30})
        subject, text, html_ = email_for([busy])
        self.assertIn("  Also: Chess 455 XP, Math 30 XP\n  More chess than Spanish today\n", text)
        self.assertIn(f'color:{kd.NUDGE_AMBER}">More chess than Spanish today<', html_)
        calm = result("Cy", 5, title="Japanese", xp={"language": 132, "chess": 100, "math": 0})
        _, text, html_ = email_for([calm])
        self.assertIn("  Also: Chess 100 XP\n", text)
        self.assertNotIn("More ", text)
        self.assertNotIn("Math", text)
        self.assertNotIn("More ", html_)
        _, text, _ = email_for([result("Ann", 4, xp={"language": 100, "chess": 90, "music": 300})])
        self.assertIn("More music than Spanish today", text)  # the subject that beats the language, by name

    def test_details_show_numbers_in_a_right_aligned_cell_and_leave_room_for_extra_rows(self):
        one = result("Ben", 1, xp={"language": 10}, minutes=85, streak=1)
        one["extra_rows"] = [("Xbox", "Forza 40 min", "plain")]
        _, text, html_ = email_for([one])
        self.assertIn("  Spanish: 10 XP, 1 new lesson\n  On Duolingo: 85 min\n  Streak: 1 day\n  Xbox: Forza 40 min\n", text)
        self.assertIn('text-align:right">10 XP, 1 new lesson<', html_)
        self.assertIn(">Forza 40 min<", html_)

    def test_the_lesson_track_has_a_pip_per_required_lesson(self):
        def track(r):
            return kd.track_html(r, 4)

        mid = track(result("A", 2))
        self.assertEqual((mid.count("border-radius:7px"), mid.count(f"background:{kd.PATH_GREEN}")), (4, 2))
        self.assertIn('aria-hidden="true"', mid)
        self.assertNotIn("+", mid)
        extra = track(result("A", 7))
        self.assertEqual((extra.count(f"background:{kd.PATH_GREEN}"), extra.count(">+3<")), (4, 1))
        unknown = track(result("A", None))
        self.assertEqual((unknown.count(">?<"), unknown.count(f"background:{kd.PATH_GREEN}")), (4, 0))

    def test_carried_lessons_count_toward_the_goal_everywhere_the_email_states_it(self):
        carry = {"max": 4, "since": "2026-12-14"}
        rows = [result("Ann", 2, carried=2, carry_over=carry), result("Ben", 0, carried=4, carry_over=carry),
                result("Cy", 1, carried=1, carry_over=carry), result("Dee", 9, carry_over=carry)]
        subject, text, html_ = email_for(rows)
        self.assertEqual(subject, "Thu: Nudge Cy, 2 Spanish lessons left")
        self.assertEqual(text.splitlines()[0], "Cy still needs 2 Spanish lessons.")
        for line in ("Ann, Spanish: Done", "Ben, Spanish: Done", "Cy, Spanish: 2 to go", "  Carried over: 2 from yesterday",
                     "  For tomorrow: 4 extra carry over, the most allowed"):
            self.assertIn(line, status_lines(text) + text.splitlines())
        self.assertIn("  Spanish: 0 XP, 1 new lesson\n  Carried over: 1 from yesterday\n", text)  # the count stays real
        self.assertIn(">+4<", html_)  # only what carries, not the 5 past the goal
        self.assertNotIn(">+5<", html_)

    def test_a_carry_that_covers_the_day_is_done_whether_or_not_the_lessons_can_be_counted(self):
        free = [result("Ann", carried=4, error=kd.KidError("x", token=True)),
                result("Ben", carried=4, error=kd.KidError("down")), result("Cy", carried=4)]
        subject, text, html_ = email_for(free + [result("Dee", 2)])
        self.assertEqual(subject, "Thu: Nudge Dee, 2 Spanish lessons left")
        self.assertEqual(text.splitlines()[0], "Dee still needs 2 Spanish lessons.")
        for name in ("Ann", "Ben", "Cy"):
            self.assertIn(f"{name}, Spanish: Done", status_lines(text))
        self.assertIn("duolingo-token-ann", text + html_)  # the sign-in still needs redoing
        subject, text, _ = email_for(free + [result("Dee", 5)])
        self.assertEqual((subject, text.splitlines()[0]), ("Thu: All 4 done with Duolingo", "Everyone is done for today."))
        worked = email_for([result("Ann", 2, carried=4), result("Ben", 5)])
        self.assertEqual(worked[1].splitlines()[0], "Everyone finished today’s lessons.")
        mixed = email_for([result("Ann", 0, carried=4), result("Ben", 5), result("Cy", error=kd.KidError("down"))])
        self.assertTrue(mixed[1].startswith("Ann and Ben are done for today. Couldn’t reach Duolingo for Cy"))

    def test_the_track_rings_the_carried_pips_apart_from_the_filled_ones(self):
        carry = {"max": 4, "since": "2026-12-14"}
        ring, fill = f"border:2px solid {kd.PATH_GREEN}", f"background:{kd.PATH_GREEN}"
        mid = kd.track_html(result("A", 1, carried=2, carry_over=carry), 4)
        self.assertEqual((mid.count("border-radius:7px"), mid.count(ring), mid.count(fill)), (4, 2, 1))
        unknown = kd.track_html(result("A", None, carried=1, carry_over=carry), 4)
        self.assertEqual((unknown.count(ring), unknown.count(">?<")), (1, 3))

    def test_the_token_command_reads_the_clipboard_on_a_mac_and_uses_lookouts_store_elsewhere(self):
        with mock.patch.object(kd.sys, "platform", "darwin"):
            self.assertIn('-s duolingo-token-ann -w "$(pbpaste)"', kd.token_hint("ann"))
        with mock.patch.object(kd.sys, "platform", "linux"), \
                mock.patch.object(kd.keychain, "store_hint", lambda name: f"store {name}"):
            self.assertEqual(kd.token_hint("ann"), "store duolingo-token-ann")

    def test_the_fix_block_appears_only_for_a_rejected_token_and_holds_the_exact_command(self):
        error = kd.KidError("Duolingo rejected the token", token=True)
        subject, text, html_ = email_for([result("Ann", error=error), result("Ben", error=kd.KidError("down"))], fixer="Pat")
        command = kd.token_hint("ann")
        self.assertIn("Pat: to fix Ann’s sign-in", html_)
        self.assertIn("Sign Ann in at duolingo.com in an Incognito window.", html_)
        self.assertIn(f">{kd.html.escape(command)}</div>", html_)
        self.assertIn("white-space:nowrap;border:1px solid", html_)
        self.assertIn(f"font-family:{kd.MONO};font-size:12px", html_)
        self.assertIn(f"\n  {command}\n", text)
        self.assertIn("PAT: TO FIX ANN’S SIGN-IN", text)
        self.assertNotIn("Ben’s sign-in", html_)  # an unreachable Duolingo has nothing to fix
        self.assertNotIn("duolingo-token-ben", text + html_)
        quiet = email_for([result("Ben", error=kd.KidError("down")), result("Cy", 2)])
        for output in quiet[1:]:
            self.assertNotIn("jwt_token", output)
            self.assertNotIn("pbpaste", output)

    def test_without_a_fixer_the_fix_block_is_addressed_generically(self):
        _, text, html_ = email_for([result("Ann", error=kd.KidError("x", token=True))])
        self.assertIn("To fix Ann’s sign-in", html_)
        self.assertIn("TO FIX ANN’S SIGN-IN", text)

    def test_the_html_follows_the_email_constraints(self):
        rows = [result("Ben", 2, xp={"language": 48, "chess": 455}), result("Ann", error=kd.KidError("x", token=True))]
        html_ = email_for(rows, fixer="Pat")[2]
        for banned in ("<style", "<link", "<img", "@font-face", "background:#fff", "background:white", "background-color:#fff"):
            self.assertNotIn(banned, html_)
        self.assertIn("max-width:560px", html_)
        body = html_.split("<body", 1)[1].split(">", 1)[0]
        self.assertNotIn("background", body)
        self.assertEqual(html_.count(f"background-color:{kd.FIX_PANEL}"), 1)


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://example.com", code, "x", headers, None)


class OnceTest(unittest.TestCase):
    def once(self, error):
        with mock.patch.object(kd.urllib.request, "urlopen", side_effect=error):
            return kd.Duolingo._once("https://example.com", "tok")

    def test_401_and_403_mean_the_token_is_bad(self):
        for code in (401, 403):
            with self.assertRaises(kd.KidError) as caught:
                self.once(http_error(code))
            self.assertTrue(caught.exception.token)

    def test_429_and_5xx_are_transient_and_honor_retry_after(self):
        with self.assertRaises(kd.Transient) as caught:
            self.once(http_error(429, "12"))
        self.assertEqual(caught.exception.retry_after, 12.0)
        for code in (500, 503):
            with self.assertRaises(kd.Transient) as caught:
                self.once(http_error(code))
            self.assertIsNone(caught.exception.retry_after)

    def test_other_4xx_is_a_plain_failure_and_a_dropped_connection_is_transient(self):
        with self.assertRaises(kd.KidError) as caught:
            self.once(http_error(404))
        self.assertFalse(caught.exception.token)
        for err in (urllib.error.URLError("down"), ssl.SSLError("read failed"), TimeoutError()):
            with self.assertRaises(kd.Transient):
                self.once(err)



USER = {"streak": 3, "courses": [{"id": "LANG", "subject": "language", "xp": 1000, "title": "Spanish"},
                                 {"id": "CHESS", "subject": "chess", "xp": 200, "title": "Chess"}]}


def course_snap(course, taken=None):
    """A snapshot built from a path the way the API client builds it, so it carries levels and names."""
    return dict(kd.build_snapshot(USER, course, "LANG"), at=(taken or at(0, 5)).isoformat())


def busy_course():
    """realistic_course() after a day's lessons: the first skill of the active unit from 0 to 2 sessions, a passed
    story in section 0 turned legendary, a passed 3/3 skill replayed, the active unit's chest at 1 session, and the
    next unit's locked story passed 1/1. Four lessons in all."""
    course = realistic_course()
    sections = course["pathSectioned"]
    sections[2]["units"][0]["levels"][0]["finishedSessions"] = 2
    sections[0]["units"][3]["levels"][3]["state"] = "legendary"
    sections[1]["units"][4]["levels"][0]["finishedSessions"] = 3
    sections[2]["units"][0]["levels"][5]["finishedSessions"] = 1
    story = sections[2]["units"][1]["levels"][3]
    story.update(state="passed", finishedSessions=1)
    return course


class LevelCountTest(unittest.TestCase):
    def test_a_day_of_lessons_is_counted_level_by_level_and_matches_the_score(self):
        base, current = course_snap(realistic_course()), course_snap(busy_course())
        total, moved = kd.count_lessons(base, current)
        self.assertEqual(total, 4)
        self.assertEqual(moved, [
            {"name": "Unit 4, story 4", "type": "story", "sessions": 0, "legendary": True, "passed": False},
            {"name": "Unit 21, skill 1", "type": "skill", "sessions": 2, "legendary": False, "passed": False},
            {"name": "Unit 22, story 4", "type": "story", "sessions": 1, "legendary": False, "passed": False}])
        self.assertEqual(current["score"] - base["score"], total)

    def test_a_unit_review_passed_without_a_recorded_session_counts_once_and_only_on_the_day_it_passed(self):
        course = realistic_course()
        review = course["pathSectioned"][2]["units"][0]["levels"][6]
        self.assertEqual(review["type"], "unit_review")
        base = course_snap(course)
        review.update(state="passed", finishedSessions=0)
        current = course_snap(course)
        total, moved = kd.count_lessons(base, current)
        self.assertEqual(total, 1)
        self.assertEqual(moved, [{"name": "Unit 21, unit_review 7", "type": "unit_review", "sessions": 0,
                                  "legendary": False, "passed": True}])
        self.assertEqual(kd.count_lessons(current, course_snap(course))[0], 0)

    def test_levels_without_progress_are_not_kept_and_chests_never_are(self):
        levels, names = kd.level_progress(realistic_course())
        self.assertEqual(levels["s0u0l0"], [3, "passed"])
        self.assertNotIn("s2u0l0", levels)  # an active skill with no sessions yet
        self.assertFalse([k for k in levels if k.endswith("l5")])  # the chests
        self.assertEqual(names["s0u0l0"], ["Unit 1, skill 1", "skill"])
        self.assertEqual(kd.level_progress({"pathSectioned": [{"units": [{"levels": [level("skill", "passed", 1, 1)]}]}]}),
                         ({"0.0.0": [1, "passed"]}, {"0.0.0": ["an unnamed level", "skill"]}))

    def test_a_baseline_from_before_levels_were_saved_counts_by_the_score_difference(self):
        base, current = course_snap(realistic_course()), course_snap(busy_course())
        old = {k: v for k, v in base.items() if k != "levels"}
        self.assertEqual(kd.count_lessons(old, current), (4, None))
        self.assertEqual(kd.count_lessons(base, {k: v for k, v in current.items() if k != "levels"}), (4, None))

    def test_the_skills_with_progress_are_summed_for_the_learned_words_request(self):
        course = realistic_course()
        course["pathSectioned"][0]["units"][0]["levels"][5]["pathLevelMetadata"] = {"skillId": "from-a-chest"}
        course["pathSectioned"][0]["units"][0]["levels"][6]["pathLevelClientData"] = {"skillIds": ["from-a-review"]}
        practice = course["pathSectioned"][1]["units"][0]["levels"][4]
        practice.pop("pathLevelMetadata")
        practice["pathLevelClientData"] = {"skillIds": ["extra-1", "extra-2"]}
        skills = kd.progressed_skills(course)
        self.assertEqual(len(skills), 20 + 2)  # twenty passed units, plus the two skills a practice level lists
        self.assertEqual(skills[0], {"finishedLevels": 5, "finishedSessions": 11, "skillId": {"id": "skill-0-0"}})
        ids = [e["skillId"]["id"] for e in skills]
        self.assertNotIn("from-a-chest", ids)
        self.assertNotIn("from-a-review", ids)
        self.assertNotIn("skill-2-0", ids)  # the active unit has no finished session yet
        self.assertEqual(kd.build_snapshot(USER, course, "LANG")["lexeme_query"]["skills"], skills)


class StoredSnapshotTest(unittest.TestCase):
    def test_a_baseline_keeps_the_levels_but_not_the_names_or_the_words_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = (pathlib.Path(tmp) / "state.json", pathlib.Path(tmp) / "history.jsonl")
            kd.tick(CFG, paths, at(0, 5), FakeServices({k: course_snap(realistic_course()) for k in ("ann", "ben", "cy")}))
            kid = json.loads(paths[0].read_text())["baseline"]["kids"]["ann"]
        self.assertIn("levels", kid)
        self.assertNotIn("names", kid)
        self.assertNotIn("lexeme_query", kid)
        self.assertEqual(kd.stored({"score": 1, "names": {}, "lexeme_query": {}}), {"score": 1})


def lang_courses(language, chess=200):
    return {"LANG": {"subject": "language", "xp": language, "title": "Spanish"},
            "CHESS": {"subject": "chess", "xp": chess, "title": "Chess"}}


class MeasureTest(unittest.TestCase):
    def start(self, seconds=600):
        return {"xp": {"LANG": 1000, "CHESS": 200}, "seconds": seconds, "by_course": {}, "settle": None}

    def test_two_subjects_in_one_reading_share_the_new_seconds_by_xp_and_time_that_posts_late_follows_them(self):
        m = self.start()
        kd.advance(m, lang_courses(1060, 220), 1400)
        self.assertEqual((m["by_course"], m["seconds"]), ({"LANG": 600, "CHESS": 200}, 1400))
        self.assertEqual(m["settle"], {"LANG": 60, "CHESS": 20})
        kd.advance(m, lang_courses(1060, 220), 1500)  # no XP, but time posted late: shared like the last reading
        self.assertEqual((m["by_course"], m["settle"]), ({"LANG": 675, "CHESS": 225}, None))
        kd.advance(m, lang_courses(1060, 220), 1550)  # nothing explains these seconds
        self.assertEqual((m["by_course"], m["seconds"]), ({"LANG": 675, "CHESS": 225}, 1550))
        self.assertEqual(kd.minute_parts(1550, m["by_course"]), (26, {"LANG": 11, "CHESS": 4, "other": 11}))

    def test_a_measure_that_starts_unknown_attributes_nothing_on_its_first_reading(self):
        m = self.start(seconds=None)
        kd.advance(m, lang_courses(1060), 900)
        self.assertEqual((m["by_course"], m["seconds"], m["settle"]), ({}, 900, None))
        kd.advance(m, lang_courses(1090), 1100)
        self.assertEqual(m["by_course"], {"LANG": 200})

    def test_the_time_a_course_the_baseline_lacked_earns_counts_whole(self):
        m = self.start(seconds=0)
        m["xp"].pop("CHESS")
        kd.advance(m, lang_courses(1000, 230), 300)
        self.assertEqual(m["by_course"], {"CHESS": 300})

    def test_apportion_adds_up_to_the_total_with_the_leftover_going_to_the_largest_fraction(self):
        self.assertEqual(kd.apportion(7, {"a": 1, "b": 1}), {"a": 4, "b": 3})
        self.assertEqual(kd.apportion(27, {"language": 1200, "chess": 400}), {"language": 20, "chess": 7})
        self.assertEqual(kd.apportion(10, {"a": 3, "b": 0, "c": -2}), {"a": 10})
        self.assertEqual((kd.apportion(0, {"a": 1}), kd.apportion(5, {})), ({}, {}))
        for total in range(1, 60):
            self.assertEqual(sum(kd.apportion(total, {"a": 5, "b": 3, "c": 1, "d": 1}).values()), total)

    def test_each_course_is_listed_under_its_own_name_and_only_the_main_language_uses_the_kids_title(self):
        courses = {"ES": {"subject": "language", "title": "Spanish"}, "JA": {"subject": "language", "title": "Japa\nnese"},
                   "CH": {"subject": "chess", "title": "Chess"}, "MA": {"subject": "math", "title": "Math"},
                   "MA2": {"subject": "math", "title": "More math"}}
        parts = kd.group_parts({"ES": 30, "JA": 10, "CH": 20, "MA": 3, "MA2": 2, "other": 4, "GONE": 2}, courses, "ES")
        self.assertEqual(parts, {"language": 30, "language:Japa nese": 10, "chess": 20, "math": 5, "other": 6})
        self.assertEqual(kd.minutes_line(71, parts, "Spanish"), "71 min: Spanish 30, Japa nese 10, Chess 20, Math 5, other 6")
        self.assertEqual(kd.part_label("language:French", "Spanish"), "French")

    def test_a_history_rows_minutes_group_the_same_way_and_a_row_from_before_per_course_still_reads(self):
        row = {"minutes_by_course": {"ES": 30, "CH": 20},
               "course_info": {"ES": {"subject": "language", "title": "Spanish"}, "CH": {"subject": "chess", "title": "Chess"}}}
        self.assertEqual(kd.row_parts(row, "ES"), {"language": 30, "chess": 20})
        self.assertEqual(kd.row_parts(row, "JA"), {"language:Spanish": 30, "chess": 20})
        self.assertEqual(kd.row_parts({"minutes_by_subject": {"language": 5, "other": 1}}, "ES"), {"language": 5, "other": 1})
        self.assertIsNone(kd.row_parts({}, "ES"))

    def test_the_minutes_line_names_the_subjects_in_order_and_puts_what_nobody_claimed_last(self):
        self.assertEqual(kd.minutes_line(77, {"chess": 25, "language": 52}, "Spanish"), "77 min: Spanish 52, Chess 25")
        self.assertEqual(kd.minutes_line(75, {"other": 5, "music": 5, "chess": 20, "language": 50}, None),
                         "75 min: Language 50, Chess 20, Music 5, other 5")
        self.assertEqual(kd.minutes_line(60, {"language": 60}, "Spanish"), "60 min, all Spanish")
        self.assertEqual(kd.minutes_line(20, {"other": 20}, "Spanish"), "20 min")
        self.assertEqual(kd.minutes_line(0, {}, "Spanish"), "0 min")
        self.assertEqual(kd.minutes_line(9, None, "Spanish"), "9 min")

    def test_measure_hours_default_to_seven_to_ten_and_follow_the_config(self):
        self.assertTrue(kd.in_measure_hours({}, at(7, 0)))
        self.assertFalse(kd.in_measure_hours({}, at(6, 59)))
        self.assertFalse(kd.in_measure_hours({}, at(22, 0)))
        self.assertTrue(kd.in_measure_hours({"measure_hours": ["06:00", "23:00"]}, at(22, 30)))


class DayServices(FakeServices):
    """Ann's day follows a list of checkpoints, by the time of the run. Ben and Cy never move, and their time reads 0."""
    POINTS = ([(at(0, 0), 1000, 200, 0)]
              + [(at(15, 5 * i), 1015 + 15 * i, 200, 300 * (i + 1)) for i in range(4)]
              + [(at(16, 5 * i), 1060, 220 + 20 * i, 1500 + 300 * i) for i in range(6)]
              + [(at(17, 0), 1070, 350, 3400)])

    def __init__(self):
        super().__init__({})
        self.now = at(0, 0)

    def checkpoint(self, moment):
        return [p for p in self.POINTS if p[0] <= moment][-1]

    def snap_for(self, kid):
        if kid["key"] != "ann":
            return snap(100)
        _, language, chess, _ = self.checkpoint(self.now)
        return snap(100, xp={"LANG": language, "CHESS": chess}, taken=self.now)

    @property
    def snaps(self):
        return {k["key"]: self.snap_for(k) for k in CFG["kids"]}

    @snaps.setter
    def snaps(self, value):
        pass

    def day_summary(self, kid, day):
        self.summaries[kid["key"]] = self.summaries.get(kid["key"], 0) + 1
        if kid["key"] != "ann":
            return {"xp": 0, "seconds": 0}
        moment = self.now if day == self.now.date().isoformat() else self.POINTS[-1][0]
        return {"xp": 90, "seconds": self.checkpoint(moment)[3]}


class WholeDayTest(unittest.TestCase):
    def test_a_day_of_five_minute_runs_splits_the_minutes_and_costs_the_requests_the_plan_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = (pathlib.Path(tmp) / "state.json", pathlib.Path(tmp) / "history.jsonl")
            svc, moment = DayServices(), at(0, 5)
            while moment <= at(0, 5, day=19):
                svc.now = moment
                kd.tick(CFG, paths, moment, svc)
                moment += datetime.timedelta(minutes=5)
            rows = {r["kid"]: r for r in map(json.loads, paths[1].read_text().splitlines()) if r["date"] == "2026-12-18"}
        self.assertEqual(len(svc.sent), 1)
        self.assertEqual(svc.fetches, 9)  # the two rollovers and the send, three kids each
        self.assertEqual(svc.reads, 3 * 179)  # every in-window run but the send's
        self.assertEqual(svc.summaries["ann"], 14 + 1 + 1)  # 11 XP rises, 3 settles, the send, the rollover
        self.assertEqual((rows["ann"]["minutes"], rows["ann"]["minutes_by_course"]), (57, {"LANG": 22, "CHESS": 35}))
        self.assertEqual(rows["ann"]["course_info"], {"LANG": {"subject": "language", "title": "Spanish"},
                                                      "CHESS": {"subject": "chess", "title": "Chess"}})
        self.assertEqual((rows["ben"]["minutes"], rows["ben"]["minutes_by_course"]), (0, {}))
        self.assertEqual(rows["ann"]["words_total"], 50)
        self.assertEqual(rows["ann"]["chess"], {"elo": 600, "wins": 3, "losses": 2, "draws": 1})
        self.assertEqual(rows["ann"]["new_lessons"], 0)
        self.assertNotIn("levels", rows["ann"])  # this day's snapshots carry no per-level progress


class MinutesLineEmailTest(unittest.TestCase):
    KID = {"name": "Ann", "key": "ann", "language_course": "LANG"}

    def line(self, seconds, by_course):
        r = kd.kid_result(self.KID, snap(100), snap(104), {"xp": 90, "seconds": seconds}, TZ, "2026-12-18",
                          measured={"by_course": by_course})
        return [line for line in kd.build_email([r], 4, DAY)[1].splitlines() if "On Duolingo" in line]

    def test_the_daily_email_splits_the_minutes_by_subject(self):
        self.assertEqual(self.line(4620, {"LANG": 3120, "CHESS": 1500}), ["  On Duolingo: 77 min: Spanish 52, Chess 25"])

    def test_a_second_language_course_is_named_by_its_own_title(self):
        current = snap(104)
        current["courses"]["JA"] = {"subject": "language", "xp": 10, "title": "Japanese"}
        r = kd.kid_result(self.KID, snap(100), current, {"xp": 90, "seconds": 4200}, TZ, "2026-12-18",
                          measured={"by_course": {"LANG": 1800, "JA": 600, "CHESS": 1200, "MATH": 600}})
        self.assertEqual(r["parts"], {"language": 30, "language:Japanese": 10, "chess": 20, "math": 10})
        self.assertIn("  On Duolingo: 70 min: Spanish 30, Japanese 10, Chess 20, Math 10\n", kd.build_email([r], 4, DAY)[1])

    def test_time_nobody_claimed_shows_as_other_and_one_subject_reads_all_of_it(self):
        self.assertEqual(self.line(4500, {"LANG": 3000, "CHESS": 1200}), ["  On Duolingo: 75 min: Spanish 50, Chess 20, other 5"])
        self.assertEqual(self.line(3600, {"LANG": 3600}), ["  On Duolingo: 60 min, all Spanish"])
        self.assertEqual(self.line(1200, {}), ["  On Duolingo: 20 min"])


PUSHES = dict(CFG, follow_up_until="21:00")
NO_EMAIL = {k: v for k, v in PUSHES.items() if k != "send_at"}
QUIET = {k: v for k, v in CFG.items() if k != "send_at"}  # no email and no finish pushes
CARRY = {"max": 4, "since": "2026-12-17"}
SIGN_IN = ("Duolingo", "Cy’s Duolingo sign-in expired, so lessons can’t be counted. The steps to fix it are on the "
                       "dashboard.")


class DayCase(unittest.TestCase):
    """A Dec 18 with a baseline for every kid at score 100. No email unless a test's config asks for one."""
    CONFIG = NO_EMAIL

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.paths = (self.dir / "state.json", self.dir / "history.jsonl")
        self.svc = everyone(100)
        kd.tick(self.CONFIG, self.paths, at(0, 5), self.svc)
        self.svc.fetches = 0

    def state(self):
        return json.loads(self.paths[0].read_text())

    def entries(self):
        return self.state()["follow_up"]["kids"]

    def run_tick(self, now, ann=None, ben=None, cy=None, cfg=None, **kw):
        """A run where each kid is at a (score, xp), fails with an error, or is still at the baseline."""
        self.svc.snaps = {key: value if isinstance(value, Exception) else snap(value[0], xp=value[1])
                          for key, value in (("ann", ann or (100, None)), ("ben", ben or (100, None)),
                                             ("cy", cy or (100, None)))}
        return kd.tick(cfg or self.CONFIG, self.paths, now, self.svc, **kw)

    def yesterday(self, **lessons):
        self.paths[1].write_text("".join(
            json.dumps({"date": "2026-12-17", "kid": kid, "new_lessons": n, "partial": False}) + "\n"
            for kid, n in lessons.items()))


class FollowUpTest(DayCase):
    def test_without_any_email_a_kid_is_counted_on_each_language_rise_and_pushed_once_when_done(self):
        def ben(now, score, xp):
            self.run_tick(now, ben=(score, xp))

        ben(at(8, 0), 100, None)
        self.assertEqual(self.svc.fetches, 3)  # each kid once, as the day's entries are made
        ben(at(8, 5), 100, None)
        self.assertEqual(self.svc.fetches, 3)
        ben(at(14, 30), 103, {"LANG": 1060})
        self.assertEqual((self.svc.fetches, self.svc.pushes), (4, []))  # counted again, still short
        ben(at(14, 35), 103, {"LANG": 1060})
        self.assertEqual(self.svc.fetches, 5)  # once more, in case the lessons trail the XP
        ben(at(15, 0), 103, {"LANG": 1060, "CHESS": 230})
        self.assertEqual(self.svc.fetches, 5)  # chess alone doesn't prompt a recount
        ben(at(15, 30), 106, {"LANG": 1100, "CHESS": 230})
        self.assertEqual((self.svc.fetches, self.svc.pushes), (6, [("Duolingo", "Ben finished: 6 Spanish lessons")]))
        ben(at(16, 0), 107, {"LANG": 1140, "CHESS": 230})
        self.assertEqual((self.svc.fetches, len(self.svc.pushes)), (6, 1))
        self.assertEqual(self.entries()["ben"], {"lessons": 6, "pushed": True})
        self.run_tick(at(21, 5), ann=(104, {"LANG": 1100}), ben=(107, {"LANG": 1140, "CHESS": 230}))
        self.assertEqual((self.svc.fetches, len(self.svc.pushes)), (6, 1))  # past follow_up_until
        self.assertEqual(self.svc.sent, [])

    def test_a_kid_already_done_on_the_days_first_watched_run_is_pushed_without_a_new_rise(self):
        self.run_tick(at(10, 0), ann=(104, {"LANG": 1100}), cfg=QUIET)  # pushes not on yet: the split takes the rise
        self.assertNotIn("follow_up", self.state())
        self.run_tick(at(12, 0), ann=(104, {"LANG": 1100}))
        self.run_tick(at(12, 5), ann=(104, {"LANG": 1100}))
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ann finished: 4 Spanish lessons")])

    def test_entries_the_email_made_before_an_upgrade_never_push_twice(self):
        state = self.state()
        state["follow_up"] = {"date": "2026-12-18", "kids": {"ann": {"lessons": 1, "pushed": True},
                                                             "ben": {"lessons": 1, "pushed": False}}}
        self.paths[0].write_text(json.dumps(state))
        self.run_tick(at(15, 0), ann=(104, {"LANG": 1100}), ben=(101, None), cy=(104, {"LANG": 1100}))
        self.assertEqual([m for _, m in self.svc.pushes], ["Cy finished: 4 Spanish lessons"])  # cy had no entry
        self.run_tick(at(15, 5), ann=(104, {"LANG": 1100}), ben=(104, {"LANG": 1100}), cy=(104, {"LANG": 1100}))
        self.assertEqual([m for _, m in self.svc.pushes][1:], ["Ben finished: 4 Spanish lessons"])

    def test_a_rise_on_the_run_that_sends_the_email_is_counted_on_the_next_read(self):
        self.run_tick(at(10, 0), cfg=PUSHES)
        self.run_tick(at(13, 55), ann=(104, {"LANG": 1100}), cfg=PUSHES)  # the send takes the reading that saw the rise
        self.assertIn("Ann, Spanish: Done", self.svc.sent[0][1])
        self.assertEqual(self.svc.pushes, [])
        self.run_tick(at(14, 0), ann=(104, {"LANG": 1100}), cfg=PUSHES)
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ann finished: 4 Spanish lessons")])

    def test_a_count_that_trails_the_xp_is_looked_at_once_more_on_the_next_read(self):
        self.run_tick(at(10, 0))
        self.run_tick(at(15, 0), ben=(100, {"LANG": 1020}))  # the XP is in, the lessons aren't yet
        self.assertEqual(self.svc.pushes, [])
        self.run_tick(at(15, 5), ben=(104, {"LANG": 1020}))  # no new XP
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ben finished: 4 Spanish lessons")])

    def test_counts_one_lesson_behind_the_xp_all_day_still_reach_the_push(self):
        self.run_tick(at(10, 0))
        for i in range(4):
            self.run_tick(at(15, 5 * i), ben=(100 + i, {"LANG": 1020 + 20 * i}))
        self.assertEqual(self.svc.pushes, [])
        self.run_tick(at(15, 20), ben=(104, {"LANG": 1080}))  # no new XP
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ben finished: 4 Spanish lessons")])

    def test_a_rise_that_moves_no_lesson_costs_one_extra_count_and_no_more(self):
        self.run_tick(at(10, 0))
        counts = []
        for minute, xp in ((0, 1020), (5, 1020), (10, 1020), (15, 1020), (20, 1040), (25, 1040), (30, 1040)):
            self.run_tick(at(15, minute), ben=(100, {"LANG": xp}))
            counts.append(self.svc.fetches - 3)
        self.assertEqual(counts, [1, 2, 2, 2, 3, 4, 4])

    def test_a_trailing_count_after_the_email_run_took_the_rise_is_looked_at_once_more_too(self):
        self.run_tick(at(10, 0), cfg=PUSHES)
        self.run_tick(at(13, 55), ben=(100, {"LANG": 1020}), cfg=PUSHES)
        self.run_tick(at(14, 0), ben=(100, {"LANG": 1020}), cfg=PUSHES)
        self.run_tick(at(14, 5), ben=(104, {"LANG": 1020}), cfg=PUSHES)
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ben finished: 4 Spanish lessons")])

    def test_a_push_that_failed_is_retried_on_the_next_run_without_counting_again(self):
        self.run_tick(at(10, 0))
        self.svc.push_ok = False
        self.run_tick(at(15, 30), ben=(105, {"LANG": 1100}))
        fetches = self.svc.fetches
        self.assertEqual(len(self.svc.pushes), 1)
        self.assertFalse(self.entries()["ben"]["pushed"])
        self.svc.push_ok = True
        self.run_tick(at(15, 35), ben=(105, {"LANG": 1100}))
        self.run_tick(at(15, 40), ben=(105, {"LANG": 1100}))
        self.assertEqual((len(self.svc.pushes), self.svc.fetches), (2, fetches))
        self.assertTrue(self.entries()["ben"]["pushed"])

    def test_a_count_that_failed_is_tried_again_on_the_next_read_without_a_new_rise(self):
        self.run_tick(at(10, 0))
        self.svc.fail_snapshots = {"ben"}
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(15, 0), ben=(105, {"LANG": 1100}))  # the goal is reached, but the recount fails
        self.assertEqual(self.svc.pushes, [])
        self.assertTrue(self.entries()["ben"]["recount"])
        self.svc.fail_snapshots = set()
        self.run_tick(at(15, 5), ben=(105, {"LANG": 1100}))  # no new XP: the spent rise is remembered
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ben finished: 5 Spanish lessons")])
        self.assertEqual(self.entries()["ben"], {"lessons": 5, "pushed": True})
        fetches = self.svc.fetches
        self.run_tick(at(15, 10), ben=(105, {"LANG": 1100}))
        self.assertEqual((len(self.svc.pushes), self.svc.fetches), (1, fetches))

    def test_without_follow_up_until_nobody_is_pushed(self):
        self.run_tick(at(15, 0), ann=(110, {"LANG": 1100}), cfg=QUIET)
        self.assertEqual((self.svc.pushes, self.svc.fetches), ([], 0))


class CarryOverRunTest(DayCase):
    CONFIG = dict(NO_EMAIL, carry_over=CARRY)

    def test_a_free_day_gets_no_entry_and_no_push(self):
        self.yesterday(ben=8)
        self.run_tick(at(10, 0))
        self.assertEqual(sorted(self.entries()), ["ann", "cy"])
        self.run_tick(at(11, 0), ben=(105, {"LANG": 1100}))
        self.assertEqual((self.svc.pushes, self.svc.fetches), ([], 2))

    def test_a_free_day_kid_with_an_expired_sign_in_still_gets_that_push(self):
        self.yesterday(cy=8)
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(7, 0), cy=token_error())
        self.assertEqual(self.svc.pushes, [SIGN_IN])

    def test_an_unpushed_entry_from_before_the_upgrade_stays_quiet_when_the_day_turns_out_free(self):
        self.yesterday(ben=8)
        state = self.state()
        state["follow_up"] = {"date": "2026-12-18", "kids": {"ben": {"lessons": 0, "pushed": False}}}
        self.paths[0].write_text(json.dumps(state))
        self.run_tick(at(15, 0), ben=(105, {"LANG": 1100}))
        self.assertEqual(self.svc.pushes, [])

    def test_the_push_says_what_was_carried_in_and_what_carries_on(self):
        self.yesterday(ann=6, ben=5)
        self.run_tick(at(10, 0), ann=(102, {"LANG": 1100}), ben=(105, {"LANG": 1100}), cy=(105, {"LANG": 1100}))
        self.assertEqual([m for _, m in self.svc.pushes], [
            "Ann finished: 2 Spanish lessons, plus 2 carried over",
            "Ben finished: 5 Spanish lessons, plus 1 carried over. 2 carry over to tomorrow",
            "Cy finished: 5 Spanish lessons. 1 carries over to tomorrow"])

    def test_a_days_extras_are_carried_once_the_rollover_has_written_its_row(self):
        self.run_tick(at(0, 4, day=19), ann=(107, {"LANG": 1200}))  # Friday: 7 lessons
        self.run_tick(at(9, 0, day=19), ann=(108, {"LANG": 1220}))
        self.assertEqual(self.svc.pushes, [("Duolingo", "Ann finished: 1 Spanish lesson, plus 3 carried over")])

    def test_the_email_and_the_lessons_report_count_what_was_carried_in(self):
        self.yesterday(ann=6, cy=8)
        self.run_tick(at(13, 55), ann=(102, None), ben=(101, None), cfg=dict(self.CONFIG, send_at="13:55"))
        subject, text = self.svc.sent[0]
        self.assertEqual(subject, "Fri: Nudge Ben, 3 Spanish lessons left")
        self.assertIn("Ann, Spanish: Done", text)
        self.assertIn("Cy, Spanish: Done", text)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            kd.lessons_report(self.CONFIG, self.state(), at(14, 0), self.svc, self.paths[1])
        self.assertIn("Ann, Spanish: 2 new lessons since 12:05 AM\n  2 carried over from yesterday\n", out.getvalue())
        state = self.state()
        del state["baseline"]["kids"]["cy"]
        with contextlib.redirect_stdout(out):
            kd.lessons_report(self.CONFIG, state, at(14, 0), self.svc, self.paths[1])
        self.assertIn("Cy: no baseline today, so nothing to count\n  4 carried over from yesterday\n", out.getvalue())


class SignInPushTest(DayCase):
    CONFIG = QUIET  # no follow_up_until: this push doesn't wait for it

    def run_quietly(self, now, **kids):
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(now, **kids)

    def test_an_expired_sign_in_pushes_once_a_day_and_only_in_measure_hours(self):
        self.run_tick(at(6, 0), cy=token_error())
        self.assertEqual(self.svc.pushes, [])
        self.run_quietly(at(7, 0), cy=token_error())
        self.run_tick(at(7, 5), cy=token_error())
        self.run_tick(at(21, 55), cy=token_error())
        self.assertEqual(self.svc.pushes, [SIGN_IN])

    def test_a_kid_whose_token_failed_at_the_rollover_has_no_baseline_and_still_gets_the_push(self):
        self.run_quietly(at(0, 5, day=19), cy=token_error())
        self.assertNotIn("cy", self.state()["baseline"]["kids"])
        self.assertEqual(self.svc.pushes, [])  # the midnight run never pushes
        self.run_quietly(at(7, 0, day=19), cy=token_error())
        self.run_tick(at(7, 5, day=19), cy=token_error())
        self.assertEqual(self.svc.pushes, [SIGN_IN])
        self.assertEqual(self.state()["signin_pushed"], {"cy": "2026-12-19"})

    def test_a_push_that_did_not_go_is_tried_again(self):
        self.svc.push_ok = False
        self.run_quietly(at(7, 0), cy=token_error())
        self.assertNotIn("signin_pushed", self.state())
        self.svc.push_ok = True
        self.run_tick(at(7, 5), cy=token_error())
        self.run_tick(at(7, 10), cy=token_error())
        self.assertEqual(self.svc.pushes, [SIGN_IN, SIGN_IN])

    def test_an_outage_never_pushes(self):
        down = kd.KidError("Duolingo answered HTTP 503")
        self.run_quietly(at(7, 0), cy=down)
        self.run_quietly(at(0, 5, day=19), cy=down)
        self.run_tick(at(7, 0, day=19), cy=down)
        self.assertEqual(self.svc.pushes, [])


class NoEmailTest(DayCase):
    def test_nothing_is_emailed_on_its_own_but_a_run_by_hand_still_works(self):
        self.run_tick(at(14, 0))
        self.run_tick(at(23, 0))
        self.assertEqual(self.svc.sent, [])
        self.run_tick(at(14, 0), force=True)
        self.assertEqual(len(self.svc.sent), 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_tick(at(14, 0), dry_run=True)
        self.assertIn("Subject: Fri: Nudge", out.getvalue())

    def test_a_missing_baseline_is_retried_until_measure_hours_end(self):
        down = kd.KidError("Duolingo answered HTTP 503")
        with self.assertLogs("lookout.homeroom.duolingo", "WARNING"):
            self.run_tick(at(0, 5, day=19), cy=down)
            for now in (at(14, 0, day=19), at(21, 55, day=19), at(22, 30, day=19)):
                self.svc.fetches = 0
                self.run_tick(now, cy=down)
                self.assertEqual(self.state()["retried"], min(now, at(21, 55, day=19)).isoformat())


def jwt(user=1):
    claims = base64.urlsafe_b64encode(json.dumps({"sub": user}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


class WordsLearnedTest(unittest.TestCase):
    KID = {"name": "Ben", "key": "ben", "language_course": "DUOLINGO_JA_EN"}
    QUERY = {"learning": "ja", "from": "en", "skills": [{"finishedLevels": 1, "finishedSessions": 2, "skillId": {"id": "s"}}]}

    def ask(self, answer, query=None):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(answer).encode()
        with mock.patch.object(kd.keychain, "secret", return_value=jwt()), \
                mock.patch.object(kd.urllib.request, "urlopen", return_value=response) as urlopen:
            total = kd.Duolingo(CFG).words_total(self.KID, self.QUERY if query is None else query)
        return total, urlopen

    def test_the_total_comes_from_a_post_of_the_progressed_skills(self):
        total, urlopen = self.ask({"pagination": {"totalLexemes": 52}})
        self.assertEqual(total, 52)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertIn("/users/1/courses/ja/en/learned-lexemes?limit=1&", request.full_url)
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), {"lastTotalLexemeCount": 0, "progressedSkills": self.QUERY["skills"]})

    def test_a_course_that_answers_with_no_words_is_unknown_and_so_is_one_with_no_progress(self):
        self.assertIsNone(self.ask({"pagination": {"totalLexemes": 0}})[0])
        self.assertIsNone(self.ask({})[0])
        for query in ({}, dict(self.QUERY, skills=[]), dict(self.QUERY, learning=None), dict(self.QUERY, **{"from": ""})):
            total, urlopen = self.ask({"pagination": {"totalLexemes": 9}}, query)
            self.assertIsNone(total)
            urlopen.assert_not_called()

    def test_a_get_stays_a_get_with_no_body(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with mock.patch.object(kd.urllib.request, "urlopen", return_value=response) as urlopen:
            kd.Duolingo._once("https://example.com", "tok")
        request = urlopen.call_args.args[0]
        self.assertEqual((request.get_method(), request.data), ("GET", None))
        self.assertIsNone(request.get_header("Content-type"))


class ChessTest(unittest.TestCase):
    KID = {"name": "Ben", "key": "ben", "language_course": "DUOLINGO_JA_EN"}

    def ask(self, answer):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(answer).encode()
        with mock.patch.object(kd.keychain, "secret", return_value=jwt()), \
                mock.patch.object(kd.urllib.request, "urlopen", return_value=response) as urlopen:
            result = kd.Duolingo(CFG).chess(self.KID)
        return result, urlopen

    def test_the_rating_is_read_from_beside_the_record_in_the_live_answer(self):
        result, urlopen = self.ask({"activeMatches": [], "completedMatches": [], "eloRating": 516, "matchHistory": [{"id": 1}],
                                    "record": {"wins": 3, "losses": 2, "draws": 1}, "paginationToken": "x"})
        self.assertEqual(result, {"elo": 516, "wins": 3, "losses": 2, "draws": 1})
        self.assertTrue(urlopen.call_args.args[0].full_url.endswith("/chess/1/1/matches"))

    def test_a_missing_rating_or_count_is_unknown_or_zero_and_an_answer_with_no_record_is_unknown(self):
        self.assertEqual(self.ask({"eloRating": None, "record": {"wins": 2}})[0], {"elo": None, "wins": 2, "losses": 0, "draws": 0})
        for answer in ({}, {"eloRating": 516}, {"eloRating": 516, "record": None}, {"record": [1, 2]}, []):
            self.assertIsNone(self.ask(answer)[0], answer)


class RunTest(unittest.TestCase):
    """run() against stand-ins: the weekly step follows the daily tick on a scheduled run only."""

    class FakeJob:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, body):
            return body() or 0

    def run_job(self, command=None, **kwargs):
        calls = []
        with mock.patch.object(kd.joblog, "Job", self.FakeJob), mock.patch.object(kd, "load_config", return_value=CFG), \
                mock.patch.object(kd, "Live"), \
                mock.patch.object(kd, "tick", side_effect=lambda *a, **k: calls.append(("daily", k))), \
                mock.patch.object(duolingo_week, "tick", side_effect=lambda *a, **k: calls.append(("weekly", k))):
            code = kd.run(command, **kwargs)
        return code, calls

    def test_a_scheduled_run_does_the_weekly_step_after_the_daily_tick(self):
        code, calls = self.run_job()
        self.assertEqual((code, [name for name, _ in calls]), (0, ["daily", "weekly"]))

    def test_now_and_dry_run_leave_the_weekly_step_alone(self):
        self.assertEqual([name for name, _ in self.run_job(now=True)[1]], ["daily"])
        self.assertEqual([name for name, _ in self.run_job(dry_run=True)[1]], ["daily"])

    def test_the_week_command_runs_only_the_weekly_step_with_the_flags(self):
        _, calls = self.run_job("week", dry_run=True)
        self.assertEqual(calls, [("weekly", {"force": False, "dry_run": True})])
        _, calls = self.run_job("week", now=True)
        self.assertEqual(calls, [("weekly", {"force": True, "dry_run": False})])


class MigrationTest(unittest.TestCase):
    """State written by the code before levels, minutes by subject, and follow-ups existed."""

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.paths = (self.dir / "state.json", self.dir / "history.jsonl")

    def old_state(self, taken):
        kids = {k: {"at": taken.isoformat(), "courses": snap(100)["courses"], "language_title": "Spanish",
                    "score": 100, "streak": 3} for k in ("ann", "ben", "cy")}
        self.paths[0].write_text(json.dumps({"baseline": {"date": "2026-12-18", "taken_at": taken.isoformat(), "kids": kids},
                                             "retried": taken.isoformat()}))

    def state(self):
        return json.loads(self.paths[0].read_text())

    def services(self, score):
        svc = FakeServices({k: dict(snap(score, xp={"LANG": 1060, "CHESS": 220}), levels={"s0": [1, "active"]})
                            for k in ("ann", "ben", "cy")})
        svc.seconds = {k: 1600 for k in ("ann", "ben", "cy")}
        return svc

    def test_an_old_baseline_gets_a_split_counts_by_score_and_rolls_over_into_the_new_shape(self):
        self.old_state(at(0, 3))
        svc = self.services(103)
        kd.tick(CFG, self.paths, at(10, 0), svc)
        measure = self.state()["baseline"]["measure"]["ann"]
        self.assertEqual((measure["seconds"], measure["by_course"]), (1600, {"LANG": 1200, "CHESS": 400}))
        kd.tick(CFG, self.paths, at(13, 55), svc)
        text = svc.sent[0][1]
        self.assertIn("Ann, Spanish: 1 to go", text)  # 103 vs 100 by score, though the snapshot has levels
        self.assertIn("On Duolingo: 27 min: Spanish 20, Chess 7", text)
        kd.tick(CFG, self.paths, at(0, 4, day=19), svc)
        rows = [json.loads(line) for line in self.paths[1].read_text().splitlines()]
        self.assertEqual({r["kid"] for r in rows}, {"ann", "ben", "cy"})
        ann = rows[0]
        self.assertEqual((ann["new_lessons"], ann["minutes"], ann["minutes_by_course"]), (3, 27, {"LANG": 20, "CHESS": 7}))
        self.assertNotIn("levels", ann)
        self.assertEqual(self.state()["baseline"]["kids"]["ann"]["levels"], {"s0": [1, "active"]})

    def test_a_late_old_baseline_leaves_the_time_already_on_the_clock_as_other(self):
        self.old_state(at(7, 10))
        svc = self.services(101)
        kd.tick(CFG, self.paths, at(10, 0), svc)
        measure = self.state()["baseline"]["measure"]["ann"]
        self.assertEqual((measure["seconds"], measure["by_course"]), (1600, {}))
        kd.tick(CFG, self.paths, at(13, 55), svc)
        self.assertIn("  On Duolingo: 27 min\n", svc.sent[0][1])


class LessonsReportTest(unittest.TestCase):
    def report(self, state, svc):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kd.lessons_report(CFG, state, at(11, 0), svc)
        return code, out.getvalue().splitlines()

    def test_each_kids_moved_levels_are_listed_in_path_order(self):
        old = {k: v for k, v in course_snap(realistic_course()).items() if k not in kd.TRANSIENT}
        no_levels = {k: v for k, v in old.items() if k != "levels"}
        state = {"baseline": {"date": "2026-12-18", "taken_at": at(0, 5).isoformat(),
                              "kids": {"ann": old, "ben": no_levels}}}
        svc = FakeServices({k: course_snap(busy_course()) for k in ("ann", "ben", "cy")})
        code, lines = self.report(state, svc)
        self.assertEqual(code, 0)
        self.assertEqual(lines, [
            "Ann, Spanish: 4 new lessons since 12:05 AM",
            "  Unit 4, story 4 (story): turned legendary",
            "  Unit 21, skill 1 (skill): 2 sessions",
            "  Unit 22, story 4 (story): 1 session",
            "Ben, Spanish: 4 new lessons since 12:05 AM",
            "  This baseline came from before levels were saved, so only the total is known.",
            "Cy: no baseline today, so nothing to count"])

    def test_a_kid_that_cant_be_reached_is_named_and_a_missing_baseline_is_an_error(self):
        state = {"baseline": {"date": "2026-12-18", "taken_at": at(0, 5).isoformat(),
                              "kids": {"ann": course_snap(realistic_course())}}}
        code, lines = self.report(state, FakeServices({"ann": kd.KidError("Duolingo answered HTTP 404")}))
        self.assertEqual((code, lines[0]), (0, "Ann: couldn't reach Duolingo (Duolingo answered HTTP 404)"))
        code, lines = self.report({"baseline": {"date": "2026-12-17", "kids": {}}}, FakeServices({}))
        self.assertEqual((code, lines), (1, ["No baseline for today yet; the job takes one after midnight."]))


class ConfigTest(unittest.TestCase):
    def load(self, **extra):
        with mock.patch.object(kd, "load_kids_config", return_value=dict(CFG, **extra)):
            return kd.load_config()

    def test_send_at_and_carry_over_are_optional_and_checked(self):
        self.load(send_at=None, carry_over=None)
        self.load(carry_over={"max": 4, "since": "2026-12-21"})
        for bad in ({"send_at": "1:55 PM"}, {"carry_over": 4}, {"carry_over": {"since": "2026-12-21"}},
                    {"carry_over": {"max": 0, "since": "2026-12-21"}}, {"carry_over": {"max": True, "since": "2026-12-21"}},
                    {"carry_over": {"max": "4", "since": "2026-12-21"}}, {"carry_over": {"max": 4}},
                    {"carry_over": {"max": 4, "since": "Dec 21"}}):
            with self.assertRaises(SystemExit, msg=str(bad)) as caught:
                self.load(**bad)
            self.assertIn(next(iter(bad)), str(caught.exception))

    def test_a_config_file_without_send_at_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps({k: v for k, v in CFG.items() if k != "send_at"}))
            with mock.patch("homeroom.config.CONFIG", path):
                self.assertNotIn("send_at", kd.load_config())

    def test_the_new_settings_are_checked_and_all_of_them_are_optional(self):
        self.assertEqual(self.load()["required_lessons"], 4)
        self.load(measure_hours=["06:00", "23:00"], follow_up_until="21:00", weekly={"send_day": "Saturday", "send_at": "08:00"})
        for bad in ({"measure_hours": ["22:00", "07:00"]}, {"measure_hours": "07:00"}, {"measure_hours": ["7am", "10pm"]},
                    {"follow_up_until": "9pm"}, {"weekly": {"send_day": "Someday", "send_at": "08:00"}},
                    {"weekly": {"send_day": "Saturday"}}, {"weekly": "Saturday"},
                    {"measure_hours": ["07:00", "20:00"], "follow_up_until": "21:00"}, {"follow_up_until": "22:30"}):
            with self.assertRaises(SystemExit, msg=str(bad)), mock.patch.object(kd.sys, "stderr", io.StringIO()):
                self.load(**bad)


if __name__ == "__main__":
    unittest.main()
