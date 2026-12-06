"""A side market must never masquerade as the main fixture.

AsianOdds exposes derivatives such as "No. of Bookings" as their own MatchIds,
and tags the team names with that suffix. The resolver strips the suffix before
name matching, so the derivative filter has to run on the RAW feed names: once
the suffix is gone, the row looks exactly like the real match and would be
accepted (this is how a draw tip could be placed on a bookings market).
"""
from __future__ import annotations

import pytest

from telegram_bot import resolver


def _row(home: str, away: str, match_id: int) -> dict:
    return {
        "HomeTeam": {"Name": home},
        "AwayTeam": {"Name": away},
        "LeagueName": "Spain - La Liga",
        "IsLive": 0,
        "MatchId": match_id,
        "LeagueId": 1,
    }


BET = {
    "home": "Osasuna",
    "away": "Elche",
    "title": "Spain - La Liga",
    "preferred_resulting_unit": None,
}


@pytest.mark.parametrize(
    "suffix",
    ["No. of Bookings", "No. of Corners", "Team Totals"],
)
def test_candidate_filter_rejects_derivative_rows(suffix: str) -> None:
    rows = [
        _row(f"Osasuna - {suffix}", f"Elche - {suffix}", 581248369),
        _row("Osasuna", "Elche", 123),
    ]

    candidates, _, _ = resolver._candidate_filter(
        rows,
        BET,
        bet_title="Spain - La Liga",
        effective_allow_live=True,
        allow_prematch=True,
        is_qualifying_tip=False,
        allow_live_qualifying=False,
        apply_league_filter=True,
        apply_unit_filter=True,
        prematch_sets_skip_reason=True,
    )

    assert [c["MatchId"] for c in candidates] == [123]


@pytest.mark.parametrize(
    "suffix",
    ["No. of Bookings", "No. of Corners", "Team Totals"],
)
def test_collect_matching_games_rejects_derivative_rows(suffix: str) -> None:
    sport_data = {
        "MatchGames": [
            _row(f"Osasuna - {suffix}", f"Elche - {suffix}", 581248369),
            _row("Osasuna", "Elche", 123),
        ]
    }

    games = resolver._collect_matching_games_for_bet(
        sport_data,
        BET,
        "Spain - La Liga",
        allow_live=True,
        allow_prematch=True,
    )

    assert [g["MatchId"] for g in games] == [123]


def test_derivative_filter_needs_the_raw_suffix() -> None:
    """Pin the call-order invariant the two tests above protect.

    It is not enough for the filter to exist: it must see the suffix before
    ``_name_for_matching`` / ``_strip_api_team_name`` erases it.
    """
    raw = ("Osasuna - No. of Bookings", "Elche - No. of Bookings")
    assert resolver._is_derivative_market_event(*raw) is True

    stripped = tuple(resolver._strip_api_team_name(name) for name in raw)
    assert resolver._is_derivative_market_event(*stripped) is False
