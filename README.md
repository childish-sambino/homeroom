# homeroom

Homeroom emails parents two things about their kids' screen time. Each afternoon it sends a Duolingo check for each kid: did they finish the day's new language lessons, and if not, who to nudge. Each Saturday morning it sends an Xbox summary: the games each kid played every day of the past week, and for how long.

It runs as two background jobs on a Mac or a Linux server, set up with [lookout](https://github.com/childish-sambino/lookout).

## What the emails say

The Duolingo email goes out at the configured time (1:55 PM in the example config). The subject names who to nudge, like `Thu: Nudge Ann, 2 Spanish lessons left`, and the body has:

- A one-line verdict, then a row per kid with a track of dots, one per required lesson.
- Per kid: language XP, XP in other subjects when there is any, minutes on Duolingo, and the streak.
- A fix block for a kid whose Duolingo sign-in expired, with the steps and the Terminal command to store a new token.

A lesson counts when it moves the kid's progress score for their language course: one for each finished session on a level (a skill, story, or unit review, never a chest), plus one when a level turns legendary. Replaying a finished level or using the practice hub doesn't move it. Passing means at least `required_lessons` new ones since that day's baseline.

The Xbox email goes out on the configured day (Saturday at 8:00 AM in the example) and covers the previous Saturday through Friday. It opens with a sentence naming the most-played game and the biggest day, then a summary row per kid (week total, daily average, top game), then a section per kid with a bar for each day, the games with week totals, and a day-by-day list.

Both emails are HTML with a plain-text part in the same order.

## How it works

Duolingo has no public API for this, so homeroom calls the same endpoints the website uses, with each kid's `jwt_token` cookie as a bearer token. Each local day's first run takes a baseline snapshot of every kid (the language progress score and each course's XP). At send time it takes a current snapshot and reports the difference. Totals for the day before go to `data/history.jsonl`, one row per kid.

Microsoft has no public API for Xbox play time either. Homeroom drives a headless browser with Playwright, on a sign-in it saved in its own profile, and reads the JSON that account.microsoft.com/family loads for each child's app report. That report is bucketed by UTC day, so homeroom re-buckets its hourly entries into your timezone's local days, daylight saving included. A day counts only when the report covers all of it.

lookout runs interval agents only, so each job wakes on a timer (every 5 minutes for Duolingo, every 15 for Xbox) and decides whether there is anything to do. Most runs exit without touching the network. A Mac that was asleep at send time sends on wake. A failing run retries later without sending twice, and a send that failed after the message may have gone out counts as sent.

## Requirements

- macOS, where the jobs run under launchd and the secrets live in the Keychain, or Linux through `lookout deploy` (systemd user timers, secrets in lookout's private file store).
- Python 3.10 or later and [uv](https://docs.astral.sh/uv/) (or any way to make a venv).
- A browser for the Xbox email: Google Chrome if it's installed, otherwise Playwright's Chromium in Chrome's own headless mode (`.venv/bin/playwright install --with-deps chromium`; Google ships no Chrome for Linux on ARM). Playwright's default headless shell doesn't work, because Microsoft resets its connections. The user agent matches the platform the job runs on.
- A Gmail account with an app password, to send from.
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

1. **Config.** Copy `config.example.json` to `data/config.json` and fill it in. Each kid has a `name`, a `key` (a short lowercase word, used in the Keychain item name), and a `language_course` (a Duolingo course id like `DUOLINGO_ES_EN`). Add `xbox_name` to a kid whose Microsoft first name differs from `name`. `fixer` is the first name of the parent who runs the token command and is optional. The `xbox` block holds the Xbox recipients and the day and time to send.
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
5. **Preview both emails** before installing anything:
   ```sh
   .venv/bin/homeroom duolingo --dry-run
   .venv/bin/homeroom xbox --dry-run
   ```
6. **Install the jobs:**
   ```sh
   .venv/bin/lookout install duolingo
   .venv/bin/lookout install xbox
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
homeroom duolingo [--dry-run] [--now]
homeroom xbox [--dry-run] [--now]
homeroom xbox login
homeroom xbox export-session
homeroom xbox fetch
```

`python -I -m homeroom ...` does the same. This is what the launchd agents run.

| Flag | Effect |
| --- | --- |
| `--dry-run` | Fetch and print the subject and plain-text part at any time. Send nothing and save no state. The Xbox dry run also writes the HTML to `tmp/email-preview/xbox-weekly.html`. |
| `--now` | Send now, whatever the time or whether it already went. It doesn't use up the scheduled send. For Xbox it sends the latest Saturday's week. |
| `xbox login` | Open the browser to sign in to Microsoft. |
| `xbox export-session` | Save the sign-in's Microsoft cookies as the `xbox-session` secret, for a server. |
| `xbox fetch` | Print each kid's minutes per day and game as JSON. |

## Files

All in `data/`:

| File | What |
| --- | --- |
| `config.json` | Your settings. |
| `state.json`, `history.jsonl` | Duolingo's day baseline and send record, and one row per kid per day. |
| `xbox-state.json`, `xbox/<saturday>.json` | Which Xbox weeks went out, and each sent week's minutes. |
| `xbox/chrome-profile/` | The saved Microsoft sign-in, and on a server which `xbox-session` export it last loaded. |
| `duolingo.log`, `xbox.log` | The job logs. |

## Trying it against a copy of the data

For manual runs only, `HOMEROOM_DATA` points homeroom at another data folder, and `HOMEROOM_XBOX_PROFILE` at another Chrome profile. For example, `HOMEROOM_DATA=/path/to/copy .venv/bin/homeroom duolingo --dry-run` previews the email from a copy. The launchd jobs never see these variables and always use `<repo>/data`.

## Tests

```sh
python -m unittest discover -s tests
```

The tests use synthetic data and touch no network, Keychain, or browser. They run without Playwright installed.

## Caveats

- Both data sources are unofficial. Duolingo's endpoints and Microsoft's family page can change without notice, and either job can break when they do.
- `xbox export-session` on a Mac hands the sign-in to `security` on the command line, so for the moment that runs, `ps` shows it to any account on the Mac. The Duolingo token commands above do the same.

## License

MIT. See [LICENSE](LICENSE).
