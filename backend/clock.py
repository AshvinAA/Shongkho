"""
The store's wall clock.

"Today" must mean the SHOP's today. `date.today()` answers with the
server's date, and cloud hosts run on UTC: for a shop in Dhaka every
sale made before 06:00 landed on yesterday and the hourly charts were
shifted by six hours.

STORE_TIMEZONE (env) picks the zone:
  - an IANA name, default "Asia/Dhaka"
  - "system" -> trust the server's own clock (the test suite uses this)

All values are NAIVE local datetimes, matching the separate date + time
columns the models store. Audit timestamps (created_at, started_at, ...)
stay in UTC and go out through `utc_iso`.
"""
import os
from datetime import date, datetime, timedelta, timezone

DEFAULT_TIMEZONE = "Asia/Dhaka"
# Bangladesh has no DST, so a fixed offset is an exact stand-in when the
# host has no timezone database (Windows without the tzdata package).
_DHAKA_FIXED = timezone(timedelta(hours=6))


def _zone():
    name = (os.getenv("STORE_TIMEZONE") or DEFAULT_TIMEZONE).strip()
    if name.lower() == "system":
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown zone or no tz database
        if name != DEFAULT_TIMEZONE:
            print(f"[clock] unknown STORE_TIMEZONE {name!r} - using {DEFAULT_TIMEZONE}")
        return _DHAKA_FIXED


def now() -> datetime:
    """Current store-local time, naive."""
    zone = _zone()
    if zone is None:
        return datetime.now()
    return datetime.now(zone).replace(tzinfo=None)


def today() -> date:
    """Current store-local date."""
    return now().date()


def time_now():
    """Current store-local time of day (column default)."""
    return now().time()


def utc_iso(value):
    """
    ISO text for a naive-UTC audit timestamp, WITH the zone marker.

    Without the trailing 'Z' browsers parse the text as local time, so
    every "generated at" and chat time showed six hours early in Dhaka.
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"
