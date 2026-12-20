"""The `homeroom` command: `homeroom duolingo` and `homeroom xbox`, each run as a lookout job."""

import argparse


def parser():
    top = argparse.ArgumentParser(prog="homeroom", description="Email the kids' Duolingo check and weekly Xbox summary.")
    commands = top.add_subparsers(dest="job", required=True, metavar="{duolingo,xbox}")

    duolingo = commands.add_parser("duolingo", help="the daily Duolingo check",
                                   description="Email the daily Duolingo progress check for each kid.")
    duolingo.add_argument("--dry-run", action="store_true", help="print the email instead of sending; save no state")
    duolingo.add_argument("--now", action="store_true",
                          help="send now, regardless of the time or an earlier send; doesn't count as today's")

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
        from homeroom import duolingo
        return duolingo.run(dry_run=args.dry_run, now=args.now)
    from homeroom import xbox
    return xbox.run(args.command, dry_run=args.dry_run, now=args.now)
