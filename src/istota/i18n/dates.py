"""A time as a user reads it: their zone, their language's day and month names.

Dates never go through the translator: Babel formats them from CLDR data.
`webui.secret_links.local_clock` is the one caller that resolves a user's
zone; this module takes the zone name, so it reads no config or database.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from istota.i18n.languages import babel_locale
from istota.lib.timezones import is_valid_timezone

# "Sat 19 Dec, 10:59" in English, which Babel produces byte for byte as the
# strftime text it replaced; `tests/test_i18n_dates.py` holds that.
_WITH_DATE = "EEE d MMM, HH:mm"


def clock(when: datetime, zone_name: str, language: str = "en", with_date: bool = False) -> str:
    """``when`` in ``zone_name``'s wall-clock time, or UTC said as such when there is no zone.

    The time alone is ``HH:mm`` in every language. ``with_date`` adds the
    weekday, day and month in ``language``.
    """
    zoned = bool(zone_name) and is_valid_timezone(zone_name)
    local = when.astimezone(ZoneInfo(zone_name)) if zoned else when
    if with_date:
        from babel.dates import format_datetime

        text = format_datetime(local, _WITH_DATE, locale=babel_locale(language))
    else:
        text = f"{local:%H:%M}"
    return text if zoned else f"{text} UTC"
