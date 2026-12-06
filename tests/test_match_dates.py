"""Configurable match-date timezone: parser, catch-up and resolver agree.

The tip source (Bet2Invest) prints kickoff times in UTC, so the default is UTC.
These tests pin the default, the configured override, the invalid-name fallback,
and the three call sites that must stay in sync.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import date, datetime, timezone

import pytest

from telegram_bot import match_dates
from telegram_bot import parser
from telegram_bot import resolver
from telegram_bot import telegram_bot as tb
from telegram_bot.config import DEFAULT_CONFIG


_UTC_NOW = datetime(2026, 12, 31, 17, 0, tzinfo=timezone.utc)


class _FixedDateTime(datetime):
    """One instant: 2026-12-31 17:00 UTC = 2027-01-01 01:00 PHT."""

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            # Simulated machine-local time (PHT), one day ahead of UTC.
            return cls(2027, 1, 1, 1, 0)
        return _UTC_NOW.astimezone(tz)


class _EmptyFeedsClient:
    async def get_feeds(self, **_kwargs):
        return {"Result": {"Sports": []}}


class _OneYearLaterDateTime(datetime):
    """Parse time is a year after the tip was posted."""

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls(2027, 12, 31, 18, 0)
        return datetime(2027, 12, 31, 10, 0, tzinfo=timezone.utc).astimezone(tz)


def test_infer_match_date_crosses_new_year_both_directions() -> None:
    assert match_dates.infer_match_date(12, 31, date(2027, 1, 1)) == date(2026, 12, 31)
    assert match_dates.infer_match_date(1, 1, date(2026, 12, 31)) == date(2027, 1, 1)


def test_infer_match_date_keeps_stale_tip_in_past() -> None:
    assert match_dates.infer_match_date(8, 15, date(2026, 12, 6)) == date(2026, 8, 15)


def test_reference_date_uses_message_date_timezone() -> None:
    message_date = datetime(2026, 12, 31, 17, 0, tzinfo=timezone.utc)
    assert match_dates.reference_date_for_match_date(
        message_date, {"match_date_timezone": "UTC"}
    ) == date(2026, 12, 31)
    assert match_dates.reference_date_for_match_date(
        message_date, {"match_date_timezone": "Asia/Manila"}
    ) == date(2027, 1, 1)


def test_default_utc_today_is_not_past(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _FixedDateTime)
    assert match_dates.match_date_is_in_the_past("2026-12-31") is False


def test_configured_timezone_changes_the_boundary(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _FixedDateTime)
    cfg = {"match_date_timezone": "Asia/Manila"}
    assert match_dates.match_date_is_in_the_past("2026-12-31", cfg) is True


def test_invalid_timezone_falls_back_to_utc(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _FixedDateTime)
    cfg = {"match_date_timezone": "Not/AZone"}
    assert match_dates.match_date_is_in_the_past("2026-12-31", cfg) is False


def test_catch_up_wrapper_passes_config(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _FixedDateTime)
    cfg = {"match_date_timezone": "Asia/Manila"}
    assert tb._match_date_is_in_the_past("2026-12-31", cfg) is True


def test_parser_no_year_uses_configured_timezone(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _FixedDateTime)
    text = "Sat, Dec 31, 08:00 PM"
    cfg = {"match_date_timezone": "UTC"}
    assert parser._extract_match_date(text, cfg) == "2026-12-31"


def test_parser_uses_message_date_instead_of_parse_time(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _OneYearLaterDateTime)
    text = "Sat, Dec 31, 08:00 PM"
    cfg = {"match_date_timezone": "UTC"}
    posted = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    assert parser._extract_match_date(text, cfg, posted) == "2026-12-31"


def test_parse_bet_message_uses_message_date(monkeypatch) -> None:
    monkeypatch.setattr(match_dates, "datetime", _OneYearLaterDateTime)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    text = (
        "@bet2invest_bot\n\n"
        "➡️ 🎯 New tip from tiger\n\n"
        "⚽️ Football • 📅 Pre-match\n"
        "🆚 Team A vs Team B\n"
        "🏆 League\n"
        "🕒 Sat, Dec 31, 08:00 PM\n\n"
        "🎯 ML Match : Draw @ 3.50 (1 U)"
    )
    posted = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    parsed = parser.parse_bet_message(text, cfg, message_date=posted)
    assert parsed is not None
    assert parsed["match_date"] == "2026-12-31"
    assert parsed["kickoff_ts"] == datetime(
        2026, 12, 31, 20, 0, tzinfo=timezone.utc
    ).timestamp()


def test_extract_kickoff_ts_12h() -> None:
    text = "🕒 Sat, Dec 5, 08:00 PM\nDraw @ 3.59"
    posted = datetime(2026, 12, 5, 9, 48, tzinfo=timezone.utc)
    ts = parser.extract_kickoff_ts(
        text, {"match_date_timezone": "UTC"}, posted
    )
    assert ts == datetime(
        2026, 12, 5, 20, 0, tzinfo=timezone.utc
    ).timestamp()


def test_extract_kickoff_ts_24h() -> None:
    text = "2025/11/13 20:30\nEmerson Jones -1.5 sets"
    ts = parser.extract_kickoff_ts(text, {"match_date_timezone": "UTC"})
    assert ts == datetime(
        2025, 11, 13, 20, 30, tzinfo=timezone.utc
    ).timestamp()


def test_extract_kickoff_ts_missing_time() -> None:
    assert parser.extract_kickoff_ts("Sat, Dec 5\nDraw @ 3.59") is None


@pytest.mark.parametrize(
    ("tz_name", "expect_past"),
    [
        ("UTC", False),
        ("Asia/Manila", True),
    ],
)
def test_resolver_guard_uses_configured_timezone(
    monkeypatch, tz_name: str, expect_past: bool
) -> None:
    monkeypatch.setattr(match_dates, "datetime", _FixedDateTime)
    resolver.feed_mirror.clear()
    cfg = {
        "allow_live": True,
        "allow_prematch": True,
        "match_date_timezone": tz_name,
    }
    bet = {
        "sport": "Soccer",
        "sportId": 1,
        "home": "Team A",
        "away": "Team B",
        "title": "League",
        "market_type": "ML Match",
        "match_date": "2026-12-31",
    }
    try:
        result = asyncio.run(
            resolver.resolve_event_and_line(
                _EmptyFeedsClient(),
                bet,
                cfg,
                quick_attempts=0,
                quick_delay_seconds=0,
                silent=True,
            )
        )
    finally:
        resolver.feed_mirror.clear()

    assert result is None
    assert bool(bet.get("_no_retry")) is expect_past
    reason = bet.get("_skip_reason") or ""
    assert ("in the past" in reason) is expect_past
