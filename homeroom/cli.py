"""The `homeroom` command: `homeroom duolingo` and `homeroom xbox`, each run as a lookout job."""

import argparse


def parser():
    top = argparse.ArgumentParser(prog="homeroom", description="Email the kids' daily and weekly Duolingo emails and the weekly Xbox summary.")
    commands = top.add_subparsers(dest="job", required=True, metavar="{duolingo,xbox}")

    duolingo = commands.add_parser("duolingo", help="the daily and weekly Duolingo emails",
                                   description="Email the daily Duolingo progress check for each kid, and a weekly summary.")
    duolingo.add_argument("command", nargs="?", choices=("week", "lessons", "panel"),
                          help="week: preview or send the weekly email (needs --dry-run or --now); "
                               "lessons: list today's counted lessons per kid; "
                               "panel: the Jobs page's read-only \"Duolingo today\" card, `panel status`; none: the job run")
    duolingo.add_argument("verb", nargs="*", metavar="VERB", help=argparse.SUPPRESS)  # what lookout appends to `panel`
    duolingo.add_argument("--all", action="store_true", help=argparse.SUPPRESS)  # lookout's `on --all`, which the panel refuses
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
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    # Imported here so --help doesn't read jobs.toml, and a job loads only its own module.
    if args.job == "duolingo":
        if args.command == "week" and not (args.dry_run or args.now):
            parser().error("duolingo week needs --dry-run or --now")
        if args.command == "panel":
            from homeroom import duolingo_panel
            return duolingo_panel.run(args.verb[0] if args.verb else None)
        if args.verb or args.all:
            parser().error("only duolingo panel takes a verb")
        from homeroom import duolingo
        return duolingo.run(args.command, dry_run=args.dry_run, now=args.now)
    from homeroom import xbox
    return xbox.run(args.command, dry_run=args.dry_run, now=args.now)
