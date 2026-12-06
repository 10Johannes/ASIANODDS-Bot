"""FIX-07/FIX-08: pin the documented AWA request/response contract.

Every call is made through ``FakeSession``/``FakeResponse``. The autouse socket
guard in ``tests/conftest.py`` remains in force, so a regression that bypasses
the fake transport fails instead of reaching the bookmaker.
"""
from __future__ import annotations

import pytest

from tests.fakes import FakeResponse, FakeSession
from telegram_bot.api import AsianOddsClient, extract_bet_placement_reference


def _authed(session: FakeSession | None = None) -> AsianOddsClient:
    session = session or FakeSession()
    client = AsianOddsClient(
        username="test-user",
        password="test-pass",
        session=session,
        one_shot_session=session,
    )
    client._ao_token = "fake-token"
    client._ao_key = "fake-key"
    client._service_url = "https://fake.local/api"
    client._is_registered = True
    client._last_activity = float("inf")
    return client


def _json(call: dict) -> dict:
    return call["kwargs"].get("json") or {}


def _params(call: dict) -> dict:
    return call["kwargs"].get("params") or {}


@pytest.mark.parametrize(
    "method_name",
    ["get_bet_by_reference", "get_bet_by_reference_result"],
)
def test_reference_lookup_sends_exact_bet_reference_param(method_name: str) -> None:
    session = FakeSession().route(
        "GetBetByReference",
        FakeResponse({"Code": 0, "Data": {"Status": "ACCEPTED"}}),
    )
    client = _authed(session)

    getattr(client, method_name)("BPR-42")

    call = session.calls_to("GetBetByReference")[0]
    assert call["url"].endswith("/GetBetByReference")
    assert _params(call) == {"betReference": "BPR-42"}
    assert "reference" not in _params(call)


def test_get_bet_history_summary_sends_date_and_optional_bookies() -> None:
    session = FakeSession().route(
        "GetBetHistorySummary",
        FakeResponse({"Code": 0, "Data": []}),
    )
    client = _authed(session)

    client.get_bet_history_summary(date="01/02/2026", bookies="ISN,SBO")
    client.get_bet_history_summary(date="01/03/2026")

    calls = session.calls_to("GetBetHistorySummary")
    assert [call["url"].rsplit("/", 1)[-1] for call in calls] == [
        "GetBetHistorySummary",
        "GetBetHistorySummary",
    ]
    assert _params(calls[0]) == {"date": "01/02/2026", "bookies": "ISN,SBO"}
    assert _params(calls[1]) == {"date": "01/03/2026"}
    for call in calls:
        assert "fromDate" not in _params(call)
        assert "toDate" not in _params(call)


def test_get_history_statement_preserves_uppercase_all() -> None:
    session = FakeSession().route(
        "GetHistoryStatement",
        FakeResponse({"Code": 0, "Data": []}),
    )
    client = _authed(session)

    client.get_history_statement(
        from_date="01/01/2026",
        to_date="01/31/2026",
        bookies="ALL",
    )

    params = _params(session.calls_to("GetHistoryStatement")[0])
    assert params["bookies"] == "ALL"
    assert params["from"] == "01/01/2026"
    assert params["to"] == "01/31/2026"


def test_get_placement_info_default_timeout_is_60_and_fields_are_documented() -> None:
    session = FakeSession().route(
        "GetPlacementInfo",
        FakeResponse({"Code": 0, "Result": {"OddsPlacementData": []}}),
    )
    client = _authed(session)

    client.get_placement_info(
        game_id=7,
        game_type="H",
        is_full_time=1,
        bookies="ISN",
        market_type_id=0,
        odds_name="HomeOdds",
        sports_type=1,
    )

    call = session.calls_to("GetPlacementInfo")[0]
    body = _json(call)
    assert set(body) == {
        "GameId",
        "GameType",
        "IsFullTime",
        "Bookies",
        "MarketTypeId",
        "OddsFormat",
        "OddsName",
        "SportsType",
        "Timeout",
    }
    assert body["Timeout"] == 60
    # The HTTP read deadline must cover the documented server-side wait.
    assert call["kwargs"]["timeout"][1] >= 60


def test_get_placement_info_timeout_override_is_sent_and_honoured() -> None:
    session = FakeSession().route(
        "GetPlacementInfo",
        FakeResponse({"Code": 0, "Result": {"OddsPlacementData": []}}),
    )
    client = _authed(session)

    client.get_placement_info(
        game_id=7,
        game_type="H",
        is_full_time=1,
        bookies="ISN",
        market_type_id=0,
        odds_name="HomeOdds",
        sports_type=1,
        timeout=75,
    )

    call = session.calls_to("GetPlacementInfo")[0]
    assert _json(call)["Timeout"] == 75
    assert call["kwargs"]["timeout"][1] >= 75


def _place_kwargs(**overrides):
    kwargs = {
        "game_id": 7,
        "game_type": "H",
        "is_full_time": 1,
        "market_type_id": 0,
        "odds_name": "HomeOdds",
        "sports_type": 1,
        "bookie_odds": "ISN:-0.84,SBO:-0.75",
        "amount": 5.0,
    }
    kwargs.update(overrides)
    return kwargs


def test_place_bet_sends_exact_documented_fields() -> None:
    session = FakeSession().route(
        "PlaceBet",
        FakeResponse({"Code": 0, "Result": {"BetPlacementReference": "BPR-1", "Message": "ok"}}),
    )
    client = _authed(session)

    client.place_bet(**_place_kwargs(place_bet_id="attempt-1"))

    body = _json(session.calls_to("PlaceBet")[0])
    assert set(body) == {
        "GameId",
        "GameType",
        "IsFullTime",
        "MarketTypeId",
        "OddsFormat",
        "OddsName",
        "SportsType",
        "BookieOdds",
        "Amount",
        "PlaceBetId",
    }
    assert body["PlaceBetId"] == "attempt-1"
    assert body["BookieOdds"] == "ISN:-0.84,SBO:-0.75"
    assert body["Amount"] == 5.0


def test_place_bet_omits_empty_place_bet_id() -> None:
    session = FakeSession().route(
        "PlaceBet",
        FakeResponse({"Code": 0, "Result": {"BetPlacementReference": "BPR-1"}}),
    )
    client = _authed(session)

    client.place_bet(**_place_kwargs(place_bet_id=""))

    assert "PlaceBetId" not in _json(session.calls_to("PlaceBet")[0])


def test_place_bet_rejects_place_bet_id_longer_than_40_chars() -> None:
    session = FakeSession()
    client = _authed(session)

    with pytest.raises(ValueError, match="40"):
        client.place_bet(**_place_kwargs(place_bet_id="x" * 41))

    assert session.calls_to("PlaceBet") == []


def test_flat_documented_place_bet_success_is_accepted() -> None:
    payload = {
        "Code": 0,
        "Result": {"BetPlacementReference": "BPR-FLAT", "Message": "accepted"},
    }
    session = FakeSession().route("PlaceBet", FakeResponse(payload))
    client = _authed(session)

    result = client.place_bet(**_place_kwargs())

    assert result == payload
    assert extract_bet_placement_reference(result) == "BPR-FLAT"


def test_nested_place_bet_compatibility_is_still_accepted() -> None:
    payload = {
        "Code": 0,
        "Result": {
            "PlacementData": [
                {
                    "PlacedSuccessfully": True,
                    "ReturnCode": 0,
                    "BetPlacementReference": "BPR-NESTED",
                }
            ]
        },
    }
    session = FakeSession().route("PlaceBet", FakeResponse(payload))
    client = _authed(session)

    result = client.place_bet(**_place_kwargs())

    assert result == payload
    assert extract_bet_placement_reference(result) == "BPR-NESTED"
