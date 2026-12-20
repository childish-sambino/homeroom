---
name: homeroom
description: Run and maintain homeroom, the emails that report whether the kids did their Duolingo and how much Xbox they played. Use when asked whether the kids did their Duolingo today, to preview or resend either email, to refresh an expired Duolingo token or Microsoft sign-in, to change the config (recipients, send time, lesson goal, kids), to read the daily history in history.jsonl, or to troubleshoot a missing or failing email from the logs.
---

# Homeroom

Run every command from the homeroom checkout, with its venv: `.venv/bin/homeroom ...` (or `.venv/bin/python -I -m homeroom ...`, which is what the launchd agents run). Everything private lives in `data/` in the checkout. `HOMEROOM_DATA` can point a manual run at a copy of it, but the launchd jobs never see that variable and always use `<repo>/data`. Never print tokens or the config's addresses into a chat or a commit.

## Commands

```sh
.venv/bin/homeroom duolingo --dry-run   # fetch and print the subject and plain text now; sends nothing, saves no state
.venv/bin/homeroom duolingo --now       # send now; doesn't use up the scheduled send
.venv/bin/homeroom xbox --dry-run       # also writes tmp/email-preview/xbox-weekly.html
.venv/bin/homeroom xbox --now           # send the latest Saturday's week now
.venv/bin/homeroom xbox fetch           # each kid's minutes per day and game, as JSON
.venv/bin/homeroom xbox login           # sign in to Microsoft in a browser window (needs the user at the keyboard)
```

Use `--dry-run` first. `--now` sends a real email to the parents, so ask before running it.

## Where things are

| File in data/ | What |
| --- | --- |
| `config.json` | timezone, send time, lesson goal, sender, recipients, `fixer`, the kids (`name`, `key`, `language_course`, optional `xbox_name`), and the `xbox` block (`to`, `send_day`, `send_at`). `config.example.json` in the checkout shows the shape. |
| `state.json` | Today's baseline per kid, and whether today's email went (`sent`, or `mail_failed`). |
| `history.jsonl` | One row per kid per finished day: `date`, `kid`, `new_lessons`, `xp_by_course`, `xp_by_subject`, `partial` (the baseline came after 00:30, so the count is a lower bound). |
| `xbox-state.json`, `xbox/<saturday>.json` | Which Xbox weeks went out, and each sent week's minutes per kid, day, and game. |
| `xbox/chrome-profile/` | The saved Microsoft sign-in. |
| `duolingo.log`, `xbox.log` | Job logs. A log over about 1 MB moves to `<log>.1`. |

To answer "did the kids do their Duolingo today", run `homeroom duolingo --dry-run` and read the status rows, or read yesterday and earlier from `history.jsonl`. A kid met the goal when `new_lessons` is at least `required_lessons` in the config.

## Changing the config

Edit `data/config.json`. The jobs reread it every run, so there is nothing to restart. A new kid needs a Keychain token (below). `send_at` is local time in `timezone`, 24-hour, like `13:55`.

## Refreshing a Duolingo token

The email names the kid whose sign-in expired and shows these steps. The Keychain item is `duolingo-token-<key>`, where `<key>` is the kid's `key` in the config:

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
.venv/bin/lookout check                # validate jobs.toml
.venv/bin/lookout off duolingo         # and `on`, `uninstall`
```

lookout's Jobs page, `lookout serve`, shows both with their logs.

## Troubleshooting

Read the tail of `data/duolingo.log` or `data/xbox.log` first.

- **No email at send time:** `state.json` shows `sent` or `mail_failed` for today. If the day's first run came after `send_at` (a fresh install, or a Mac asleep since before midnight), that day is skipped on purpose. The log says "baseline came after ...".
- **"Can't tell" for a kid:** a rejected or missing token (refresh it) or a Duolingo outage (it retries every 30 minutes for the baseline, and the next day recovers).
- **A count that says "at least N":** that kid's baseline was taken after 00:30, so earlier lessons weren't seen.
- **Xbox email shows "No data" for the first day:** it was sent after Saturday, and Microsoft's report reaches back only two weeks.
- **Xbox run fails on launch:** the job uses Google Chrome when it's installed and Playwright's bundled Chromium otherwise; without Chrome, run `.venv/bin/playwright install --with-deps chromium`. A sign-in saved by one browser may not carry over to the other, so sign in again after installing or removing Chrome.
- **Gmail refused the login:** the day's sends stop (`mail_failed`) and one crash push goes out. Store a fresh app password.
