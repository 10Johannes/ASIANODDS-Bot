"""F36 -- market-type -> game-type derivation must have exactly one source.

Run:  python -m pytest tests/test_market_derivation.py

Before F36 the game type was derived independently in three places, and every
copy ended with ``else: game_type = "H"``. An unrecognised market -- "Moneyline
Match", "1X2 Match", a drifted format, an empty string -- therefore became a
**handicap** bet: the wrong market, silently. This file pins the single mapping
(``betting.derive_game_type``), that it returns ``None`` (never a default) for an
unknown market, and that the resolver, ``build_place_bet_payload`` and
``get_placement_info`` all read the same value.

It also pins **M14 = unknown-market-type skip count**, expected to be 0: the
parser emits only six market strings, so no real tip should ever be skipped for
an unknown market. A non-zero M14 means a format drifted and the bot used to make
handicap bets on it.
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

from telegram_bot import betting, resolver  # noqa: E402
from telegram_bot.betting import (  # noqa: E402
    GAME_TYPE_BY_MARKET,
    UnresolvedMarketError,
    build_place_bet_payload,
    derive_game_type,
    derive_odds_name,
    get_placement_info,
)


# The exact set of market_type strings parser.py can emit. Verified against the
# regexes: `bet` captures ML/HDP `(?:Match|Game)` with `\bGame\b -> Match`, the
# totals regexes capture `Total Points (?:Match|Game)` / `Team Total Points
# (?:Match|Game)`, and the French helpers hard-code the remaining set.
PARSER_MARKET_TYPES = {
    "ML Match": "X",
    "ML Set 1": "X",
    "HDP Match": "H",
    "HDP Set 1": "H",
    "Total Points Match": "O",
    "Team Total Points Match": "O",
}

# Wording a future format could plausibly introduce, or that a human would write.
# Each MUST be None -- the pre-fix code made every one a handicap bet.
UNKNOWN_MARKET_TYPES = [
    "Moneyline Match",
    "1X2 Match",
    "ML",
    "HDP",
    "To Win",
    "Handicap",
    "Over/Under",
    "Asian Handicap",
    "ml-match",
    "",
    "   ",
    "\t",
]


def _bet(market_type, selection_type="home", **extra):
    info = {
        "market_type": market_type,
        "selection_type": selection_type,
        "gameId": 42,
        "sportId": 1,
        "marketTypeId": 1,
        "stake": 5,
    }
    info.update(extra)
    return info


class _PlacementClient:
    """Captures the arguments get_placement_info forwards to the API."""

    def __init__(self):
        self.default_bookies = "ALL"
        self.calls = []

    def get_placement_info(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True, "MinStake": 5, "MaxStake": 20}


# ---------------------------------------------------------------------------
# derive_game_type -- the table itself
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("market_type,expected", sorted(PARSER_MARKET_TYPES.items()))
def test_derive_game_type_maps_every_parser_market(market_type, expected):
    assert derive_game_type(market_type) == expected


@pytest.mark.parametrize("market_type,expected", sorted(PARSER_MARKET_TYPES.items()))
def test_derive_game_type_is_case_and_whitespace_insensitive(market_type, expected):
    assert derive_game_type(market_type.lower()) == expected
    assert derive_game_type(market_type.upper()) == expected
    assert derive_game_type(f"  {market_type}  ") == expected


@pytest.mark.parametrize("market_type", UNKNOWN_MARKET_TYPES)
def test_unknown_market_type_is_none_never_handicap(market_type):
    # The point of F36: today each of these was a handicap bet.
    assert derive_game_type(market_type) is None


def test_derive_game_type_none_input_is_none():
    assert derive_game_type(None) is None


def test_derive_game_type_non_string_is_none():
    assert derive_game_type(123) is None
    assert derive_game_type(["ML Match"]) is None


def test_the_table_contains_exactly_the_parser_markets():
    # If a new market is added to the table without a parser path (or vice versa)
    # this fails, forcing the two to stay in step.
    assert set(GAME_TYPE_BY_MARKET) == {m.lower() for m in PARSER_MARKET_TYPES}


@pytest.mark.parametrize("market_type", UNKNOWN_MARKET_TYPES)
def test_unknown_market_types_are_absent_from_the_table(market_type):
    assert market_type.strip().lower() not in GAME_TYPE_BY_MARKET


# ---------------------------------------------------------------------------
# M14 -- no real tip should ever be skipped for an unknown market
# ---------------------------------------------------------------------------
def test_no_parser_market_type_would_be_skipped():
    # M14 == 0 in steady state.
    for market_type in PARSER_MARKET_TYPES:
        assert derive_game_type(market_type) in ("H", "O", "X")


def test_corpus_tips_all_derive_to_a_known_game_type():
    from tests import corpus_spec as spec
    from telegram_bot.config import DEFAULT_CONFIG
    from telegram_bot.parser import parse_bet_message

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}

    unknown = []
    for row in spec.TIPS:
        parsed = parse_bet_message(str(row["message"]), cfg)
        if parsed is None:
            continue
        mt = parsed.get("market_type")
        if derive_game_type(mt) is None:
            unknown.append((row["id"], mt))
    assert unknown == [], f"M14 != 0: unknown market types {unknown!r}"


# ---------------------------------------------------------------------------
# derive_odds_name -- the side -> odds-slot mapping (also de-duplicated)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "selection_type,expected",
    [("home", "HomeOdds"), ("away", "AwayOdds"), ("draw", "DrawOdds")],
)
def test_derive_odds_name_for_moneyline(selection_type, expected):
    assert derive_odds_name("X", _bet("ML Match", selection_type)) == expected


@pytest.mark.parametrize(
    "selection_type,expected", [("home", "HomeOdds"), ("away", "AwayOdds")]
)
def test_derive_odds_name_for_handicap(selection_type, expected):
    assert derive_odds_name("H", _bet("HDP Match", selection_type)) == expected


@pytest.mark.parametrize(
    "selection_type,expected", [("OVER", "OverOdds"), ("UNDER", "UnderOdds")]
)
def test_derive_odds_name_for_totals(selection_type, expected):
    assert derive_odds_name("O", _bet("Total Points Match", selection_type)) == expected


def test_derive_odds_name_totals_prefers_side_key():
    # The parser sets bet_info["side"] for totals; it must win over selection_type.
    info = _bet("Total Points Match", "OVER", side="UNDER")
    assert derive_odds_name("O", info) == "UnderOdds"


# ---------------------------------------------------------------------------
# build_place_bet_payload -- reads the same value, never guesses
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("market_type,expected", sorted(PARSER_MARKET_TYPES.items()))
def test_payload_game_type_matches_the_shared_mapping(market_type, expected):
    payload = build_place_bet_payload(_bet(market_type))
    assert payload["game_type"] == expected
    assert payload["game_type"] == derive_game_type(market_type)


def test_payload_prefers_the_resolver_value_when_present():
    # The resolver stores gameType; the payload must use it rather than re-derive.
    info = _bet("ML Match")
    info["gameType"] = "H"
    assert build_place_bet_payload(info)["game_type"] == "H"


@pytest.mark.parametrize(
    "market_type,is_full_time",
    [
        ("ML Match", 1),
        ("HDP Match", 1),
        ("Total Points Match", 1),
        ("ML Set 1", 0),
        ("HDP Set 1", 0),
    ],
)
def test_payload_is_full_time(market_type, is_full_time):
    assert build_place_bet_payload(_bet(market_type))["is_full_time"] == is_full_time


@pytest.mark.parametrize("market_type", UNKNOWN_MARKET_TYPES)
def test_payload_rejects_unknown_market(market_type):
    with pytest.raises(UnresolvedMarketError):
        build_place_bet_payload(_bet(market_type))


def test_payload_rejects_a_known_market_with_a_bogus_game_type():
    # Defence in depth: even an explicit-but-invalid gameType must fail closed.
    info = _bet("HDP Match")
    info["gameType"] = "Q"
    with pytest.raises(UnresolvedMarketError):
        build_place_bet_payload(info)


# ---------------------------------------------------------------------------
# get_placement_info -- same mapping
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("market_type,expected", sorted(PARSER_MARKET_TYPES.items()))
def test_placement_info_uses_the_shared_mapping(market_type, expected):
    client = _PlacementClient()
    get_placement_info(client, _bet(market_type))
    assert len(client.calls) == 1
    assert client.calls[0]["game_type"] == expected
    assert client.calls[0]["game_type"] == derive_game_type(market_type)


@pytest.mark.parametrize("market_type", UNKNOWN_MARKET_TYPES)
def test_placement_info_rejects_unknown_market_before_any_api_call(market_type):
    client = _PlacementClient()
    with pytest.raises(UnresolvedMarketError):
        get_placement_info(client, _bet(market_type))
    assert client.calls == []


# ---------------------------------------------------------------------------
# One source -- the resolver must share the function, not copy the logic
# ---------------------------------------------------------------------------
def test_resolver_shares_the_single_mapping():
    assert resolver.derive_game_type is betting.derive_game_type
    assert resolver.derive_odds_name is betting.derive_odds_name


def test_resolver_defines_no_private_market_table():
    assert not hasattr(resolver, "GAME_TYPE_BY_MARKET")


def test_resolver_source_skips_an_unknown_market():
    """The resolver must branch on ``None`` and skip, not default to Handicap.

    ``resolve_event_and_line`` cannot be driven to the market-derivation point
    without a full fixture lookup, so this pins the decision structurally: the
    shared function is called and its ``None`` result is handled with a refusal
    that carries a reason. To keep this from being a pure string lock, the
    expectation is expressed as an ``ast`` fact about the module.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(resolver))

    def _called_name(value):
        if isinstance(value, ast.Call):
            func = value.func
            if isinstance(func, ast.Name):
                return func.id
            if isinstance(func, ast.Attribute):
                return func.attr
        return None

    # Find: <sink> = derive_game_type(<...market_type...>)  and require exactly one.
    derives = [
        _called_name(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and _called_name(node.value) == "derive_game_type"
    ]
    assert derives == ["derive_game_type"], "resolver must derive once via the shared fn"

    source = inspect.getsource(resolver)
    assert "if game_type is None:" in source, "resolver must branch on the unknown case"
    assert "_skip_reason" in source, "the refusal must carry a reason"
    assert "return None" in source, "the unknown case must skip (return None)"


def test_the_regression_assertion():
    """derive_game_type(mt) == payload["game_type"] for every parser market.

    This is the single assertion the plan asks for; it would have caught F36 at
    test time because the two derivations could then disagree.
    """
    for market_type, expected in PARSER_MARKET_TYPES.items():
        assert derive_game_type(market_type) == expected
        assert build_place_bet_payload(_bet(market_type))["game_type"] == expected
        assert resolver.derive_game_type(market_type) == expected
