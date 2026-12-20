"""The config both emails read, data/config.json."""

import sys

from lookout import jsonfile

from homeroom.paths import CONFIG


def load_config():
    try:
        cfg = jsonfile.load(CONFIG)
    except ValueError as err:
        sys.exit(f"{CONFIG} isn't valid JSON ({err})")
    if cfg is None:
        sys.exit(f"missing {CONFIG}")
    for key in ("timezone", "send_at", "required_lessons", "from", "to", "kids"):
        if key not in cfg:
            sys.exit(f"{CONFIG} has no {key!r}")
    for kid in cfg["kids"]:
        for key in ("name", "key", "language_course"):
            if key not in kid:
                sys.exit(f"{CONFIG}: a kid has no {key!r}")
    return cfg
