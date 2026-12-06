"""Match-date timezone helpers.

A tip's ``match_date`` is a date (``YYYY-MM-DD``) taken from the tip text. The
source channel decides which timezone that date is in: Bet2Invest displays
kickoff times in UTC, so its dates are UTC dates. Operators can point
``match_date_timezone`` at another IANA zone when a channel displays local time
instead.

The parser's no-year year inference, the catch-up replay filter and the
resolver's past-date guard all use these helpers so the three paths cannot drift
apart.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_MATCH_DATE_TIMEZONE = "UTC"


def normalize_match_date_timezone(value: Any) -> str:
    """Return a validated IANA timezone name, falling back to UTC.

    Called by config normalization so a hand-edited config cannot make every
    date check fail. ``resolve_match_date_timezone`` repeats the fallback for
    callers that build a config dict without going through ``load_config``.
    """
    name = str(value or "").strip()
    if not name:
        return DEFAULT_MATCH_DATE_TIMEZONE
    if name.upper() == "UTC":
        return DEFAULT_MATCH_DATE_TIMEZONE
    try:
        ZoneInfo(name)
    except Exception as exc:
        logger.warning(
            "[config] invalid match_date_timezone %r (%s); using %s",
            value,
            exc,
            DEFAULT_MATCH_DATE_TIMEZONE,
        )
        return DEFAULT_MATCH_DATE_TIMEZONE
    return name


def resolve_match_date_timezone(cfg: Optional[Mapping[str, Any]] = None):
    """Return the tzinfo used to interpret a tip's date."""
    raw = (cfg or {}).get("match_date_timezone", DEFAULT_MATCH_DATE_TIMEZONE)
    name = str(raw or "").strip()
    if not name or name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def today_in_match_timezone(cfg: Optional[Mapping[str, Any]] = None) -> date:
    """Today's date in the source timezone used for tip match dates."""
    return datetime.now(resolve_match_date_timezone(cfg)).date()


def reference_date_for_match_date(
    message_date: Optional[datetime],
    cfg: Optional[Mapping[str, Any]] = None,
) -> date:
    """Reference date for a tip's no-year date, in the match-date timezone.

    The Telegram message date is the correct anchor: catch-up can parse a
    December message in January, and using "now" would roll a bare ``Dec 31``
    into the wrong year. A missing/naive message date falls back to now; a naive
    value is treated as UTC because Telegram supplies aware UTC datetimes.
    """
    tz = resolve_match_date_timezone(cfg)
    if message_date is None:
        return datetime.now(tz).date()
    if message_date.tzinfo is None:
        message_date = message_date.replace(tzinfo=timezone.utc)
    return message_date.astimezone(tz).date()


def infer_match_date(month: int, day: int, reference: date) -> date:
    """Pick the year that puts *month/day* closest to *reference*.

    Tips often omit the year (``Sat, Dec 5``). A one-sided 60-day window used
    to roll only forward, so a Dec 31 tip parsed on Jan 1 became Dec 31 of the
    *new* year and a stale Aug tip became a future date. Choosing the closest
    candidate year handles both New Year directions and keeps old tips in the
    past, where the date guard can skip them.
    """
    candidates = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        raise ValueError(f"invalid month/day: {month}/{day}")
    return min(candidates, key=lambda candidate: abs((candidate - reference).days))



def match_date_is_in_the_past(
    match_date: Any,
    cfg: Optional[Mapping[str, Any]] = None,
    *,
    today: Optional[date] = None,
) -> bool:
    """True when a parsed ``match_date`` (YYYY-MM-DD) is before today.

    Missing or unparseable dates return False: this is a replay/retry guard,
    not a substitute for the resolver's own fixture checks.
    """
    if not match_date:
        return False
    try:
        parsed = datetime.strptime(str(match_date), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return False
    return parsed < (today if today is not None else today_in_match_timezone(cfg))
