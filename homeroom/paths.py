"""Where homeroom keeps its files. Everything private lives in one data folder, `<repo>/data`, and none of it is
committed. HOMEROOM_DATA and HOMEROOM_XBOX_PROFILE redirect manual runs only: launchd doesn't pass them to the jobs,
and jobs.toml fixes the log paths in `<repo>/data`."""

import os
from pathlib import Path

from lookout import manifest

ROOT = Path(__file__).resolve().parent.parent  # the checkout; jobs.toml sits here, so run from an editable install
DATA = Path(os.environ.get("HOMEROOM_DATA") or ROOT / "data")

CONFIG = DATA / "config.json"
STATE = DATA / "state.json"
HISTORY = DATA / "history.jsonl"
DASHBOARD_CACHE = DATA / "dashboard-cache.json"
XBOX_STATE = DATA / "xbox-state.json"
WEEKS = DATA / "xbox"  # one <saturday>.json of each sent week's minutes, and of the week under way (`partial`)
PROFILE = Path(os.environ.get("HOMEROOM_XBOX_PROFILE") or DATA / "xbox/chrome-profile")
PREVIEW = ROOT / "tmp/email-preview/xbox-weekly.html"
WEEK_PREVIEW = ROOT / "tmp/email-preview/duolingo-weekly.html"

DUOLINGO_JOB = manifest.job(ROOT, "duolingo")
DUOLINGO_LOG = DUOLINGO_JOB.agent("duolingo").log
XBOX_JOB = manifest.job(ROOT, "xbox")
XBOX_LOG = XBOX_JOB.agent("xbox").log
