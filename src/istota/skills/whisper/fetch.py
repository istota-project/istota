"""Download the configured speech model: `python -m istota.skills.whisper.fetch ID`.

`background_fetch` runs this as a child of the daemon, so that the Hub client's
memory and a transfer that cannot be interrupted both end with the process.
"""

import logging
import sys

from istota.lib import local_models
from istota.skills.whisper.models import fetch_configured


def main(argv: list[str]) -> int:
    # INFO on stderr, where the parent reads the last line of a failure.
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    try:
        local_models.quiet_hub()
        model = fetch_configured(argv[0])
    except Exception as e:  # noqa: BLE001 - the Hub client raises many kinds, each saying what went wrong
        print(" ".join(str(e).split()) or type(e).__name__, file=sys.stderr)
        return 1
    print(model.name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
