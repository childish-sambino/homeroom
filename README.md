# homeroom

Homeroom emails parents about their kids' screen time. Each afternoon it sends a Duolingo check for each kid: did they finish the day's new language lessons, and if not, who to nudge. Each Saturday morning it sends a weekly Duolingo summary and an Xbox summary: the games each kid played every day of the past week, and for how long. When a kid the afternoon email showed short finishes later, it pushes a note to the parents' phone.

It runs as three background jobs (the Duolingo check, the Xbox week, and a dashboard page) on a Mac or a Linux server, set up with [lookout](https://github.com/childish-sambino/lookout). The dashboard is a family dashboard, a read-only page that answers "did the kids do their lessons today" at a glance.

## What the emails say

The Duolingo email goes out at the configured time (1:55 PM in the example config). The subject names who to nudge, like `Thu: Nudge Ann, 2 Spanish lessons left`, and the body has:

- A one-line verdict, then a row per kid with a track of dots, one per required lesson.
- Per kid: language XP, XP in other subjects when there is any, minutes on Duolingo split by subject, and the streak. The split reads like `77 min: Spanish 52, Chess 25`. Time that no XP explains (before a late baseline, or minutes with no XP) is `other`, as in `77 min: Spanish 52, Chess 20, other 5`.
- A fix block for a kid whose Duolingo sign-in expired, with the steps and the Terminal command to store a new token.

A lesson counts when it moves the kid's progress on their language course: one for each finished session on a level (a skill, story, or unit review, never a chest), plus one when a level turns legendary. Replaying a finished level or using the practice hub doesn't move it. Passing means at least `required_lessons` new ones since that day's baseline. Each baseline keeps every level's finished sessions and state, so the count is made level by level, and `homeroom duolingo lessons` lists which levels moved today.

The weekly Duolingo email goes out on the `weekly` block's day (Saturday at 8:00 AM in the example) and covers the previous Saturday through Friday. It reads the daily rows in `data/history.jsonl`, so it makes no Duolingo requests. It opens with a sentence about the lesson goal, then a summary row per kid (days that met the goal, week time), then a section per kid: lessons for each day, time for each day, the week's time by subject, a day-by-day list, and, when the daily rows have them, words learned, chess games played, and the chess rating at the start and end of the week. A day with no row, or one saved before minutes, words, or chess were recorded, shows "No data".

The follow-up push comes from the 5-minute runs. After the afternoon email, a kid it showed short is watched until `follow_up_until`. When their language XP rises, homeroom counts their lessons again, and the first time they reach the goal it pushes once, like `Ben finished: 6 Spanish lessons`.

The Xbox email goes out on the configured day (Saturday at 8:00 AM in the example) and covers the previous Saturday through Friday. It opens with a sentence naming the most-played game and the biggest day, then a summary row per kid (week total, daily average, top game), then a section per kid with a bar for each day, the games with week totals, and a day-by-day list.

The kids play in the morning and the afternoon, so the Xbox job can also refresh this week's play so far for the dashboard. Add `refresh_at` to the `xbox` block, a list of local `HH:MM` times like `["12:30", "16:00", "18:30"]`. After each time has passed, the next 15-minute run fetches the week under way (the latest send day through today) and saves it to `data/xbox/<the week's send day>.json` with `partial` and `fetched_at` fields. A machine that was off for two slots makes one fetch for both. A failing refresh retries at most once an hour and is dropped when the next slot comes due. The Saturday email replaces the week's partial file with the final week, and a refresh never overwrites a week that was sent. Without `refresh_at` nothing refreshes.

The emails are HTML with a plain-text part in the same order.

## How it works

Duolingo has no public API for this, so homeroom calls the same endpoints the website uses, with each kid's `jwt_token` cookie as a bearer token. Each local day's first run takes a baseline snapshot of every kid (each language level's finished sessions and state, and each course's XP). At send time it takes a current snapshot and reports the difference. Totals for the day before go to `data/history.jsonl`, one row per kid.

Duolingo reports one time total per day for all subjects, with no breakdown. To split it, during `measure_hours` (7 AM to 10 PM by default) each 5-minute run reads each kid's courses, a small request. When a course's XP rose since the last read it also reads the day's time, and shares the new seconds among the courses whose XP rose, by XP share. The email lists the kid's main language course by its title, any other language course by its own, and chess, math, and music by subject. That is about 540 small requests a day for three kids, plus a few more for each reading where XP rose, up from about 15 requests a day. If Duolingo rate-limits the reads, `data/duolingo.log` shows the 429s.

Microsoft has no public API for Xbox play time either. Homeroom drives a headless browser with Playwright, on a sign-in it saved in its own profile, and reads the JSON that account.microsoft.com/family loads for each child's app report. That report is bucketed by UTC day, so homeroom re-buckets its hourly entries into your timezone's local days, daylight saving included. A day counts only when the report covers all of it.

lookout runs interval agents only, so each job wakes on a timer (every 5 minutes for Duolingo, every 15 for Xbox) and decides whether there is anything to do. Outside `measure_hours` most Duolingo runs exit without touching the network, and the Xbox job doesn't between its sends and refreshes. The weekly Duolingo email is a second step of the Duolingo run, after the day's rollover has written Friday's row. A Mac that was asleep at send time sends on wake, and one that slept through a refresh time refreshes once on wake. A failing run retries later without sending twice, and a send that failed after the message may have gone out counts as sent.

## The family dashboard

A page on the machine running the jobs, `http://localhost:8768/`. It shows, in order:

- the answer in a sentence, then one row per kid: a gold star for each lesson that counted toward the goal (the same count as the email), and a tap for the minutes by subject, the streak, the units worked on, and whether the evening push went out;
- when a kid's Duolingo sign-in expired, one line on that row and a collapsible "How to fix" addressed to the fixer in the config;
- the last three weeks of lessons per kid, in rows that match the weekly email's Saturday-to-Friday weeks;
- this week's Xbox time so far per kid and game, when the Xbox job has `refresh_at`, with when it was updated and when the next update is ("Updated 4:00 PM. Next update 6:30 PM."). The line turns red when a refresh slot didn't run, or when the Microsoft sign-in expired (with the "How to fix" steps right under it). Last week's Xbox time per kid and game (the same numbers as the Saturday email) sits below it in a collapsible section. Without `refresh_at`, or before the first update of a new week, the page shows only the last emailed week, as it did before refreshes.

It only reads: nothing on it sends email or changes anything.

For Duolingo it makes one small request per kid at most every 2 minutes, and the large course read (about 8 MB) only when that kid's language XP moved. That is safe because a lesson always earns language XP, the same rule the evening push uses. The answer is kept in `data/dashboard-cache.json`, and a kid's large read is repeated after 15 minutes even when the XP hasn't moved, in case a level count lagged. A page in a background tab or on a locked phone stops asking.

Xbox shows the newest file the Xbox job's refresh saved for the week under way, if there is one, and otherwise only the last week the Saturday email sent (a Saturday morning before the first refresh looks like that too). A refresh file from an earlier week never shows as this week. A slot counts as missed when it passed more than 20 minutes ago and the file's `fetched_at` is older than it; the line names the first such slot since the last fetch, with its weekday when that was an earlier day ("The Tuesday 12:30 PM update didn't run."). A one-day week so far (Saturday) leaves out "today", which would repeat the total. When both weeks show, the bar column compares against the most played in either week. With `refresh_at` set and no file yet for the week, the note under the section says "This week's play shows here after the 12:30 PM update." until that update is more than 20 minutes late, then in red that it didn't run (or that updates wait for the weekly email when that is why). The page never signs in to Microsoft; it only reads the files.

A kid's Duolingo token is checked on every read. The Microsoft sign-in is checked only when the Xbox job fetches. The Saturday run records `signin_expired` on the week in `data/xbox-state.json` (a later successful fetch clears it), and the note shows while that week can still be sent. A refresh records it as `signin_expired` under `refresh` in the same file, and the note shows until a send or a refresh works again.

To publish it, the page answers only to `Host: localhost:8768` or `127.0.0.1:8768`, so a tunnel or reverse proxy must send that Host (with cloudflared, set `httpHostHeader: localhost:8768` on the route) and must put a sign-in in front, since the page shows the kids' names and activity. Don't publish it without one.

`homeroom dashboard --port N` picks another port.

## Requirements

- macOS, where the jobs run under launchd and the secrets live in the Keychain, or Linux through `lookout deploy` (systemd user timers, secrets in lookout's private file store).
- Python 3.10 or later and [uv](https://docs.astral.sh/uv/) (or any way to make a venv).
- A browser for the Xbox email: Google Chrome if it's installed, otherwise the system's Chromium (on Debian, `sudo apt install chromium`; Google ships no Chrome for Linux on ARM), otherwise Playwright's own Chromium (`.venv/bin/playwright install --with-deps chromium`), each in Chrome's own headless mode. Playwright's default headless shell doesn't work, because Microsoft resets its connections. The user agent matches the platform the job runs on.
- A Gmail account with an app password, to send from.
- Optional, for the follow-up push: a Pushover account. The push goes through lookout's shared `jobs` app (the `pushover-user` and `pushover-token-jobs` secrets), or through the job's own app when `jobs.toml` sets `push_app`. Without it, every push attempt logs a warning, and a kid who has reached the goal is retried on each 5-minute run until `follow_up_until`.
- A Microsoft family organizer account, for the Xbox email.

## Setup

```sh
git clone https://github.com/childish-sambino/homeroom.git && cd homeroom
uv venv --managed-python --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
```

The install must be editable (`-e`), because homeroom reads `jobs.toml` from the checkout.

If you work on lookout too, install your clone over the pinned copy afterward: `uv pip install --python .venv/bin/python -e ../lookout`.

Everything private goes in `data/` in the clone (gitignored). The scheduled jobs always use that folder: launchd doesn't pass your shell's environment, and `jobs.toml` fixes the log paths there.

1. **Config.** Copy `config.example.json` to `data/config.json` and fill it in. Each kid has a `name`, a `key` (a short lowercase word, used in the Keychain item name), and a `language_course` (a Duolingo course id like `DUOLINGO_ES_EN`). Add `xbox_name` to a kid whose Microsoft first name differs from `name`. `fixer` is the first name of the parent who runs the token command and is optional. The `xbox` block holds the Xbox recipients, the day and time to send, and optionally `refresh_at`, the local `HH:MM` times that refresh the week so far for the dashboard (none by default). `measure_hours` (two `HH:MM` times) is when the runs read the kids' courses to split minutes by subject, `follow_up_until` (`HH:MM`) is when the follow-up push stops watching, and the `weekly` block (`send_day`, `send_at`) turns on the weekly Duolingo email, which goes to `to`. Leave out `follow_up_until` for no pushes and `weekly` for no weekly email.
2. **Each kid's Duolingo token.** Sign in to duolingo.com as the kid in an Incognito window, open DevTools, then Application, then Cookies, and copy the value of `jwt_token`. Store it from the clipboard:
   ```sh
   security add-generic-password -U -a "$USER" -s duolingo-token-<key> -w "$(pbpaste)"
   ```
   Use `pbpaste` rather than the prompt form of `-w`. The prompt cuts input at 128 characters and a token is about 145. A token lasts until Duolingo signs the kid out, and the next email says when one needs replacing.
3. **The Gmail app password** for the config's `from` address (16 characters, so the prompt form works):
   ```sh
   security add-generic-password -U -a "$USER" -s gmail-app-password -w
   ```
4. **The Microsoft sign-in**, once:
   ```sh
   .venv/bin/homeroom xbox login
   ```
   A browser window opens. Sign in as the family organizer, tick "Stay signed in", wait for the family page, and press Return in the terminal. The sign-in lives in `data/xbox/chrome-profile`. When it expires, the Xbox run fails, pushes once a day, and names this command.
5. **Preview the emails** before installing anything:
   ```sh
   .venv/bin/homeroom duolingo --dry-run
   .venv/bin/homeroom duolingo week --dry-run
   .venv/bin/homeroom xbox --dry-run
   ```
   The weekly Duolingo preview writes `tmp/email-preview/duolingo-weekly.html`. The first week is mostly "No data" until the daily job has run for a week.
6. **Install the jobs:**
   ```sh
   .venv/bin/lookout install duolingo
   .venv/bin/lookout install xbox
   .venv/bin/lookout install dashboard
   ```
   If the Duolingo job's first run of the day comes after the send time, that day is skipped, since every kid would read zero lessons.

## Running the Xbox email on a server

A browser profile only opens on the machine that made it, so a server with no display borrows the sign-in from one that has it. On the signed-in machine:

```sh
.venv/bin/homeroom xbox export-session
.venv/bin/lookout deploy <host> --job xbox --update-secrets
```

The first saves the profile's Microsoft cookies as the `xbox-session` secret, and the deploy copies it. The server's next run loads the cookies into its own profile and keeps whatever Microsoft refreshes after that. It loads each export once, so redeploying doesn't put old cookies back. When the server's sign-in expires, sign in again on the other machine with `xbox login`, then export and redeploy. Microsoft may email the organizer about a sign-in from a new location the first time the server uses it. To load the same export again, delete `data/xbox/chrome-profile/homeroom-session.sha256` on the server. A full `lookout deploy` without `--job` needs the secret too, so export before deploying.

## Commands

```sh
homeroom duolingo [week|lessons] [--dry-run] [--now]
homeroom xbox [--dry-run] [--now]
homeroom xbox login
homeroom xbox export-session
homeroom xbox fetch
homeroom dashboard [--port N]
```

`python -I -m homeroom ...` does the same. This is what the launchd agents run.

| Flag | Effect |
| --- | --- |
| `--dry-run` | Fetch and print the subject and plain-text part at any time. Send nothing and save no state. The weekly dry runs also write the HTML to `tmp/email-preview/duolingo-weekly.html` and `xbox-weekly.html`. |
| `--now` | Send now, whatever the time or whether it already went. It doesn't use up the scheduled send. For `duolingo week` and Xbox it sends the latest Saturday's week. It doesn't refresh the week so far, and neither does `--dry-run`. |
| `duolingo week` | Preview or send the weekly Duolingo email. Needs `--dry-run` or `--now`. |
| `duolingo lessons` | List the lessons counted so far today for each kid, level by level. Sends and saves nothing. |
| `xbox login` | Open the browser to sign in to Microsoft. |
| `xbox export-session` | Save the sign-in's Microsoft cookies as the `xbox-session` secret, for a server. |
| `xbox fetch` | Print each kid's minutes per day and game as JSON. |
| `dashboard` | Serve the family dashboard on 127.0.0.1 (port 8768 unless `--port`). Reads only. |

## Files

All in `data/`:

| File | What |
| --- | --- |
| `config.json` | Your settings. |
| `state.json` | Duolingo's day baseline and send record, the day's running minutes split, the follow-ups and whether each pushed, and which weekly emails went out. |
| `history.jsonl` | One row per kid per day: `date`, `kid`, `new_lessons`, `xp_by_course`, `xp_by_subject`, `partial`, and, from the day the split went in, `levels` (the levels that moved), `minutes`, `minutes_by_course` (minutes by course id, with `other` for time no XP explains) and `course_info` (each of those courses' subject and title), `words_total` (null when unknown), and `chess` (rating and lifetime record). Minutes are left out of a row when the day's total couldn't be read. |
| `dashboard-cache.json` | The dashboard's last Duolingo answer (2 minutes) and each kid's last full read. Safe to delete. |
| `xbox-state.json`, `xbox/<saturday>.json` | Which Xbox weeks went out, which refresh slots are done today, when a run found the Microsoft sign-in expired, and each week's minutes (a week under way is marked `partial`). |
| `xbox/chrome-profile/` | The saved Microsoft sign-in, and on a server which `xbox-session` export it last loaded. |
| `duolingo.log`, `xbox.log`, `dashboard.log` | The job logs. The first two move to `<log>.1` past about 1 MB; `dashboard.log` isn't rotated. |

## Trying it against a copy of the data

For manual runs only, `HOMEROOM_DATA` points homeroom at another data folder, and `HOMEROOM_XBOX_PROFILE` at another Chrome profile. For example, `HOMEROOM_DATA=/path/to/copy .venv/bin/homeroom duolingo --dry-run` previews the email from a copy. The launchd jobs never see these variables and always use `<repo>/data`.

## Tests

```sh
python -m unittest discover -s tests
```

The tests use synthetic data and touch no network, Keychain, or browser. They run without Playwright installed.

## Caveats

- The minutes split is by XP share, so it is an estimate when two subjects gain XP in the same 5-minute reading. Duolingo has no per-subject time anywhere.
- Words learned only count while the configured course is the kid's active course. A kid who switches courses shows words as unknown until they switch back.
- Both data sources are unofficial. Duolingo's endpoints and Microsoft's family page can change without notice, and either job can break when they do.
- `xbox export-session` on a Mac hands the sign-in to `security` on the command line, so for the moment that runs, `ps` shows it to any account on the Mac. The Duolingo token commands above do the same.

## License

MIT. See [LICENSE](LICENSE).
