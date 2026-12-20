"""Tests for homeroom.duolingo: the progress score, the run decision, a kid's token failing, and the email (its
states, ordering, subject, and plain-text and HTML parts). Synthetic data only, and nothing touches the network or
the Keychain.

    python -m unittest discover -s tests -p 'test_duolingo.py' -v
"""

import contextlib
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

TZ = ZoneInfo("America/Chicago")


def at(hour, minute=0, day=18):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def level(type_="skill", state="passed", done=1, total=1):
    return {"type": type_, "state": state, "finishedSessions": done, "totalSessions": total}


def realistic_course():
    """Four sections of ten units; each unit has three skills, a story, a practice, a chest, and a unit review. The
    first two sections are passed, the third has one active unit, and the rest is locked."""
    sections = []
    for s in range(4):
        units = []
        for u in range(10):
            state = "passed" if s < 2 else ("active" if (s, u) == (2, 0) else "locked")
            passed = state == "passed"
            units.append({"levels": [level("skill", state, 3 if passed else 0, 3) for _ in range(3)]
                          + [level("story", state, int(passed), 1),
                             level("practice", state, int(passed), 1),
                             level("chest", state, int(passed), 1),
                             level("unit_review", state, int(passed), 1)]})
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
    """Snapshots by kid key (or a KidError to raise); counts fetches and records sends."""

    def __init__(self, snaps):
        self.snaps = snaps
        self.fetches = 0
        self.sent = []

    def snapshot(self, kid):
        self.fetches += 1
        value = self.snaps[kid["key"]]
        if isinstance(value, Exception):
            raise value
        return dict(value)

    def day_summary(self, kid, day):
        return {"xp": 90, "seconds": 20 * 60}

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

    def test_a_baseline_after_half_past_midnight_is_late(self):
        self.run_tick(at(7, 10, day=18), everyone(100))
        self.assertTrue(kd.is_late(self.state()["baseline"]["kids"]["ann"], "2026-12-18", TZ))
        self.assertFalse(kd.is_late(snap(1, taken=at(0, 30)), "2026-12-18", TZ))

    def test_idle_runs_make_no_network_calls(self):
        self.day_one()
        svc = FakeServices({})
        self.assertIsNone(self.run_tick(at(9, 0), svc))
        self.assertIsNone(self.run_tick(at(13, 54), svc))
        self.assertEqual(svc.fetches, 0)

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


def result(name, lessons=None, title="Spanish", xp=None, late_at=None, error=None, minutes=20, streak=3):
    return {"name": name, "key": name.lower(), "error": error, "lessons": lessons, "xp": xp or {}, "minutes": minutes,
            "streak": streak, "title": title, "late_at": late_at, "extra_rows": []}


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


if __name__ == "__main__":
    unittest.main()
