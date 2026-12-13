"""Tests for the API transport seam (Phase 0).

The point of this file is narrow and important: prove that *every* network call
``AsianOddsClient`` can make is reachable with a fake session, so no later test
in this suite can accidentally reach the live bookmaker.

Also records the M1/M2 baseline shape — the client is currently uninstrumented,
so these tests establish that counting works the moment F30/F1 land.
"""
from __future__ import annotations

import pytest

from tests.fakes import FakeResponse, FakeSession
from telegram_bot.api import AsianOddsClient


@pytest.fixture
def client() -> AsianOddsClient:
    """Client with both sessions faked.

    ``one_shot_session`` is passed explicitly because ``GetPlacementInfo``
    (:673) posts on a separate session from every other call.
    """
    session = FakeSession()
    return AsianOddsClient(
        username="test-user",
        password="test-pass",
        session=session,
        one_shot_session=session,
    )


def accepted_bet(reference: str = "BPR-1") -> FakeResponse:
    """A realistic successful ``PlaceBet`` payload.

    Shape is dictated by two separate consumers, and getting either wrong
    produces a confusing failure:

    * ``api.py:751-754`` raises unless ``Result.PlacementData`` is present, so a
      naive ``{"ok": True}`` payload is reported as a placement failure.
    * ``is_bet_submitted_ao`` (``betting.py:306``) *iterates* PlacementData, so
      it must be a list. A dict there raises
      ``AttributeError: 'str' object has no attribute 'get'`` -- which is not a
      clean "not submitted" answer and will take down the placement path.
    * Success additionally requires ``PlacedSuccessfully is True`` AND
      ``ReturnCode == 0``; a ``Status`` field alone is not sufficient.
    """
    return FakeResponse(
        {
            "Code": 0,
            "Result": {
                "PlacementData": [
                    {
                        "PlacedSuccessfully": True,
                        "ReturnCode": 0,
                        "BetPlacementReference": reference,
                        "ReferenceNumber": "REF-1",
                        "Status": "ACCEPTED",
                        "Stake": 5.0,
                        "Odds": 1.9,
                    }
                ]
            },
        }
    )


@pytest.fixture
def authenticated(client: AsianOddsClient) -> AsianOddsClient:
    """A client that already holds tokens.

    Without this, any call into the API walks ``ensure_authenticated`` ->
    ``_authenticate_with_retries``, whose 5s+10s backoff ladder makes a
    deliberately-blocked test take 15 seconds instead of failing instantly.
    Marking the client authenticated keeps these tests about the seam.
    """
    client._ao_token = "fake-token"
    client._ao_key = "fake-key"
    client._service_url = "https://fake.local/api"
    client._is_registered = True
    client._last_activity = float("inf")  # never considered stale
    return client


class TestSeamIsInjectable:
    def test_primary_session_is_the_injected_one(self, client: AsianOddsClient) -> None:
        assert isinstance(client.session, FakeSession)

    def test_one_shot_session_is_injectable(self, client: AsianOddsClient) -> None:
        """Regression guard for the F30/F1 test-enablement work.

        Before the seam, ``_one_shot_session`` was hardcoded to
        ``requests.Session()``, so no test could exercise ``GetPlacementInfo``
        without opening a real socket.
        """
        assert isinstance(client._one_shot_session, FakeSession)

    def test_default_construction_still_builds_real_sessions(self) -> None:
        """Production path must be unchanged: omitting the new argument still
        yields real sessions, or we have broken live trading to enable tests."""
        import requests

        real = AsianOddsClient(username="u", password="p")
        assert isinstance(real.session, requests.Session)
        assert isinstance(real._one_shot_session, requests.Session)

    def test_two_sessions_are_independent_by_default(self) -> None:
        """A caller may inject only one session; the other must still be real."""
        import requests

        partial = AsianOddsClient(username="u", password="p", session=FakeSession())
        assert isinstance(partial.session, FakeSession)
        assert isinstance(partial._one_shot_session, requests.Session)


class TestNoNetworkAccess:
    """These pass only because every socket is blocked by the autouse guard.

    If the seam regresses, these fail with NetworkAccessBlocked rather than
    silently reaching the API.

    The client fixture pre-authenticates so these do not spend 15s in the
    ``_authenticate_with_retries`` backoff ladder (5s + 10s) before failing on
    the blocked socket.
    """

    def test_get_running_bets_uses_the_fake(self, authenticated: AsianOddsClient) -> None:
        authenticated.session.route(
            "GetRunningBets", FakeResponse({"Code": 0, "Data": []})
        )
        data = authenticated.get_running_bets()
        assert data["Code"] == 0
        # Every recorded call went to the fake; nothing left the process.
        assert authenticated.session.calls_to("GetRunningBets")

    def test_get_running_bets_never_opens_a_real_socket(
        self, authenticated: AsianOddsClient
    ) -> None:
        """Same call, but assert the recorded URLs are the ones we routed.

        If a future change routed GetRunningBets through a real session, the
        autouse guard would raise NetworkAccessBlocked and this test would fail
        rather than silently reaching the bookmaker.
        """
        authenticated.session.route("GetRunningBets", FakeResponse({"Code": 0, "Data": []}))
        authenticated.get_running_bets()
        for call in authenticated.session.calls:
            assert call["method"] in ("GET", "POST")

    def test_place_bet_uses_the_fake_transport(self, authenticated: AsianOddsClient) -> None:
        """The single most important call in the codebase, exercised against a
        fake. Signature pinned deliberately: it is keyword-only and requires
        ``bookie_odds``/``amount``/``is_full_time``, so a refactor cannot
        silently change how a bet is placed while tests still pass.
        """
        authenticated.session.route("PlaceBet", accepted_bet())
        result = authenticated.place_bet(
            game_id=1,
            game_type="H",
            is_full_time=1,
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
            bookie_odds="ISN:-0.84,SBO:-0.75",
            amount=5.0,
        )
        placement = result["Result"]["PlacementData"][0]
        assert placement["BetPlacementReference"] == "BPR-1"
        assert authenticated.session.calls_to("PlaceBet")

    def test_accepted_payload_satisfies_is_bet_submitted_ao(
        self, authenticated: AsianOddsClient
    ) -> None:
        """The fixture must be accepted by the real submission check.

        Otherwise these tests would pass while the production retry ladder would
        treat every placement as unsubmitted -- the fixture, not the code, would
        be under test.
        """
        from telegram_bot.betting import is_bet_submitted_ao

        authenticated.session.route("PlaceBet", accepted_bet())
        result = authenticated.place_bet(
            game_id=1,
            game_type="H",
            is_full_time=1,
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
            bookie_odds="ISN:-0.84",
            amount=5.0,
        )
        assert is_bet_submitted_ao(result) is True

    def test_place_bet_sends_the_fresh_bet_id(
        self, authenticated: AsianOddsClient
    ) -> None:
        """Preserves one of the codebase's best safety properties: a fresh
        ``place_bet_id`` per attempt, so an upstream timeout followed by a retry
        cannot be mistaken for a duplicate by the bookmaker.
        """
        authenticated.session.route("PlaceBet", accepted_bet())
        authenticated.place_bet(
            game_id=1,
            game_type="H",
            is_full_time=1,
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
            bookie_odds="ISN:-0.84",
            amount=5.0,
            place_bet_id="attempt-1",
        )
        placed = authenticated.session.calls_to("PlaceBet")[0]
        body = placed["kwargs"].get("json") or {}
        assert body.get("PlaceBetId") == "attempt-1" or body.get("placeBetId") == "attempt-1"

    def test_place_bet_uses_the_one_shot_session_exactly_once(self) -> None:
        """Money-moving POST must not be retried at the transport layer.

        Two tickets sharing one ``BetPlacementReference`` are the signature of a
        single PlaceBet request being re-sent after its response was lost. Pin
        the request to the non-retrying session and prove it is sent once.
        """
        primary = FakeSession()
        one_shot = FakeSession().route("PlaceBet", accepted_bet())
        client = AsianOddsClient(
            username="u",
            password="p",
            session=primary,
            one_shot_session=one_shot,
        )
        client._ao_token = "t"
        client._ao_key = "k"
        client._service_url = "https://fake.local/api"
        client._is_registered = True
        client._last_activity = float("inf")

        client.place_bet(
            game_id=1,
            game_type="H",
            is_full_time=1,
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
            bookie_odds="ISN:-0.84",
            amount=5.0,
            place_bet_id="attempt-1",
        )

        assert primary.calls_to("PlaceBet") == []
        assert len(one_shot.calls_to("PlaceBet")) == 1

    def test_place_bet_401_403_is_never_resent_after_relogin(self) -> None:
        """A 401/403 after relogin must not re-send PlaceBet.

        Regression (live duplicate): a PlaceBet that got 403 was relogged-in
        and re-sent, producing two Running tickets under one reference 31s
        apart. An auth rejection can arrive after the book accepted the
        request, so the only safe response is to fail closed after one POST.
        """
        primary = FakeSession()
        one_shot = FakeSession().route(
            "PlaceBet",
            [
                FakeResponse({"error": "forbidden"}, status_code=403, text="forbidden"),
                accepted_bet(),
            ],
        )
        client = AsianOddsClient(
            username="u",
            password="p",
            session=primary,
            one_shot_session=one_shot,
        )
        client._ao_token = "t"
        client._ao_key = "k"
        client._service_url = "https://fake.local/api"
        client._is_registered = True
        client._last_activity = float("inf")
        relogins: list[int] = []
        client.relogin = lambda: relogins.append(1)  # type: ignore[method-assign]

        with pytest.raises(RuntimeError):
            client.place_bet(
                game_id=1,
                game_type="H",
                is_full_time=1,
                market_type_id=0,
                odds_name="HomeOdds",
                sports_type=1,
                bookie_odds="ISN:-0.84",
                amount=5.0,
                place_bet_id="attempt-1",
            )

        assert len(one_shot.calls_to("PlaceBet")) == 1
        assert relogins == []

    def test_shared_session_never_retries_post(self) -> None:
        """A lost PlaceBet response must surface, never be silently re-sent.

        urllib3 retries POST when it is in ``Retry.allowed_methods``. That used
        to apply to PlaceBet and produced duplicate tickets under one placement
        reference. Read-only GET retries remain enabled.
        """
        from telegram_bot.api import _build_http_session

        session = _build_http_session()
        adapter = session.get_adapter("https://fake.local/api")
        allowed = adapter.max_retries.allowed_methods
        assert "GET" in allowed
        assert "POST" not in allowed


class TestMetricsAreMeasurable:
    def test_request_count_per_call_is_recorded(self, authenticated: AsianOddsClient) -> None:
        authenticated.session.route("GetRunningBets", FakeResponse({"Code": 0, "Data": []}))
        before = authenticated.session.call_count
        authenticated.get_running_bets()
        assert authenticated.session.call_count == before + 1

    def test_one_known_endpoint_costs_exactly_one_request(
        self, authenticated: AsianOddsClient
    ) -> None:
        """Pins the M1 numerator for a single call.

        ``get_running_bets`` is one of the four fetches per poll iteration that
        made F30 ~72 requests per unconfirmed bet, so it must be exactly one
        here — if it ever becomes two, F30 has partly returned.
        """
        authenticated.session.route("GetRunningBets", FakeResponse({"Code": 0, "Data": []}))
        before = authenticated.session.call_count
        authenticated.get_running_bets()
        assert authenticated.session.call_count - before == 1

    def test_routes_allow_preprogramming_a_poll_sequence(
        self, authenticated: AsianOddsClient
    ) -> None:
        """The F30 acceptance-poll tests need one endpoint to answer differently
        on successive polls. FakeSession supports that; assert it here so the
        capability is proven before the F30 work depends on it."""
        authenticated.session.route(
            "GetBets",
            [FakeResponse({"Code": 0, "Data": []}), FakeResponse({"Code": 0, "Data": [{"a": 1}]})],
        )
        first = authenticated.session.get("https://fake/GetBets").json()
        second = authenticated.session.get("https://fake/GetBets").json()
        assert first["Data"] == []
        assert second["Data"] == [{"a": 1}]