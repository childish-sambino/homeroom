---
name: homeroom
description: Run and maintain homeroom, which reports whether the kids did their Duolingo (a dashboard, phone pushes, and optional daily and weekly emails, with extra lessons carrying over) and how much Xbox they played. Use when asked whether the kids did their Duolingo today, how many lessons a kid did and which ones counted, how many carried over, to preview or resend any of the emails or turn them off, to refresh an expired Duolingo token or Microsoft sign-in, to change the config (recipients, send time, lesson goal, kids), to read the daily history in history.jsonl, or the family dashboard (what it shows, why a kid reads Can't count or Not counted today, a fix note, restarting it), or to troubleshoot a missing or failing email from the logs.
---

# Homeroom

Run every command from the homeroom checkout, with its venv: `.venv/bin/homeroom ...` (or `.venv/bin/python -I -m homeroom ...`, which is what the launchd agents run). Everything private lives in `data/` in the checkout. `HOMEROOM_DATA` can point a manual run at a copy of it, but the launchd jobs never see that variable and always use `<repo>/data`. Never print tokens or the config's addresses into a chat or a commit.

## Commands

```sh
.venv/bin/homeroom duolingo --dry-run   # fetch and print the subject and plain text now; sends nothing, saves no state
.venv/bin/homeroom duolingo --now       # send now; doesn't use up the scheduled send
.venv/bin/homeroom duolingo lessons     # today's counted lessons per kid, level by level; sends and saves nothing
.venv/bin/homeroom duolingo week --dry-run   # the weekly Duolingo email; also writes tmp/email-preview/duolingo-weekly.html
.venv/bin/homeroom duolingo week --now  # send the latest Saturday's week now
.venv/bin/homeroom xbox --dry-run       # also writes tmp/email-preview/xbox-weekly.html
.venv/bin/homeroom xbox --now           # send the latest Saturday's week now
.venv/bin/homeroom xbox fetch           # each kid's minutes per day and game, as JSON
.venv/bin/homeroom xbox login           # sign in to Microsoft in a browser window (needs the user at the keyboard)
.venv/bin/homeroom dashboard           # serve the family dashboard on http://localhost:8768/ (the dashboard job runs this)
```

Use `--dry-run` first. `--now` sends a real email to the parents, so ask before running it.

## Where things are

| File in data/ | What |
| --- | --- |
| `config.json` | timezone, lesson goal, `send_at` (the daily email; absent means none), `carry_over` (`max` and `since`; absent means extras don't carry), sender, recipients, `fixer`, the kids (`name`, `key`, `language_course`, optional `xbox_name`), `measure_hours` (when runs read the kids' courses to split minutes), `follow_up_until` (when the finish push stops; absent means none), and the `weekly` (`send_day`, `send_at`) and `xbox` (`to`, `send_day`, `send_at`, optional `refresh_at`) blocks. `config.example.json` in the checkout shows the shape. |
| `state.json` | Today's baseline per kid (with each level's finished sessions and state), `baseline.measure` (the day's running minutes split per kid), `follow_up` (today's finish pushes: per kid the lessons last counted, `pushed`, and `recount` while a count is owed, with `rose` when an XP rise is why), `signin_pushed` (the last day each kid's sign-in push went), `weekly` (`since` and which weeks went out), and whether today's email went (`sent`, or `mail_failed`). |
| `history.jsonl` | One row per kid per finished day: `date`, `kid`, `new_lessons`, `xp_by_course`, `xp_by_subject`, `partial` (the baseline came after 00:30, so the count is a lower bound), and from the day the split went in `levels` (the levels that moved: name, type, sessions, legendary), `minutes`, `minutes_by_course` (minutes by course id; `other` is time no XP explains) with `course_info` (each course's subject and title), `words_total` (null when unknown), and `chess` (`elo`, `wins`, `losses`, `draws`). A row from before those fields lacks them, and the weekly email shows "No data" for it. |
| `dashboard-cache.json` | The dashboard's last Duolingo answer (2 minutes) and each kid's last full read. Safe to delete. |
| `xbox-state.json`, `xbox/<saturday>.json` | Which Xbox weeks went out, which refresh slots are done today (`refresh`), when a run found the Microsoft sign-in expired, and each week's minutes per kid, day, and game. A week still under way (written by a refresh) has `partial: true` and `fetched_at`, and is named by the Saturday that emails it. |
| `xbox/chrome-profile/` | The saved Microsoft sign-in. |
| `duolingo.log`, `xbox.log`, `dashboard.log` | Job logs. `duolingo.log` and `xbox.log` move to `<log>.1` past about 1 MB; `dashboard.log` isn't rotated. |

To answer "did the kids do their Duolingo today", run `homeroom duolingo --dry-run` and read the status rows, or read yesterday and earlier from `history.jsonl`. A kid met the goal when the lessons carried into the day plus `new_lessons` reach `required_lessons`. Without `carry_over` nothing is carried. With it, `homeroom duolingo lessons`, the dashboard, and the dry run show what was carried in today; for a past day, the dashboard's grid and the weekly email already account for it, so don't judge it from `new_lessons` alone.

## Extra lessons

With `"carry_over": {"max": 4, "since": "YYYY-MM-DD"}`, what carries into the next day is `min(max, max(0, carried + lessons - required_lessons))`, counting from `since`. A shortfall is never owed, and a carry of the whole goal is a free day, done even when the count can't be read. It is worked out from `history.jsonl` each time (`homeroom/history.py`), so there is no balance to edit. A day with no row leaves the carry as it was, and a `partial` row can raise it but not lower it.

## Changing the config

Edit `data/config.json`. The jobs reread it every run, so there is nothing to restart. A new kid needs a Keychain token (below). `send_at` is local time in `timezone`, 24-hour, like `13:55`. To turn off the daily email, remove `send_at` (or set it to null); to turn off the weekly one, remove the `weekly` block. The pushes and the dashboard keep working. The `xbox` block's `refresh_at` is a list of such times (the example uses `["12:30", "16:00", "18:30"]`, after the kids' morning and afternoon play) at which the xbox job saves this week's Xbox play so far for the dashboard; leave it out for no refreshes. A time that has passed makes the next 15-minute run fetch once (two missed slots are still one fetch), a failing one retries at most hourly, and `--now` and `--dry-run` never refresh.

## Refreshing a Duolingo token

A push, the dashboard, and the email name the kid whose sign-in expired; the dashboard and email show these steps. The Keychain item is `duolingo-token-<key>`, where `<key>` is the kid's `key` in the config:

1. Sign the kid in at duolingo.com in an Incognito window.
2. Open DevTools, then Application, then Cookies, and copy the value of `jwt_token`.
3. Store it from the clipboard (not the prompt form, which cuts input at 128 characters):
   ```sh
   security add-generic-password -U -a "$USER" -s duolingo-token-<key> -w "$(pbpaste)"
   ```

The Gmail app password is the Keychain item `gmail-app-password`. If the log says Gmail refused the login, store a new app password with `security add-generic-password -U -a "$USER" -s gmail-app-password -w`.

## Refreshing the Microsoft sign-in

When the Xbox run fails with "the Microsoft sign-in expired", the user runs `.venv/bin/homeroom xbox login`, signs in as the family organizer with "Stay signed in" ticked, waits for the family page, and presses Return. This opens a real browser window, so tell the user to run it themselves, then confirm with `homeroom xbox fetch`.

## The jobs

```sh
.venv/bin/lookout install duolingo     # every 5 minutes via launchd
.venv/bin/lookout install xbox         # every 15 minutes
.venv/bin/lookout install dashboard    # the family dashboard, kept running
.venv/bin/lookout check                # validate jobs.toml
.venv/bin/lookout off duolingo         # and `on`, `uninstall`
```

lookout's Jobs page, `lookout serve`, shows all three with their logs. The dashboard job serves the page, and `curl -s -H 'Host: localhost:8768' http://127.0.0.1:8768/api/today` prints today's cards as JSON (one live read per kid at most every 2 minutes). To answer "did the kids do their Duolingo today" quickly, use that or `homeroom duolingo lessons`.

## Troubleshooting

Read the tail of `data/duolingo.log` or `data/xbox.log` first.

- **No email at send time:** there is none without `send_at`. Otherwise `state.json` shows `sent` or `mail_failed` for today. If the day's first run came after `send_at` (a fresh install, or a Mac asleep since before midnight), that day is skipped on purpose. The log says "baseline came after ...".
- **"Can't tell" in the email, "Can't count" on the dashboard:** a rejected or missing token (refresh it) or a Duolingo outage (it retries every 30 minutes for the baseline, until the email goes out or without one until `measure_hours` ends, and the next day recovers). A kid whose carry covers the day reads "Free day" or "Done" instead, with the problem line under it, and keeps reading that each day while the token stays expired, since no rows are written to use the carry up.
- **A kid says they did N lessons:** run `homeroom duolingo lessons` for today, or read the `levels` field of yesterday's row in `history.jsonl`. It names each level that moved, with its sessions and whether it turned legendary. A baseline from before levels were saved prints only the total.
- **Minutes show "other":** time with no XP rise to explain it, or time on the clock before a late baseline (one taken after 00:30). A day's seconds are shared by the XP that rose between readings, and the send and the rollover each read once more, so runs a sleeping Mac missed still split by XP share when it wakes. A day with no minutes at all means the day's total couldn't be read.
- **No finish push:** it needs `follow_up_until` in the config and the Pushover secrets (`pushover-user` and `pushover-token-jobs`, or the job's `push_app` token), and it only goes during `measure_hours` before `follow_up_until`. It fires once per kid, on the first read where the carried lessons plus today's reach the goal. A count that trails the XP is looked at once more on the next run. A free day gets none. `state.json`'s `follow_up` shows what it is watching.
- **A dry run just after midnight:** `--dry-run` before the day's rollover leaves yesterday out of the carry, for the first few minutes of the day.
- **Far more lessons on one day than expected:** after the machine was off for a day or more, the rollover records every lesson since the last baseline under that baseline's date, and with `carry_over` that row can carry up to `max`.
- **No sign-in push:** it goes once a day per kid, on a read during `measure_hours` that finds the token missing or rejected. `state.json`'s `signin_pushed` says when the last one went.
- **No weekly email:** needs the `weekly` block. A week whose send time passed before the first run after an upgrade is skipped on purpose (`weekly.since` in `state.json`). `homeroom duolingo week --now` sends the latest one by hand.
- **A count that says "at least N":** that kid's baseline was taken after 00:30, so earlier lessons weren't seen.
- **Xbox email shows "No data" for Saturday and Sunday:** it was sent on Monday or later, and Microsoft's report holds only the current and previous Monday-to-Sunday weeks.
- **Xbox run fails on launch:** the job uses Google Chrome when it's installed and Playwright's bundled Chromium otherwise; without Chrome, run `.venv/bin/playwright install --with-deps chromium`. A sign-in saved by one browser may not carry over to the other, so sign in again after installing or removing Chrome.
- **The dashboard says the day's count hasn't started:** the duolingo job isn't running on this machine.
- **An Xbox sign-in note on the dashboard:** refresh the Microsoft sign-in as above; the note clears when a fetch works again, when the week sends, or 3 days after its send time. The note about the week so far (not updating) clears when a refresh or a send works.
- **The dashboard's Xbox "this week so far" is missing or stale:** it needs `refresh_at` in the `xbox` block, and it shows only the file for the week that began on the latest send day (`xbox/<next Saturday>.json`, with `partial: true`). Before the first slot on a Saturday the page shows last week instead. The status line under the heading says when it was updated; it turns red when a slot passed more than 20 minutes ago without a fetch, or when the Microsoft sign-in expired; it names the first missed slot since the last fetch, with the weekday if that was an earlier day. With no file yet for the week the note under the section turns red the same way once the week's first update is 20 minutes late. `xbox-state.json`'s `refresh` says which slots are done today and the last failed try; `xbox.log` has the error.
- **The page says it hasn't answered:** check `data/dashboard.log`, and on a published page, reload to sign in again.
- **Gmail refused the login:** the day's sends stop (`mail_failed`) and one crash push goes out. Store a fresh app password.
