"""The "Duolingo today" card on lookout's Jobs page: a read-only panel command (lookout's README has the protocol).

`homeroom duolingo panel status` prints one item per kid, built from today's baseline in data/state.json and a live
read of the kid's course: new language lessons toward the day's goal, minutes split by subject as the daily email
shows them, the streak, and whether the evening follow-up push went out. It saves nothing in state.json. The live read
is one large request per kid, so the answer is kept in data/panel-cache.json for 2 minutes and the page's refreshes
within that time cost no network. The reads run side by side and stop waiting after DEADLINE seconds (lookout gives a
status 60), and a kid that didn't answer shows as an error line while the others still show.

The page draws a switch on every item; this panel has nothing to switch, so on, off, and cancel fail with a message.

Usage:
    .venv/bin/python -I -m homeroom duolingo panel status
"""

import copy
import datetime
import json
import sys
import threading
import time
from zoneinfo import ZoneInfo

from lookout import joblog, jsonfile

from homeroom import duolingo as kd
from homeroom.paths import PANEL_CACHE, STATE
from homeroom.retry import KidError

log = joblog.get(__name__)

CACHE_FOR = datetime.timedelta(minutes=2)
DEADLINE = 40  # seconds to wait for the kids' reads, under lookout's 60 for a status
READ_ONLY = "Duolingo today only reports progress; there is nothing to switch."


def read_kid(kid, svc, today, out):
    """Put (the kid's snapshot, the day's summary or None) or a KidError in out[kid key]. The summary fails alone:
    the lessons still show without the minutes."""
    key = kid["key"]
    try:
        current = svc.snapshot(kid)
    except KidError as err:
        log.warning(f"{key}: {err}")
        out[key] = err
        return
    except Exception as err:  # an odd answer shape must not lose the other kids
        log.warning(f"{key}: {type(err).__name__}: {err}")
        out[key] = KidError(f"{type(err).__name__}: {err}")
        return
    try:
        summary = svc.day_summary(kid, today)
    except Exception as err:
        log.warning(f"{key}: minutes: {err}")
        summary = None
    out[key] = (current, summary)


def read_all(kids, svc, today, deadline=DEADLINE):
    """{kid key: (snapshot, summary) or a KidError} for these kids, each read in its own thread. A kid still reading at
    the deadline gets a KidError, and its thread is left to die with the process."""
    out = {}
    threads = [threading.Thread(target=read_kid, args=(kid, svc, today, out), daemon=True) for kid in kids]
    for thread in threads:
        thread.start()
    end = time.monotonic() + deadline
    for thread in threads:
        thread.join(max(0, end - time.monotonic()))
    return {kid["key"]: out.get(kid["key"]) or KidError(f"no answer in {deadline} seconds") for kid in kids}


def push_note(cfg, state, key, now):
    """Whether the evening push went out, for a kid the afternoon email showed short; None for any other kid, or
    when follow-ups are off."""
    follow = state.get("follow_up") or {}
    entry = (follow.get("kids") or {}).get(key) if follow.get("date") == now.date().isoformat() else None
    if not cfg.get("follow_up_until") or entry is None:
        return None
    if entry.get("pushed"):
        return "evening push sent"
    return "evening push pending" if kd.follow_ups_open(cfg, state, now) else "no evening push"


def kid_item(kid, base, measure, read, cfg, state, now):
    """One kid as a panel item. `read` is the kid's (snapshot, summary) or KidError, None without a baseline."""
    tz, today, required = now.tzinfo, now.date().isoformat(), cfg["required_lessons"]
    error = read if isinstance(read, KidError) else None
    current, summary = (None, None) if read is None or error else read
    if current is not None:
        current = dict(current, at=now.isoformat())
        m = copy.deepcopy(measure) if measure is not None else kd.new_measure(base, today, tz)
        if summary is not None:
            kd.advance(m, current["courses"], summary["seconds"])
        r = kd.kid_result(kid, base, current, summary, tz, today, measured=m if summary is not None else None)
    else:
        r = kd.kid_result(kid, base, None, None, tz, today)
    r["error"] = error
    item = {"id": kid["key"], "title": kid["name"], "on": False, "busy": None}
    if r["lessons"] is None:
        item["problem"] = kd.unknown_reason(r)
        return item
    bits = [f"{r['lessons']} of {kd.lessons_phrase(required, r['title'])}, {kd.state_word(r, required).lower()}"]
    if r["late_at"]:
        bits.append(f"lessons before {r['late_at']} weren’t seen")
    if r["minutes"] is not None:
        bits.append(kd.minutes_line(r["minutes"], r["parts"], r["title"]))
    if r["streak"] is not None:
        bits.append(f"streak {r['streak']}")
    note = push_note(cfg, state, kid["key"], now)
    if note:
        bits.append(note)
    item.update(on=kd.kid_state(r, required) == "done", state=" · ".join(bits))
    return item


def message(text):
    return {"items": [{"id": "today", "title": "Duolingo today", "on": False, "busy": None, "state": text}]}


def status(cfg, state, now, svc, cache=PANEL_CACHE, deadline=DEADLINE):
    """The panel's status for `now`: the cache when it's under 2 minutes old, else a fresh read."""
    today = now.date().isoformat()
    baseline = state.get("baseline")
    if not baseline or baseline.get("date") != today:
        return message("No baseline for today yet; the job takes one after midnight.")
    try:
        cached = jsonfile.load(cache)
    except (ValueError, OSError):
        cached = None
    if isinstance(cached, dict) and cached.get("date") == today and isinstance(cached.get("at"), str):
        age = now - datetime.datetime.fromisoformat(cached["at"])
        if datetime.timedelta(0) <= age < CACHE_FOR:
            return {"items": cached["items"]}
    kids = [kid for kid in cfg["kids"] if kid["key"] in baseline["kids"]]
    reads = read_all(kids, svc, today, deadline)
    measures = baseline.get("measure") or {}
    items = [kid_item(kid, baseline["kids"].get(kid["key"]), measures.get(kid["key"]), reads.get(kid["key"]), cfg,
                      state, now) for kid in cfg["kids"]]
    try:
        jsonfile.save(cache, {"date": today, "at": now.isoformat(), "items": items}, indent=None, sort_keys=False)
    except OSError as err:
        log.warning(f"couldn't save {cache}: {err}")
    return {"items": items}


def run(verb, *, now=None, svc=None):
    """`homeroom duolingo panel VERB`. Returns the exit code; the status JSON goes to stdout."""
    if verb != "status":
        print(f"error: {READ_ONLY}" if verb in ("on", "off", "cancel") else
              "error: usage: homeroom duolingo panel status", file=sys.stderr)
        return 1
    cfg = kd.load_config()
    try:
        state = jsonfile.load(STATE, {})
    except ValueError as err:
        sys.exit(f"{STATE} isn't valid JSON ({err})")
    now = now or datetime.datetime.now(ZoneInfo(cfg["timezone"]))
    print(json.dumps(status(cfg, state, now, svc or kd.Duolingo(cfg))))
    return 0
