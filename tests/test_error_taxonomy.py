"""FIX-09: documented AWA codes must carry semantic meaning, not generic errors.

Uses the fake transport only; the repository's autouse socket guard guarantees
that no code path here can contact the live bookmaker.
"""
from __future__ import annotations

import pytest

from tests.fakes import FakeResponse, FakeSession
from telegram_bot import api as api_module
from telegram_bot.api import (
    ERROR_AUTH,
    ERROR_EMPTY_HISTORY,
    ERROR_INFO,
    ERROR_REJECT,
    ERROR_RETRY,
    ERROR_UNKNOWN,
    ERROR_WAIT,
    AsianOddsClient,
    AsianOddsEmptyHistoryError,
    AsianOddsRejectedError,
    AsianOddsRetryError,
    AsianOddsUnknownError,
    AsianOddsWaitError,
    classify_api_error,
    parse_wait_seconds,
)
from telegram_bot.maintenance import (
    AsianOddsMaintenanceError,
    response_indicates_maintenance,
)


def _client() -> AsianOddsClient:
    session = FakeSession()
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


@pytest.mark.parametrize(
    ("code", "category"),
    [
        (-1, ERROR_AUTH),
        (-100, ERROR_RETRY),
        (-200, ERROR_UNKNOWN),
        (-810, ERROR_WAIT),
        (-1000, ERROR_EMPTY_HISTORY),
        (-1200, ERROR_RETRY),
        (-1216, ERROR_RETRY),
        (-1300, ERROR_REJECT),
        (-1301, ERROR_REJECT),
        (-1302, ERROR_REJECT),
        (-1303, ERROR_REJECT),
        (-1304, ERROR_REJECT),
        (-1305, ERROR_REJECT),
        (-1601, "MAINTENANCE"),
        (-5000, ERROR_UNKNOWN),
        (200, ERROR_INFO),
        (1300, ERROR_INFO),
    ],
)
def test_documented_codes_classify_semantically(code: int, category: str) -> None:
    assert classify_api_error(code, "message").category == category


def test_minus_5000_is_unknown_but_advisory_retryable() -> None:
    info = classify_api_error(-5000, "internal error")
    assert info.category == ERROR_UNKNOWN
    assert info.retryable is True


def test_minus_200_is_in_transit_and_never_blindly_retryable() -> None:
    info = classify_api_error(-200, "bet acceptance not ready")
    assert info.category == ERROR_UNKNOWN
    assert info.retryable is False


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Rate limit: please wait 7 seconds", 7.0),
        ("Try again in 3s", 3.0),
        ("retry after 12 secs", 12.0),
        ("wait 5", 5.0),
        ("no interval here", None),
    ],
)
def test_wait_seconds_are_parsed_from_the_message(message: str, expected: float | None) -> None:
    assert parse_wait_seconds(message) == expected
    assert classify_api_error(-810, message).wait_seconds == expected


@pytest.mark.parametrize(
    ("code", "error_type"),
    [
        (-1, api_module.AsianOddsAuthError),
        (-100, AsianOddsRetryError),
        (-200, AsianOddsUnknownError),
        (-1000, AsianOddsEmptyHistoryError),
        (-1302, AsianOddsRejectedError),
        (-5000, AsianOddsUnknownError),
    ],
)
def test_parse_response_raises_the_semantic_error(code: int, error_type: type[Exception]) -> None:
    payload = {"Code": code, "Result": {"Message": "documented failure"}}
    client = _client()

    with pytest.raises(error_type) as caught:
        client._parse_response(FakeResponse(payload), "TestEndpoint")

    assert caught.value.code == code
    assert caught.value.info.category == classify_api_error(code).category
    assert str(code) in str(caught.value)


def test_wait_error_carries_seconds_from_the_payload() -> None:
    payload = {"Code": -810, "Result": {"Message": "GetFeeds throttled; wait 4 seconds"}}
    client = _client()

    with pytest.raises(AsianOddsWaitError) as caught:
        client._parse_response(FakeResponse(payload), "GetFeeds")

    assert caught.value.info.category == ERROR_WAIT
    assert caught.value.info.wait_seconds == 4.0
    assert "wait 4s" in str(caught.value)


def test_minus_1000_is_empty_history_not_maintenance() -> None:
    payload = {"Code": -1000, "Message": "Bet history is empty"}
    assert response_indicates_maintenance(payload)[0] is False

    with pytest.raises(AsianOddsEmptyHistoryError):
        _client()._parse_response(FakeResponse(payload), "GetBetHistorySummary")


def test_minus_1601_is_maintenance() -> None:
    payload = {"Code": -1601, "Message": "Scheduled maintenance"}
    assert classify_api_error(-1601).category == "MAINTENANCE"
    assert response_indicates_maintenance(payload)[0] is True

    with pytest.raises(AsianOddsMaintenanceError):
        _client()._parse_response(FakeResponse(payload), "Login")


def test_3et_announcement_is_not_api_maintenance() -> None:
    """A bookie announcement appended to a successful Login is not downtime.

    The login reply is SuccessfulLogin=true with a Register instruction. The
    appended 3ET maintenance notice used to make the client raise before it
    could register, blocking every API call.
    """
    payload = {
        "Code": 0,
        "Message": None,
        "Result": {
            "SuccessfulLogin": True,
            "Token": "token",
            "Key": "key",
            "Url": "https://webapi70.asianodds88.com/AsianOddsService",
            "TextMessage": (
                "You need to register your key and token within 60 seconds at "
                "the URL provided.  - ANNOUNCEMENT:[--- Dear valued customers. "
                "3et is currently undergoing  maintenance. Odds in Asianodds "
                "will be unavailable for this period of time.] -"
            ),
        },
    }

    assert response_indicates_maintenance(payload)[0] is False
    assert _client()._parse_response(FakeResponse(payload), "Login") is payload


def test_maintenance_before_an_announcement_is_still_detected() -> None:
    payload = {
        "Code": 0,
        "Message": "Server is under maintenance - ANNOUNCEMENT:[3et maintenance]",
    }
    assert response_indicates_maintenance(payload)[0] is True


def test_positive_codes_are_informational_not_errors() -> None:
    payload = {"Code": 1300, "Result": {"Message": "partial success"}}
    assert classify_api_error(1300).category == ERROR_INFO
    assert _client()._parse_response(FakeResponse(payload), "TestEndpoint") is payload


def test_get_feeds_honours_documented_wait_before_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(api_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    session = FakeSession().route(
        "GetFeeds",
        [
            FakeResponse(
                {"Code": -810, "Result": {"Message": "Rate limit; wait 3 seconds"}}
            ),
            FakeResponse({"Code": 0, "Data": [{"Odds": 1.9}]}),
        ],
    )
    client = _client()
    client.session = session

    data = client.get_feeds_sync(sports_type=1, market_type_id=0)

    assert data["Code"] == 0
    assert 3.0 in sleeps
    assert len(session.calls_to("GetFeeds")) == 2
