"""Tests for homeroom.duolingo_week: reading the history rows, a kid's week (days that met the goal, carried lessons, time by subject,
words and chess changes), the email (subject, headline, text, and HTML), and the send schedule. Synthetic data only;
nothing touches the network.

    python -m unittest discover -s tests -p 'test_duolingo_week.py' -v
"""

import contextlib
import datetime
import io
import json
import logging
import pathlib
import shutil
import tempfile
import unittest
from zoneinfo import ZoneInfo

from homeroom import duolingo_week as dw
from homeroom import week
from homeroom.mail import PATH_GREEN, MailAttempted

TZ = ZoneInfo("America/Chicago")
SATURDAY = datetime.date(2026, 12, 19)  # its window is Sat Dec 12 through Fri Dec 18
WINDOW = week.window_dates(SATURDAY)
CFG = {"timezone": "America/Chicago", "required_lessons": 4, "from": "me@example.com", "to": ["a@example.com", "b@example.com"],
       "weekly": {"send_day": "Saturday", "send_at": "08:00"},
       "kids": [{"name": "Ann", "key": "ann", "language_course": "DUOLINGO_ES_EN"},
                {"name": "Ben", "key": "ben", "language_course": "DUOLINGO_JA_EN"},
                {"name": "Cy", "key": "cy", "language_course": "DUOLINGO_ES_EN"}]}


def at(day, hour=8, minute=0):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=TZ)


ES, JA, FR, CHESS = "DUOLINGO_ES_EN", "DUOLINGO_JA_EN", "DUOLINGO_FR_EN", "CHESS"
CATALOG = {ES: {"subject": "language", "title": "Spanish"}, JA: {"subject": "language", "title": "Japanese"},
           FR: {"subject": "language", "title": "French"}, CHESS: {"subject": "chess", "title": "Chess"}}


def row(kid, day, lessons, by_course=None, legacy=None, **extra):
    """One history row. `by_course` is minutes by course id; `legacy` is minutes by subject, as rows from before the
    split was per course have it. A row from before minutes were saved has neither."""
    out = {"date": f"2026-12-{day:02d}", "kid": kid, "new_lessons": lessons, "xp_by_course": {}, "xp_by_subject": {},
           "partial": False}
    if by_course is not None:
        out.update(minutes=sum(by_course.values()), minutes_by_course=by_course,
                   course_info={cid: CATALOG[cid] for cid in by_course if cid in CATALOG})
    if legacy is not None:
        out.update(minutes=sum(legacy.values()), minutes_by_subject=legacy)
    return {**out, **extra}


def history():
    ann = [row("ann", 11, 4, {ES: 20}, words_total=69, chess={"elo": 612, "wins": 30, "losses": 25, "draws": 1}),
           row("ann", 12, 4, {ES: 40, CHESS: 12}),
           row("ann", 13, 5, {ES: 30}),
           row("ann", 14, 4, {ES: 35, CHESS: 10, "other": 3}),
           row("ann", 15, 6, {ES: 25, FR: 4}),
           row("ann", 16, 4, {ES: 45, CHESS: 20}, words_total=None),
           row("ann", 17, 4, {ES: 30}),
           row("ann", 18, 7, {ES: 20, CHESS: 5}, words_total=81,
               chess={"elo": 655, "wins": 38, "losses": 30, "draws": 2})]
    ben = [row("ben", d, n, {JA: 20}) for d, n in ((12, 4), (13, 2), (14, 4), (16, 5), (17, 4), (18, 4))]  # no Tuesday
    cy = ([row("cy", 12, 4), row("cy", 13, 3), row("cy", 14, 4, legacy={"language": 15})]  # before minutes, and before per course
          + [row("cy", d, 4, {ES: 15}) for d in range(15, 19)])
    return ann + ben + cy


def rows_by_kid(lines):
    out = {}
    for r in lines:
        out.setdefault(r["kid"], {})[r["date"]] = r
    return out


def email():
    return dw.build_email(CFG, rows_by_kid(history()), WINDOW)


def section(text, name):
    """The lines of one kid's section of the plain text."""
    lines = text.splitlines()
    start = lines.index(name.upper())
    end = next((i for i in range(start + 1, len(lines)) if lines[i] and not lines[i].startswith(" ")), len(lines))
    return [line for line in lines[start:end] if line]


class LoadRowsTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def test_a_later_line_wins_and_bad_lines_and_dates_outside_the_window_are_skipped(self):
        path = self.dir / "history.jsonl"
        path.write_text("\n".join([
            json.dumps(row("ann", 18, 1)), "{not json", "", "[1, 2]", json.dumps(row("ann", 18, 7)),
            json.dumps(row("ann", 4, 9)),  # a week and a day before the window
            json.dumps(row("ann", 11, 3)),  # the day before the window: kept, for words and chess
            json.dumps({"kid": "ann"}), json.dumps(row("ben", 19, 9))]) + "\n")
        rows = dw.load_rows(path, WINDOW)
        self.assertEqual(sorted(rows["ann"]), ["2026-12-11", "2026-12-18"])
        self.assertEqual(rows["ann"]["2026-12-18"]["new_lessons"], 7)
        self.assertNotIn("ben", rows)
        self.assertEqual(dw.load_rows(self.dir / "missing.jsonl", WINDOW), {})


class KidWeekTest(unittest.TestCase):
    def week_of(self, key):
        kid = next(k for k in CFG["kids"] if k["key"] == key)
        return dw.kid_week(kid, rows_by_kid(history()).get(key, {}), WINDOW, 4)

    def test_the_totals_cover_only_the_days_that_have_data(self):
        ann, ben, cy = self.week_of("ann"), self.week_of("ben"), self.week_of("cy")
        self.assertEqual((ann["goal_days"], ann["known_days"], ann["lessons"], ann["minutes"]), (7, 7, 34, 279))
        self.assertEqual(ann["subjects"], {"language": 225, "language:French": 4, "chess": 47, "other": 3})
        self.assertEqual((ben["goal_days"], ben["known_days"], ben["lessons"], ben["minutes"]), (5, 6, 23, 120))
        self.assertEqual((cy["goal_days"], cy["known_days"], cy["lessons"], cy["minutes"]), (6, 7, 27, 75))
        tuesday = ben["days"][3]
        self.assertEqual((tuesday["date"], tuesday["known"], tuesday["lessons"], tuesday["minutes"]),
                         (datetime.date(2026, 12, 15), False, None, None))
        self.assertEqual((cy["days"][0]["known"], cy["days"][0]["lessons"], cy["days"][0]["minutes"]), (True, 4, None))

    def test_words_and_chess_change_from_the_newest_value_before_the_week_to_the_newest_in_it(self):
        ann = self.week_of("ann")
        self.assertEqual((ann["words_end"], ann["words_new"]), (81, 12))
        self.assertEqual(ann["games"], {"wins": 8, "losses": 5, "draws": 1})
        self.assertEqual((ann["elo_start"], ann["elo_end"]), (612, 655))
        ben = self.week_of("ben")
        self.assertEqual((ben["words_end"], ben["words_new"], ben["games"], ben["elo_end"]), (None, None, None, None))

    def test_a_week_with_no_earlier_value_shows_the_end_alone_and_a_record_that_went_down_shows_no_games(self):
        rows = rows_by_kid(history())["ann"]
        rows.pop("2026-12-11")
        ann = dw.kid_week(CFG["kids"][0], rows, WINDOW, 4)
        self.assertEqual((ann["words_end"], ann["words_new"], ann["games"], ann["elo_start"], ann["elo_end"]),
                         (81, None, None, None, 655))
        self.assertEqual((dw.extra_lines(ann)), [("Words learned", "81 total"), ("Chess rating", "655")])
        rows["2026-12-11"] = row("ann", 11, 4, words_total=90, chess={"elo": 700, "wins": 40, "losses": 20, "draws": 2})
        ann = dw.kid_week(CFG["kids"][0], rows, WINDOW, 4)
        self.assertEqual((ann["words_new"], ann["games"]), (0, {"wins": 0, "losses": 10, "draws": 0}))
        self.assertEqual(dw.games_text(ann), "10: 0 wins, 10 losses, 0 draws")
        self.assertEqual(dw.games_text(dict(ann, games={"wins": 1, "losses": 1, "draws": 1})), "3: 1 win, 1 loss, 1 draw")
        self.assertEqual(dw.games_text(dict(ann, games={"wins": 0, "losses": 0, "draws": 0})), "none")


class CarryWeekTest(unittest.TestCase):
    CFG = dict(CFG, carry_over={"max": 4, "since": "2026-12-01"})

    def test_goal_days_count_lessons_carried_in_from_before_the_week(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "history.jsonl"
            # 7 on Dec 2, before the seven days kept ahead of the week (it starts Dec 12), then no row until the week
            lines = [row("ann", 2, 7), row("ann", 12, 1), row("ann", 13, 8), row("ann", 14, 0), row("ann", 15, 3)]
            path.write_text("".join(json.dumps(r) + "\n" for r in lines))
            rows = dw.load_rows(path, WINDOW, self.CFG["carry_over"])
        ann = dw.kid_week(CFG["kids"][0], rows["ann"], WINDOW, 4, self.CFG["carry_over"])
        self.assertEqual([(d["carried"], d["met"]) for d in ann["days"][:4]], [(3, True), (0, True), (4, True), (0, False)])
        self.assertEqual((ann["goal_days"], ann["known_days"], ann["lessons"]), (3, 4, 12))
        _, text, html_ = dw.build_email(self.CFG, rows, WINDOW)
        self.assertIn("    Sat  1, plus 3 carried over", section(text, "Ann"))
        self.assertIn("    Sun  8", section(text, "Ann"))
        self.assertEqual(html_.count(f"border:2px solid {PATH_GREEN}"), 3 + 4)


class EmailTest(unittest.TestCase):
    def test_subject_and_headline(self):
        subject, text, _ = email()
        self.assertEqual(subject, "Duolingo week of Dec 12–18: Ann 7/7, Ben 5/6, Cy 6/7")
        self.assertEqual(text.splitlines()[0], "Ann met the lesson goal 7 of 7 days, Ben 5 of 6, and Cy 6 of 7.")

    def test_the_headline_for_a_perfect_week_an_empty_one_and_a_kid_with_no_rows(self):
        perfect = {k: {f"2026-12-{d}": row(k, d, 4, {"language": 10}) for d in range(12, 19)} for k in ("ann", "ben", "cy")}
        subject, text, _ = dw.build_email(CFG, perfect, WINDOW)
        self.assertEqual(text.splitlines()[0], "Everyone met the lesson goal every day.")
        empty = dw.build_email(CFG, {}, WINDOW)
        self.assertEqual((empty[0], empty[1].splitlines()[0]), ("Duolingo week of Dec 12–18: no data", "No Duolingo data this week."))
        self.assertIn("Ann, Spanish: no data", empty[1])
        partly = dw.build_email(CFG, {"ann": perfect["ann"], "ben": perfect["ben"]}, WINDOW)
        self.assertEqual(partly[0], "Duolingo week of Dec 12–18: Ann 7/7, Ben 7/7, Cy no data")
        self.assertEqual(partly[1].splitlines()[0], "Ann met the lesson goal 7 of 7 days and Ben 7 of 7. No data for Cy.")

    def test_the_summary_lines_and_each_kids_sections_in_the_plain_text(self):
        _, text, _ = email()
        self.assertIn("\nWEEK OF DEC 12–18\n", text)
        self.assertIn("Ann, Spanish: goal 7 of 7 days, 34 lessons, 4 h 39 min", text)
        self.assertIn("Cy, Spanish: goal 6 of 7 days, 27 lessons, 1 h 15 min", text)
        ann = section(text, "Ann")
        self.assertEqual(ann[:5], ["ANN", "  Lessons", "    Sat  4", "    Sun  5", "    Mon  4"])
        self.assertIn("    Sat  52 min", ann)
        self.assertIn("    Sat  Spanish 40 min, Chess 12 min", ann)
        self.assertIn("    Mon  Spanish 35 min, Chess 10 min, Other 3 min", ann)
        self.assertIn("    Spanish  3 h 45 min", ann)
        self.assertIn("    French  4 min", ann)  # another language course is named by its own title, after the main one
        self.assertIn("    Tue  Spanish 25 min, French 4 min", ann)
        self.assertEqual(ann[ann.index("  Subjects this week") + 1:ann.index("  Day by day")],
                         ["    Spanish  3 h 45 min", "    French  4 min", "    Chess  47 min", "    Other  3 min"])
        self.assertIn("    Other  3 min", ann)
        self.assertEqual(ann[-3:], ["  Words learned: 12 new, 81 total", "  Chess games: 14: 8 wins, 5 losses, 1 draw",
                                    "  Chess rating: 612 to 655"])
        self.assertEqual([line for line in ann if line.startswith("  ") and not line.startswith("    ")][:4],
                         ["  Lessons", "  Time", "  Subjects this week", "  Day by day"])

    def test_a_day_with_no_row_says_so_everywhere_and_a_kid_with_no_chess_has_no_chess_lines(self):
        _, text, _ = email()
        ben = section(text, "Ben")
        self.assertEqual(ben.count("    Tue  No data"), 3)  # lessons, time, and day by day
        self.assertEqual([line for line in ben if "Chess" in line or "Words" in line], [])
        self.assertIn("    Wed  Japanese 20 min", ben)

    def test_days_from_before_minutes_were_saved_still_show_their_lessons(self):
        cy = section(email()[1], "Cy")
        self.assertEqual(cy[:4], ["CY", "  Lessons", "    Sat  4", "    Sun  3"])
        time = cy[cy.index("  Time") + 1:cy.index("  Time") + 3]
        self.assertEqual(time, ["    Sat  No data", "    Sun  No data"])
        self.assertIn("    Mon  15 min", cy)
        self.assertIn("    Sat  No data", cy[cy.index("  Day by day"):])

    def test_a_quiet_day_reads_no_duolingo_and_one_subject_is_still_named(self):
        rows = {"ann": {"2026-12-12": row("ann", 12, 0, {})}}
        text = dw.build_email(CFG, rows, WINDOW)[1]
        self.assertIn("    Sat  No Duolingo", section(text, "Ann"))
        self.assertNotIn("Subjects this week", "\n".join(section(text, "Ann")))

    def test_the_html_follows_the_email_constraints_and_leads_with_the_headline_once(self):
        subject, text, html_ = email()
        for banned in ("<style", "<link", "<img", "@font-face", "background:#fff", "background:white"):
            self.assertNotIn(banned, html_)
        self.assertIn("max-width:560px", html_)
        body = html_.split("<body", 1)[1].split(">", 1)[0]
        self.assertNotIn("background", body)
        self.assertEqual(html_.count(text.splitlines()[0]), 1)

    def test_the_html_lists_the_same_sections_in_the_same_order_as_the_text(self):
        _, text, html_ = email()
        ann_html = html_[html_.index(">Ann</td>", html_.index("Time</td>")):html_.index(">Ben</td>", html_.index("Time</td>"))]
        order = [">Lessons<", ">Time<", ">Subjects this week<", ">Day by day<", ">Words and chess<"]
        positions = [ann_html.index(heading) for heading in order]
        self.assertEqual(positions, sorted(positions))
        for fragment in (">Spanish<", ">3 h 45 min<", ">Other<", ">Words learned<", ">12 new, 81 total<",
                         ">14: 8 wins, 5 losses, 1 draw<", ">612 to 655<"):
            self.assertIn(fragment, ann_html)
        ben_html = html_[html_.index(">Ben</td>", html_.index("Time</td>")):html_.index(">Cy</td>", html_.index("Time</td>"))]
        self.assertNotIn("Words and chess", ben_html)
        self.assertEqual(ben_html.count(">No data<"), 3)

    def test_the_html_shows_a_pip_per_required_lesson_and_a_bar_for_each_timed_day(self):
        html_ = email()[2]
        self.assertEqual(html_.count("border-radius:7px"), 4 * 20)  # a track for each of the 20 days with a row
        self.assertEqual(html_.count(f"background:{PATH_GREEN};border"), 28 + 22 + 27)  # a pip per lesson, up to the goal
        self.assertEqual(html_.count(f"background-color:{PATH_GREEN}"), 7 + 6 + 5)  # a bar for each day with minutes

    def test_names_and_titles_are_escaped_in_the_html(self):
        cfg = dict(CFG, kids=[{"name": 'A<i>&"n', "key": "ann", "language_course": "X<b>"}])
        html_ = dw.build_email(cfg, {"ann": {"2026-12-12": row("ann", 12, 4, {ES: 10})}}, WINDOW)[2]
        self.assertNotIn("A<i>", html_)
        self.assertIn("A&lt;i&gt;&amp;&quot;n", html_)
        self.assertIn("X&lt;b&gt;", html_)


class TickTest(unittest.TestCase):
    class Svc:
        def __init__(self):
            self.sent = []

        def send(self, subject, text, html_body):
            self.sent.append((subject, text))

    def setUp(self):
        logging.disable(logging.CRITICAL)  # the job's log lines would land on the test run's stderr
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.state, self.history, self.preview = self.dir / "state.json", self.dir / "history.jsonl", self.dir / "week.html"
        self.history.write_text("".join(json.dumps(r) + "\n" for r in history()))
        self.svc = self.Svc()

    def tick(self, now, cfg=CFG, **kwargs):
        return dw.tick(cfg, self.state, self.history, now, self.svc, preview=self.preview, **kwargs)

    def weekly(self):
        return json.loads(self.state.read_text())["weekly"]

    def test_the_first_run_after_an_upgrade_notes_the_time_and_the_next_send_time_sends_once(self):
        self.assertIsNone(self.tick(at(18, 12, 0)))
        self.assertEqual(self.weekly()["since"], at(18, 12, 0).isoformat())
        self.assertIsNone(self.tick(at(19, 7, 55)))
        self.assertIsNotNone(self.tick(at(19, 8, 0)))
        self.assertIsNone(self.tick(at(19, 8, 5)))
        self.assertEqual(len(self.svc.sent), 1)
        self.assertEqual(self.svc.sent[0][0], "Duolingo week of Dec 12–18: Ann 7/7, Ben 5/6, Cy 6/7")
        self.assertEqual(self.weekly()["weeks"]["2026-12-19"]["sent_at"], at(19, 8, 0).isoformat())

    def test_a_week_whose_send_time_passed_before_the_first_run_is_never_sent(self):
        self.assertIsNone(self.tick(at(19, 9, 0)))
        self.assertIsNone(self.tick(at(20, 12, 0)))
        self.assertEqual(self.svc.sent, [])
        self.assertIsNotNone(self.tick(at(26, 8, 0)))
        self.assertEqual(len(self.svc.sent), 1)
        self.assertIn("Dec 19–25", self.svc.sent[0][0])

    def test_a_week_missed_on_saturday_goes_out_on_sunday_and_not_after_the_catch_up_window(self):
        self.tick(at(18, 12, 0))
        self.assertIsNotNone(self.tick(at(20, 10, 0)))
        self.assertEqual(len(self.svc.sent), 1)
        self.state.unlink()
        self.tick(at(18, 12, 0))
        self.assertIsNone(self.tick(at(22, 12, 0)))  # more than three days after the send time
        self.assertEqual(len(self.svc.sent), 1)

    def test_a_failure_after_sendmail_counts_as_sent_and_is_not_retried(self):
        self.tick(at(18, 12, 0))
        self.svc.send = lambda *args: (_ for _ in ()).throw(MailAttempted("SMTPServerDisconnected: gone"))
        with self.assertRaises(MailAttempted):
            self.tick(at(19, 8, 0))
        self.assertTrue(self.weekly()["weeks"]["2026-12-19"]["sent_at"])
        self.assertIsNone(self.tick(at(19, 9, 30)))

    def test_a_send_that_failed_early_waits_an_hour_and_tries_again(self):
        self.tick(at(18, 12, 0))
        calls = []

        def send(subject, text, html_body):
            calls.append(subject)
            if len(calls) == 1:
                raise RuntimeError("couldn't connect")

        self.svc.send = send
        with self.assertRaises(RuntimeError):
            self.tick(at(19, 8, 0))
        week_state = self.weekly()["weeks"]["2026-12-19"]
        self.assertEqual((week_state["attempt_at"], "sent_at" in week_state), (at(19, 8, 0).isoformat(), False))
        self.assertIsNone(self.tick(at(19, 8, 30)))
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(self.tick(at(19, 9, 5)))
        self.assertEqual(len(calls), 2)
        self.assertIn("sent_at", self.weekly()["weeks"]["2026-12-19"])

    def test_dry_run_writes_the_preview_and_sends_and_saves_nothing(self):
        self.tick(at(18, 12, 0))
        before = self.state.read_text()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            text = self.tick(at(22, 9, 0), dry_run=True)
        self.assertEqual((self.svc.sent, self.state.read_text()), ([], before))
        self.assertTrue(self.preview.read_text().startswith("<!doctype html>"))
        self.assertIn("Subject: Duolingo week of Dec 12–18", out.getvalue())
        self.assertIn("To: a@example.com, b@example.com", out.getvalue())
        self.assertIn(text, out.getvalue())
        self.assertIn(f"HTML preview: {self.preview}", out.getvalue())

    def test_dry_run_with_no_state_file_creates_none(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.tick(at(22, 9, 0), dry_run=True)
        self.assertFalse(self.state.exists())

    def test_now_sends_the_latest_saturdays_week_without_recording_it(self):
        self.tick(at(18, 12, 0))
        self.assertIsNotNone(self.tick(at(23, 15, 0), force=True))
        self.assertIsNotNone(self.tick(at(23, 15, 5), force=True))
        self.assertEqual(len(self.svc.sent), 2)
        self.assertNotIn("weeks", self.weekly())

    def test_without_a_weekly_block_nothing_runs_and_a_manual_run_says_why(self):
        cfg = {k: v for k, v in CFG.items() if k != "weekly"}
        self.assertIsNone(self.tick(at(19, 8, 0), cfg=cfg))
        self.assertFalse(self.state.exists())
        for kwargs in ({"force": True}, {"dry_run": True}):
            with self.assertRaises(SystemExit) as caught:
                self.tick(at(19, 8, 0), cfg=cfg, **kwargs)
            self.assertIn("no 'weekly' block", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
