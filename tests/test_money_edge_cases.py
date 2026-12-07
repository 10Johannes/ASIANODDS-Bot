"""Focused regression tests for the money-path edge cases in the remediation plan.

Every test uses the shared socket guard (tests/conftest.py) plus local in-memory
clients/fixtures: no test here can reach the live bookmaker or place a real bet.

Covered:
* FIX-04  tennis (Games)/(Sets) is a hard unit boundary in every resolver pass
* FIX-13  malformed 1X2 slot, unknown side, non-finite line, 429 fallback,
          bounded poll-lock wait, opt-in PlaceBet response dump
* FIX-08  flat Result.BetPlacementReference is canonical in both readers
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Dict, List, Optional

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from telegram_bot import betting, config as config_module  # noqa: E402
from telegram_bot import feed_mirror, resolver, validation  # noqa: E402
from telegram_bot.betting import (  # noqa: E402
    UnresolvedSelectionError,
    derive_odds_name,
    extract_placement_reference,
    is_bet_submitted_ao,
)


_CONFIG: Dict[str, Any] = {
    "allow_live": True,
    "allow_prematch": True,
    "bettype_by_sport": {},
    "allow_league_mismatch_fallback": True,
}


@pytest.fixture(autouse=True)
def _clean_mirror():
    feed_mirror.clear()
    yield
    feed_mirror.clear()


def _match_game(
    home: str,
    away: str,
    match_id: int,
    game_id: int,
    league: str,
    *,
    odds_1x2: str = "",
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "MatchId": match_id,
        "GameId": game_id,
        "LeagueId": 10,
        "LeagueName": league,
        "IsLive": 0,
        "HomeTeam": {"Name": home},
        "AwayTeam": {"Name": away},
    }
    if odds_1x2:
        row["FullTimeOneXTwo"] = {"BookieOdds": odds_1x2}
    return row


def _seed_mirror(sport_id: int, rows: List[Dict[str, Any]]) -> None:
    for market in (0, 1, 2):
        feed_mirror.merge_feeds(
            sport_id,
            market,
            {"Result": {"Sports": [{"MatchGames": list(rows)}]}},
        )


class _ResolverClient:
    """Mirror-first client: never opens a socket; records placement lookups."""

    def __init__(self) -> None:
        self.feed_calls: List[Dict[str, Any]] = []
        self.placement_calls: List[Dict[str, Any]] = []

    async def get_feeds(self, **kwargs: Any) -> Dict[str, Any]:
        self.feed_calls.append(kwargs)
        return {"Result": {"Sports": []}}

    def get_placement_info(self, **kwargs: Any) -> Dict[str, Any]:
        self.placement_calls.append(kwargs)
        return {
            "Result": {
                "OddsPlacementData": [
                    {"Bookie": "PIN", "Price": 1.80, "Rejected": False}
                ]
            }
        }


def _resolve(bet: Dict[str, Any], client: _ResolverClient):
    return asyncio.run(
        resolver.resolve_event_and_line(client, bet, _CONFIG, silent=True)
    )


class _NoPlacementClient(_ResolverClient):
    """Let GetPlacementInfo return no rows so the feed-selected price survives."""

    def get_placement_info(self, **kwargs: Any) -> Dict[str, Any]:
        self.placement_calls.append(kwargs)
        return {"Result": {"OddsPlacementData": []}}


def _draw_or_away_tip(selection_type: str, odds: float) -> Dict[str, Any]:
    return {
        "sport": "Soccer",
        "sportId": 1,
        "home": "Fiorentina",
        "away": "Cagliari",
        "title": "Italy - Serie A",
        "market_type": "ML Match",
        "selection": "Draw" if selection_type == "draw" else "Cagliari",
        "selection_type": selection_type,
        "side": selection_type,
        "handicap": None,
        "odds": odds,
        "stake": 15.0,
        "match_date": "2099-01-01",
    }


# Documented order is Home, Away, Draw. The third BEST slot is the draw.
_ONE_X_TWO = (
    "PIN=1.763,4.80,3.93;SBT=1.768,4.841,3.876;"
    "BEST=SBT 1.768,3ET 4.92,3ET 3.93"
)


def test_1x2_draw_reads_the_third_slot_not_the_away_slot() -> None:
    _seed_mirror(
        1,
        [
            _match_game(
                "Fiorentina",
                "Cagliari",
                111,
                222,
                "Italy - Serie A",
                odds_1x2=_ONE_X_TWO,
            )
        ],
    )
    bet = _draw_or_away_tip("draw", 3.97)

    _resolve(bet, _NoPlacementClient())

    assert bet.get("api_odds") == 3.93
    assert bet.get("preferred_bookie") == "3ET"


def test_1x2_away_reads_the_second_slot() -> None:
    _seed_mirror(
        1,
        [
            _match_game(
                "Fiorentina",
                "Cagliari",
                111,
                222,
                "Italy - Serie A",
                odds_1x2=_ONE_X_TWO,
            )
        ],
    )
    bet = _draw_or_away_tip("away", 4.92)

    _resolve(bet, _NoPlacementClient())

    assert bet.get("api_odds") == 4.92
    assert bet.get("preferred_bookie") == "3ET"


# ---------------------------------------------------------------------------
# FIX-04: tennis unit is a hard constraint, not a search hint
# ---------------------------------------------------------------------------


def test_games_tip_with_only_sets_rows_is_a_retryable_skip() -> None:
    _seed_mirror(3, [
        _match_game(
            "Alcaraz (Sets)", "Sinner (Sets)", 1, 101, "ATP Madrid",
            odds_1x2="PIN=1.50,2.10;BEST=PIN 1.50,PIN 2.10,",
        )
    ])
    client = _ResolverClient()
    bet = {
        "home": "Alcaraz (Games)",
        "away": "Sinner (Games)",
        "sportId": 3,
        "market_type": "ML Match",
        "preferred_resulting_unit": "Games",
        "selection_type": "home",
    }

    assert _resolve(bet, client) is None
    assert client.placement_calls == [], "must never price/place the other unit"
    reason = (bet.get("_skip_reason") or "").lower()
    assert "unit" in reason, bet.get("_skip_reason")
    assert not bet.get("_no_retry"), "a later Games row may appear: retryable skip"


def test_league_fallback_preserves_the_games_unit() -> None:
    # Both rows share the same stripped player pair, so a unit-relaxed fallback
    # would group them and pick the first (Sets) row by feed order.
    _seed_mirror(3, [
        _match_game(
            "Alcaraz (Sets)", "Sinner (Sets)", 1, 101, "ATP Rome",
            odds_1x2="PIN=1.50,2.10;BEST=PIN 1.50,PIN 2.10,",
        ),
        _match_game(
            "Alcaraz (Games)", "Sinner (Games)", 2, 201, "ATP Rome",
            odds_1x2="PIN=1.80,1.95;BEST=PIN 1.80,PIN 1.95,",
        ),
    ])
    client = _ResolverClient()
    bet = {
        "home": "Alcaraz (Games)",
        "away": "Sinner (Games)",
        "title": "ATP Geneva",  # no feed league matches -> fallback pass
        "sportId": 3,
        "market_type": "ML Match",
        "preferred_resulting_unit": "Games",
        "selection_type": "home",
    }

    resolved = _resolve(bet, client)
    assert resolved is not None
    assert bet["gameId"] == 201, "league fallback must price the Games line"
    assert "(Games)" in bet["ao_home"]
    assert bet["api_odds"] == 1.80, "odds came from the wrong unit row"


def test_final_verifier_compares_unit_tags_before_stripping_them() -> None:
    message = resolver.verify_resolved_players({
        "home": "Alcaraz (Games)",
        "away": "Sinner (Games)",
        "ao_home": "Alcaraz (Sets)",
        "ao_away": "Sinner (Sets)",
        "preferred_resulting_unit": "Games",
        "gameId": 101,
    })
    assert message and "unit" in message.lower()
    assert resolver.verify_resolved_players({
        "home": "Alcaraz (Games)",
        "away": "Sinner (Games)",
        "ao_home": "Alcaraz (Games)",
        "ao_away": "Sinner (Games)",
        "preferred_resulting_unit": "Games",
        "gameId": 201,
    }) is None


# ---------------------------------------------------------------------------
# FIX-13: fail closed on unresolvable prices/sides/lines
# ---------------------------------------------------------------------------


def test_unknown_selection_type_is_not_defaulted_to_away() -> None:
    for game_type, selection in (("X", "sideways"), ("H", "draw"), ("O", "MIDDLE")):
        with pytest.raises(UnresolvedSelectionError):
            derive_odds_name(game_type, {"selection_type": selection})
    # Absent selection is legacy-compatible; the resolver derives it from names.
    assert derive_odds_name("X", {}) == "AwayOdds"
    assert derive_odds_name("O", {}) == "OverOdds"


def test_resolver_refuses_an_unknown_selection_before_any_placement() -> None:
    _seed_mirror(1, [
        _match_game(
            "Roma", "Lazio", 1, 101, "Serie A",
            odds_1x2="PIN=2.10,3.30,3.40;BEST=PIN 2.10,PIN 3.30,PIN 3.40",
        )
    ])
    client = _ResolverClient()
    bet = {
        "home": "Roma", "away": "Lazio", "sportId": 1,
        "market_type": "ML Match", "selection_type": "sideways",
    }
    assert _resolve(bet, client) is None
    assert client.placement_calls == []
    assert "selection" in (bet.get("_skip_reason") or "").lower()


@pytest.mark.parametrize("raw", [float("nan"), float("inf"), "-Infinity", "nan", "  "])
def test_non_finite_line_values_are_not_comparable(raw: Any) -> None:
    assert validation._line_value(raw) is None
    assert validation._line_value(2.5) == 2.5
    assert validation._line_value("-1.5") == -1.5


def test_429_feed_rate_limit_does_not_mark_tip_odds_as_verified(caplog) -> None:
    class RateLimitedClient:
        async def get_feeds(self, **kwargs: Any) -> Dict[str, Any]:
            raise RuntimeError("HTTP 429 Too Many Requests")

    bet = {
        "sportId": 1, "matchId": 77, "home": "Roma", "away": "Lazio",
        "handicap": -1.5, "odds": 1.90,
    }
    with caplog.at_level("WARNING"):
        assert asyncio.run(validation.enrich_from_odds(RateLimitedClient(), bet)) is False
    assert bet.get("_odds_unverified") is True
    assert "api_odds" not in bet
    assert "bookie_odds" not in bet
    assert bet["handicap"] == -1.5 and bet["odds"] == 1.90
    assert any("429" in record.message for record in caplog.records)


def test_missing_draw_slot_does_not_block_away_selection() -> None:
    # Feed order is Home, Away, Draw. The empty third slot is the draw; an away
    # selection still reads the valid second slot and must not be skipped.
    _seed_mirror(1, [
        _match_game(
            "Roma", "Lazio", 1, 101, "Serie A",
            odds_1x2="PIN=2.10,3.30,;BEST=PIN 2.10,PIN 3.30,",
        )
    ])
    bet = {
        "home": "Roma", "away": "Lazio", "sportId": 1,
        "market_type": "ML Match", "selection_type": "away",
        "odds": 3.30, "stake": 15.0, "match_date": "2099-01-01",
    }
    _resolve(bet, _NoPlacementClient())
    assert bet.get("api_odds") == 3.30
    assert bet.get("preferred_bookie") == "PIN"
    assert "1X2 away" not in (bet.get("_skip_reason") or "")


def test_missing_draw_slot_fails_closed_for_draw_selection() -> None:
    _seed_mirror(1, [
        _match_game(
            "Roma", "Lazio", 1, 101, "Serie A",
            odds_1x2="PIN=2.10,3.30,;BEST=PIN 2.10,PIN 3.30,",
        )
    ])
    client = _ResolverClient()
    bet = {
        "home": "Roma", "away": "Lazio", "sportId": 1,
        "market_type": "ML Match", "selection_type": "draw",
        "odds": 3.30, "stake": 15.0, "match_date": "2099-01-01",
    }
    assert _resolve(bet, client) is None
    assert client.placement_calls == []
    assert "1X2 draw" in (bet.get("_skip_reason") or "")
    assert bet.get("api_odds") is None


def test_tennis_two_way_ml_still_uses_slot_one_for_away() -> None:
    # Tennis ML legitimately has no draw slot; the documented third slot is
    # bookie-only. That must remain a 2-way market, not a fail-closed skip.
    _seed_mirror(3, [
        _match_game(
            "Alcaraz", "Sinner", 1, 101, "ATP Madrid",
            odds_1x2="PIN=1.50,2.10;BEST=PIN 1.50,PIN 2.10,PIN ",
        )
    ])
    class FeedOddsOnlyClient(_ResolverClient):
        def get_placement_info(self, **kwargs: Any) -> Dict[str, Any]:
            self.placement_calls.append(kwargs)
            return {"Result": {"OddsPlacementData": []}}

    client = FeedOddsOnlyClient()
    bet = {
        "home": "Alcaraz", "away": "Sinner", "sportId": 3,
        "market_type": "ML Match", "selection_type": "away",
    }
    # No placeable odds -> resolver skips, but the feed-derived price must have
    # come from slot 1 (away), not slot 0 (home) or slot 1 (draw in 3-way).
    assert _resolve(bet, client) is None
    assert bet["api_odds"] == 2.10
    assert client.placement_calls[0]["odds_name"] == "AwayOdds"


# ---------------------------------------------------------------------------
# FIX-13: bounded lock wait + opt-in response dump
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def perf_counter(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


def test_reference_poll_lock_wait_respects_deadline(monkeypatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(betting, "time", clock)
    # Simulate another poll owning the reference lock indefinitely.
    monkeypatch.setattr(betting, "_acquire_reference_poll", lambda ref: False)

    class NoNetworkClient:
        calls = 0

    client = NoNetworkClient()
    outcome, row = betting.wait_for_bet_acceptance(
        client, "REF-1", poll_interval_seconds=5.0, max_wait_seconds=0.35
    )
    assert outcome == "timeout" and row is None
    assert clock.now <= 0.35 + 1e-9, clock.now
    assert client.calls == 0


def test_debug_placebet_response_write_is_opt_in(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    class Client:
        def place_bet(self, **kwargs: Any) -> Dict[str, Any]:
            return {"Code": 0, "Result": {"BetPlacementReference": "REF"}}

    bet = {
        "gameId": 42, "sportId": 1, "market_type": "ML Match",
        "selection_type": "home", "stake": 5,
    }
    dump = tmp_path / "debug_placebet_response.json"

    monkeypatch.setattr(config_module, "load_config", lambda: {"debug_placebet_response": False})
    betting.place_bet(Client(), bet)
    assert not dump.exists(), "diagnostic dump must be explicitly enabled"

    monkeypatch.setattr(config_module, "load_config", lambda: {"debug_placebet_response": True})
    betting.place_bet(Client(), bet)
    saved = json.loads(dump.read_text(encoding="utf-8"))
    assert set(saved) == {"payload", "response"}
    assert saved["payload"]["game_type"] == "X"


# ---------------------------------------------------------------------------
# FIX-08: flat BetPlacementReference is canonical; nested stays compatible
# ---------------------------------------------------------------------------


def test_flat_placebet_reference_is_canonical_in_both_readers() -> None:
    flat: Dict[str, Any] = {
        "Code": 0,
        "Result": {"BetPlacementReference": "3f9c1b2a-abcdef-0001"},
    }
    assert is_bet_submitted_ao(flat) is True
    assert extract_placement_reference(flat) == "3f9c1b2a-abcdef-0001"

    nested: Dict[str, Any] = {
        "Code": 0,
        "Result": {
            "PlacementData": [{
                "PlacedSuccessfully": True,
                "ReturnCode": 0,
                "BetPlacementReference": "3f9c1b2a-abcdef-0001",
            }]
        },
    }
    assert is_bet_submitted_ao(nested) is True
    assert extract_placement_reference(nested) == "3f9c1b2a-abcdef-0001"

    rejected = json.loads(json.dumps(nested))
    rejected["Result"]["BetPlacementReference"] = "3f9c1b2a-abcdef-0001"
    rejected["Result"]["PlacementData"][0]["Rejected"] = True
    assert is_bet_submitted_ao(rejected) is False
    assert extract_placement_reference(rejected) == "3f9c1b2a-abcdef-0001"
