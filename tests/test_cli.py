"""Tests for the `homeroom` command line and the import rules: how each subcommand's flags reach its run function,
and that importing the xbox or weekly Duolingo module never loads Playwright. Nothing launches a job, a browser, or touches the network.

    python -m unittest discover -s tests -p 'test_cli.py' -v
"""

import subprocess
import sys
import unittest
from unittest import mock

from homeroom import cli


class DispatchTest(unittest.TestCase):
    def dispatch(self, argv):
        with mock.patch("homeroom.duolingo.run", return_value=0) as duolingo, \
                mock.patch("homeroom.xbox.run", return_value=0) as xbox:
            code = cli.main(argv)
        self.assertEqual(code, 0)
        return duolingo, xbox

    def test_duolingo_flags_reach_its_run_and_never_start_xbox(self):
        for argv, command, kwargs in ((["duolingo"], None, dict(dry_run=False, now=False)),
                                      (["duolingo", "--dry-run"], None, dict(dry_run=True, now=False)),
                                      (["duolingo", "--now"], None, dict(dry_run=False, now=True)),
                                      (["duolingo", "--dry-run", "--now"], None, dict(dry_run=True, now=True)),
                                      (["duolingo", "week", "--dry-run"], "week", dict(dry_run=True, now=False)),
                                      (["duolingo", "week", "--now"], "week", dict(dry_run=False, now=True)),
                                      (["duolingo", "lessons"], "lessons", dict(dry_run=False, now=False))):
            duolingo, xbox = self.dispatch(argv)
            duolingo.assert_called_once_with(command, **kwargs)
            xbox.assert_not_called()

    def test_xbox_flags_and_actions_reach_its_run_and_never_start_duolingo(self):
        for argv, command, kwargs in ((["xbox"], None, dict(dry_run=False, now=False)),
                                      (["xbox", "--dry-run"], None, dict(dry_run=True, now=False)),
                                      (["xbox", "--now"], None, dict(dry_run=False, now=True)),
                                      (["xbox", "login"], "login", dict(dry_run=False, now=False)),
                                      (["xbox", "export-session"], "export-session", dict(dry_run=False, now=False)),
                                      (["xbox", "fetch"], "fetch", dict(dry_run=False, now=False)),
                                      (["xbox", "fetch", "--dry-run"], "fetch", dict(dry_run=True, now=False))):
            duolingo, xbox = self.dispatch(argv)
            xbox.assert_called_once_with(command, **kwargs)
            duolingo.assert_not_called()

    def test_the_panel_gets_the_verb_lookout_appends_and_runs_no_job(self):
        for argv, verb in ((["duolingo", "panel", "status"], "status"), (["duolingo", "panel", "on", "--all"], "on"),
                           (["duolingo", "panel", "off", "ann"], "off"), (["duolingo", "panel"], None)):
            with mock.patch("homeroom.duolingo_panel.run", return_value=0) as panel:
                duolingo, xbox = self.dispatch(argv)
            panel.assert_called_once_with(verb)
            duolingo.assert_not_called()
            xbox.assert_not_called()

    def test_an_unknown_job_or_action_is_a_usage_error(self):
        for argv in ([], ["kids"], ["xbox", "logout"], ["duolingo", "login"], ["duolingo", "week"],
                     ["duolingo", "lessons", "status"], ["duolingo", "--all"]):
            with self.assertRaises(SystemExit) as caught, mock.patch("sys.stderr"):
                cli.main(argv)
            self.assertEqual(caught.exception.code, 2)


class ImportTest(unittest.TestCase):
    def imports_without_playwright(self, module):
        code = f"import sys, {module}; sys.exit('playwright' in sys.modules)"
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_importing_the_xbox_module_does_not_load_playwright(self):
        self.imports_without_playwright("homeroom.xbox")

    def test_importing_the_weekly_duolingo_module_does_not_load_playwright(self):
        self.imports_without_playwright("homeroom.duolingo_week")


if __name__ == "__main__":
    unittest.main()
