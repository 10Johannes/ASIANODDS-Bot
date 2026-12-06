"""F19 -- one sportId fallback table, shared by the parser and the commands.

Run:  python -m pytest tests/test_sport_ids.py

The parser (tip ingestion, on the placement path) and the /sports and /leagues
commands both resolve a sport name to an AsianOdds ``sportId`` (SportsType). Before
F19 they used different hard-coded fallbacks -- tennis 3 vs 33, soccer 1 vs 29,
basketball 2 vs 4 -- and the fallback is used exactly when the live GetSports
lookup has already failed, i.e. the one moment a wrong id is silently adopted. A
basketball fallback of 2 where the platform means 4 places basketball bets against
a different sport entirely.

Both paths now read ``config.SPORT_ID_FALLBACKS``. These tests force the API lookup
to fail so the fallback path is the one exercised, and assert the parser and the
command agree name for name -- including end-to-end through a parsed tip.
"""
from __future__ import annotations
import copy

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import parser, telegram_bot  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG, SPORT_ID_FALLBACKS  # noqa: E402
from telegram_bot.parser import parse_bet_message  # noqa: E402


class _NoSportsClient:
    """GetSports fails, so every lookup falls through to the fallback table."""

    def __init__(self):
        self.calls = 0

    def get_sports(self):
        self.calls += 1
        raise RuntimeError("GetSports unavailable")


class _SportsClient:
    """GetSports succeeds and reports a non-fallback Tennis id."""

    def get_sports(self):
        return {"Result": {"Sports": [{"SportsName": "Tennis", "SportsType": 77}]}}


@pytest.fixture(autouse=True)
def _reset_sport_caches():
    telegram_bot._API_SPORT_ID_CACHE = {}
    parser.set_runtime_api_sport_ids({})
    yield
    telegram_bot._API_SPORT_ID_CACHE = {}
    parser.set_runtime_api_sport_ids({})


# (parser sport name, command sport name, expected id)
SPORT_ALIASES = [
    ("Tennis", "tennis", 3),
    ("Soccer", "soccer", 1),
    ("Soccer", "football", 1),
    ("Basketball", "basketball", 2),
]

NO_FALLBACK_SPORTS = [
    ("Rugby Union", "rugby union"),
    ("Rugby Union", "rugbyunion"),
    ("Rugby Union", "rugby_union"),
]


def test_fallback_table_has_the_expected_values():
    assert SPORT_ID_FALLBACKS == {
        "tennis": 3,
        "soccer": 1,
        "football": 1,
        "basketball": 2,
    }


@pytest.mark.parametrize("parser_name,command_name,expected", SPORT_ALIASES)
def test_parser_and_command_agree_on_the_fallback(parser_name, command_name, expected):
    parser_id = parser._api_sport_id(parser_name)
    command_id = telegram_bot._get_sport_id(_NoSportsClient(), command_name)
    assert parser_id == expected
    assert command_id == expected
    assert parser_id == command_id


@pytest.mark.parametrize("parser_name,command_name", NO_FALLBACK_SPORTS)
def test_rugby_has_no_fallback_on_either_path(parser_name, command_name):
    # No safe default exists: GetSports must supply it.
    assert parser._api_sport_id(parser_name) is None
    assert telegram_bot._get_sport_id(_NoSportsClient(), command_name) is None


def test_unknown_sport_has_no_id_on_either_path():
    assert not telegram_bot._get_sport_id(_NoSportsClient(), "cricket")
    assert not parser._api_sport_id("Cricket")


def test_explicit_command_fallback_still_wins():
    assert telegram_bot._get_sport_id(_NoSportsClient(), "tennis", 99) == 99


def test_live_api_value_wins_over_the_fallback():
    assert telegram_bot._get_sport_id(_SportsClient(), "tennis") == 77


def test_runtime_map_overrides_the_fallback_in_the_parser():
    parser.set_runtime_api_sport_ids({"tennis": 88})
    assert parser._api_sport_id("Tennis") == 88


def test_parser_merges_the_runtime_map_when_a_map_is_passed():
    parser.set_runtime_api_sport_ids({"tennis": 88})
    # An explicit map that lacks tennis still sees the runtime fallback.
    assert parser._api_sport_id("Tennis", {}) == 88
    # An explicit map wins: the caller is responsible for merging the runtime map
    # on top, which is exactly what parse_bet_message does before calling this.
    assert parser._api_sport_id("Tennis", {"tennis": 5}) == 5


# ---------------------------------------------------------------------------
# End-to-end: a real parsed tip lands on the same id the command uses
# ---------------------------------------------------------------------------
def _officialplay(emoji, sport_word, home, away, title, line):
    return (
        "\u27a1\ufe0f \U0001f3af New tip from OfficialPlay\n"
        "\n"
        f"{emoji} {sport_word} \u2022 \U0001f4c5 Pre-match\n"
        f"\U0001f19a {home} vs {away}\n"
        f"\U0001f3c6 {title}\n"
        "\U0001f552 Sat, Aug 15, 02:00 PM\n"
        "\n"
        f"{line}"
    )


def _cfg():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}
    return cfg


@pytest.mark.parametrize(
    "sport_word,emoji,command_name,expected",
    [
        ("Tennis", "\U0001f3be", "tennis", 3),
        ("Soccer", "\u26bd", "soccer", 1),
        ("Basketball", "\U0001f3c0", "basketball", 2),
    ],
)
def test_parsed_tip_sport_id_matches_the_command_fallback(
    sport_word, emoji, command_name, expected
):
    msg = _officialplay(
        emoji, sport_word, "Team A", "Team B", "League",
        "ML Match : Team A @ 1.91 (1 U)",
    )
    parsed = parse_bet_message(msg, _cfg())
    assert parsed is not None, f"{sport_word} tip must parse"
    assert parsed["sport"] == sport_word
    assert parsed["sportId"] == expected
    assert parsed["sportId"] == telegram_bot._get_sport_id(
        _NoSportsClient(), command_name
    )
    assert parsed["sportId"] == SPORT_ID_FALLBACKS.get(command_name)


def test_rugby_tip_is_refused_when_the_api_does_not_list_it():
    msg = _officialplay(
        "\U0001f3c9", "Rugby Union", "Team A", "Team B", "Six Nations",
        "ML Match : Team A @ 1.91 (1 U)",
    )
    assert parse_bet_message(msg, _cfg()) is None
