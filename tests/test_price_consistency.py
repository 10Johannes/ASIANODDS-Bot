"""The PlaceBet payload must carry the bookmaker's current price.

GetPlacementInfo returned SBT 3.397 while the feed carried SBT 3.41. SBT rejected
the stale 3.397 quote twice ("Bet not accepted by book"). The payload builder now
prefers the feed price when the two disagree, and puts the best price first so
the pre-placement tolerance check evaluates the price the API will select.
"""
from __future__ import annotations

from telegram_bot.betting import _parse_selected_odds, build_place_bet_payload


def _bet(**overrides):
    bet = {
        "gameId": 123,
        "gameType": "X",
        "marketTypeId": 1,
        "odds_name": "DrawOdds",
        "sportId": 1,
        "market_type": "ml match",
        "stake": 5.0,
        "uuid": "uuid-price",
        "placement_data": [
            {
                "Bookie": "SBT",
                "Odds": 3.397,
                "MinimumAmount": 4,
                "MaximumAmount": 213,
            },
            {
                "Bookie": "POL",
                "Odds": 3.16,
                "MinimumAmount": 2,
                "MaximumAmount": 1689,
            },
        ],
        "feed_bookie_odds": (
            "POL=2.50,2.87,3.16;SBT=2.368,3.216,3.41;BEST=SBT 3.41"
        ),
    }
    bet.update(overrides)
    return bet


def test_feed_price_replaces_stale_placement_quote():
    payload = build_place_bet_payload(_bet())

    assert "SBT:3.41" in payload["bookie_odds"]
    assert "SBT:3.397" not in payload["bookie_odds"]
    assert "POL:3.16" in payload["bookie_odds"]


def test_best_price_is_first_for_the_tolerance_check():
    payload = build_place_bet_payload(_bet())

    assert payload["bookie_odds"].split(",")[0] == "SBT:3.41"
    assert _parse_selected_odds(payload) == 3.41


def test_matching_feed_price_is_left_alone():
    payload = build_place_bet_payload(
        _bet(feed_bookie_odds="POL=2.50,2.87,3.16;SBT=2.368,3.216,3.397")
    )

    assert "SBT:3.397" in payload["bookie_odds"]


def test_missing_feed_string_keeps_the_placement_price():
    payload = build_place_bet_payload(_bet(feed_bookie_odds=None))

    assert "SBT:3.397" in payload["bookie_odds"]


def test_handicap_uses_the_correct_feed_slot():
    payload = build_place_bet_payload(
        _bet(
            gameType="H",
            odds_name="HomeOdds",
            selection_type="home",
            side="home",
            market_type="hdp match",
            placement_data=[
                {
                    "Bookie": "PIN",
                    "Odds": 1.85,
                    "MinimumAmount": 5,
                    "MaximumAmount": 100,
                }
            ],
            feed_bookie_odds="PIN=1.90,2.10;SBT=1.92,2.08;BEST=PIN 1.90",
        )
    )

    assert "PIN:1.9" in payload["bookie_odds"]


def test_a_feed_price_below_tolerance_is_the_checked_price():
    payload = build_place_bet_payload(
        _bet(feed_bookie_odds="POL=2.50,2.87,3.16;SBT=2.368,3.216,3.30")
    )

    # The tolerance check reads the first pair; a 3.30 feed price is correctly
    # visible (and would be skipped against a 3.39 floor).
    assert _parse_selected_odds(payload) == 3.30
