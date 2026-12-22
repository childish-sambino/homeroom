"""Tests for homeroom.history: what each day carries into the next, and reading it from data/history.jsonl. Synthetic
data only.

    python -m unittest discover -s tests -p 'test_history.py' -v
"""

import datetime
import json
import logging
import pathlib
import shutil
import tempfile
import unittest

from homeroom import history

CARRY = {"max": 4, "since": "2026-12-14"}


def day(n):
    return datetime.date(2026, 12, n)


def rows(*entries):
    """{date: row} from (day of December, lessons) or (day, lessons, partial)."""
    return {day(e[0]).isoformat(): {"new_lessons": e[1], "partial": e[2] if len(e) > 2 else False} for e in entries}


def into(n, *entries, carry_over=CARRY):
    return history.carried_into(rows(*entries), day(n), 4, carry_over)


class CarryTest(unittest.TestCase):
    def test_extras_count_toward_the_next_day_and_what_is_left_of_them_goes_on(self):
        days = [(14, 7), (15, 2)]
        self.assertEqual([into(n, *days) for n in (14, 15, 16)], [0, 3, 1])
        self.assertEqual(history.still_needed(0, into(16, *days), 4), 3)

    def test_no_more_than_the_cap_carries_and_a_shortfall_is_never_owed(self):
        self.assertEqual(into(15, (14, 30)), 4)
        self.assertEqual(into(16, (14, 0), (15, 6)), 2)  # the empty Monday costs Tuesday nothing
        self.assertEqual(into(16, (14, 6), (15, 0)), 0)

    def test_a_carry_of_the_whole_goal_is_a_free_day_that_leaves_nothing_behind(self):
        self.assertEqual(history.still_needed(0, into(15, (14, 8)), 4), 0)
        self.assertEqual(into(16, (14, 8), (15, 0)), 0)
        self.assertEqual(into(16, (14, 8), (15, 3)), 3)  # lessons done on a free day carry, up to the cap

    def test_a_day_with_no_row_leaves_the_carry_alone(self):
        self.assertEqual(into(19, (14, 7)), 3)

    def test_a_partial_day_can_raise_the_carry_but_never_lower_it(self):
        self.assertEqual(into(16, (14, 7), (15, 0, True)), 3)
        self.assertEqual(into(16, (14, 5), (15, 7, True)), 4)

    def test_only_the_extras_from_since_on_count(self):
        self.assertEqual(into(15, (13, 9)), 0)
        self.assertEqual(into(16, (13, 9), (14, 5), (15, 3)), 0)

    def test_without_a_carry_over_block_nothing_carries(self):
        self.assertEqual(into(15, (14, 9), carry_over=None), 0)


class CarriedByKidTest(unittest.TestCase):
    CFG = {"required_lessons": 4, "carry_over": CARRY, "kids": [{"key": "ann"}, {"key": "ben"}]}

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = self.dir / "history.jsonl"

    def line(self, n, lessons, kid="ann"):
        return json.dumps({"date": day(n).isoformat(), "kid": kid, "new_lessons": lessons, "partial": False})

    def test_the_days_before_the_asked_one_are_read_with_the_later_line_winning_and_bad_lines_skipped(self):
        self.path.write_text("\n".join([self.line(14, 12), "{half a line", self.line(14, 6), self.line(15, 9)]) + "\n")
        self.assertEqual(history.carried_by_kid(self.path, self.CFG, day(15)), {"ann": 2, "ben": 0})

    def test_a_carry_from_weeks_back_holds_over_the_days_without_a_row(self):
        self.path.write_text(self.line(14, 7) + "\n")
        self.assertEqual(history.carried_by_kid(self.path, self.CFG, datetime.date(2027, 1, 20))["ann"], 3)

    def test_no_history_file_and_no_block_carry_nothing(self):
        self.assertEqual(history.carried_by_kid(self.path, self.CFG, day(15)), {"ann": 0, "ben": 0})
        self.path.write_text(self.line(14, 9) + "\n")
        plain = {k: v for k, v in self.CFG.items() if k != "carry_over"}
        self.assertEqual(history.carried_by_kid(self.path, plain, day(15)), {"ann": 0, "ben": 0})


if __name__ == "__main__":
    unittest.main()
