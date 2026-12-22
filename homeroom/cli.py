"""The `homeroom` command: `homeroom duolingo` and `homeroom xbox`, each run as a lookout job, and `homeroom dashboard`,
the family dashboard a lookout job keeps serving."""

import argparse


def parser():
    top = argparse.ArgumentParser(prog="homeroom", description="Email the kids' daily and weekly Duolingo emails and the weekly Xbox summary, and serve the family dashboard.")
    commands = top.add_subparsers(dest="job", required=True, metavar="{duolingo,xbox,dashboard}")

    duolingo = commands.add_parser("duolingo", help="the Duolingo check: pushes and the daily and weekly emails",
                                   description="Count each kid's Duolingo lessons, push when they finish, and email the "
                                               "daily check and a weekly summary.")
    duolingo.add_argument("command", nargs="?", choices=("week", "lessons"),
                          help="week: preview or send the weekly email (needs --dry-run or --now); "
                               "lessons: list today's counted lessons per kid; none: the job run")
    duolingo.add_argument("--dry-run", action="store_true",
                          help="print the email instead of sending (the weekly one too, with an HTML preview); save no state")
    duolingo.add_argument("--now", action="store_true",
                          help="send now (the weekly one's latest Saturday), regardless of the time or an earlier send; "
                               "doesn't count as the scheduled one")

    xbox = commands.add_parser("xbox", help="the weekly Xbox summary",
                               description="Email the weekly Xbox summary: per kid, the games played each day and for how long.")
    xbox.add_argument("command", nargs="?", choices=("login", "export-session", "fetch"),
                      help="login: sign in once; export-session: save the sign-in as a secret for a server; "
                           "fetch: print the week's minutes; none: the job run")
    xbox.add_argument("--dry-run", action="store_true", help="print the email and write an HTML preview; send and save nothing")
    xbox.add_argument("--now", action="store_true",
                      help="send the latest Saturday's week now, regardless of the time or an earlier send")

    dashboard = commands.add_parser("dashboard", help="the family dashboard page",
                                    description="Serve the read-only family dashboard on this machine: each kid's Duolingo "
                                                "today, the last three weeks, and last week's Xbox.")
    dashboard.add_argument("--port", type=int, default=None, help="the port on 127.0.0.1 (default 8768)")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    # Imported here so --help doesn't read jobs.toml, and a job loads only its own module.
    if args.job == "duolingo":
        if args.command == "week" and not (args.dry_run or args.now):
            parser().error("duolingo week needs --dry-run or --now")
        from homeroom import duolingo
        return duolingo.run(args.command, dry_run=args.dry_run, now=args.now)
    if args.job == "dashboard":
        from homeroom import dashboard
        return dashboard.run(port=args.port)
    from homeroom import xbox
    return xbox.run(args.command, dry_run=args.dry_run, now=args.now)
