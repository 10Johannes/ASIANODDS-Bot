"""Tests for the fakes themselves.

Fakes are load-bearing infrastructure: if ``FakeSession`` silently returns a
200 for unmatched routes, every API test in the suite passes while asserting
nothing. These tests pin the fake's contract so that failure mode can't hide.

Run: python -m pytest tests/test_fakes.py -q
"""
from __future__ import annotations

import pytest

from tests.fakes import FakeResponse, FakeSession, FakeTransport


class TestFakeResponse:
    def test_status_and_json_round_trip(self) -> None:
        resp = FakeResponse({"Result": {"credit": 100.0}})
        assert resp.status_code == 200
        assert resp.json() == {"Result": {"credit": 100.0}}

    def test_content_is_encoded_bytes(self) -> None:
        resp = FakeResponse({"a": 1})
        assert resp.content == resp.text.encode("utf-8")
        assert isinstance(resp.content, bytes)

    def test_explicit_text_is_preserved(self) -> None:
        resp = FakeResponse(text="not json at all")
        assert resp.text == "not json at all"

    def test_json_on_empty_body_raises(self) -> None:
        """api.py catches JSONDecodeError to produce a useful message; the fake
        must raise something catchable there, not return None."""
        with pytest.raises(ValueError):
            FakeResponse().json()


class TestFakeSessionRouting:
    def test_unmatched_url_returns_default(self) -> None:
        session = FakeSession()
        assert session.get("https://unknown/x").status_code == 200

    def test_route_matches_substring(self) -> None:
        session = FakeSession().route("GetRunningBets", FakeResponse({"Result": {"n": 1}}))
        assert session.get("https://api/x/GetRunningBets").json()["Result"]["n"] == 1

    def test_specific_route_before_general_wins(self) -> None:
        session = (
            FakeSession()
            .route("GetRunningBets", FakeResponse({"Result": {"which": "specific"}}))
            .route("https://api", FakeResponse({"Result": {"which": "general"}}))
        )
        assert session.get("https://api/GetRunningBets").json()["Result"]["which"] == "specific"

    def test_queued_responses_are_served_in_order(self) -> None:
        """Needed by the F30 poll tests: same endpoint, different answers per
        iteration."""
        session = FakeSession().route(
            "Poll",
            [FakeResponse({"Result": {"n": 1}}), FakeResponse({"Result": {"n": 2}})],
        )
        assert session.get("https://api/Poll").json()["Result"]["n"] == 1
        assert session.get("https://api/Poll").json()["Result"]["n"] == 2
        # Last response repeats once the queue is exhausted.
        assert session.get("https://api/Poll").json()["Result"]["n"] == 2

    def test_callable_route_receives_method_url_kwargs(self) -> None:
        def _echo(method: str, url: str, kwargs: dict) -> FakeResponse:
            return FakeResponse({"m": method, "u": url, "k": sorted(kwargs)})

        session = FakeSession().route("Echo", _echo)
        data = session.request("POST", "https://api/Echo", json={"a": 1}, timeout=5).json()
        assert data["m"] == "POST"
        assert "json" in data["k"] and "timeout" in data["k"]

    def test_empty_route_list_raises_loudly(self) -> None:
        """Better to fail loudly than return a queued list's first element of
        nothing."""
        session = FakeSession().route("Poll", [])
        with pytest.raises(AssertionError):
            session.get("https://api/Poll")


class TestFakeSessionMetrics:
    def test_call_count_is_recorded(self) -> None:
        session = FakeSession()
        session.get("https://api/a")
        session.get("https://api/b")
        assert session.call_count == 2

    def test_calls_to_filters_by_fragment(self) -> None:
        session = FakeSession()
        session.get("https://api/GetBets")
        session.get("https://api/GetRunningBets")
        assert len(session.calls_to("GetRunningBets")) == 1

    def test_method_is_uppercased_in_record(self) -> None:
        session = FakeSession()
        session.request("post", "https://api/x")
        assert session.calls[0]["method"] == "POST"

    def test_total_bytes_sums_response_content(self) -> None:
        """M2 depends on this. An earlier version never stamped
        ``_response_bytes`` onto the call record, so ``total_bytes`` silently
        returned 0 for every session — which would have made the F30 "M2 down
        ≥90%" target unfalsifiable."""
        resp = FakeResponse({"Result": {"x": 1}})
        session = FakeSession().route("GetBets", resp)
        assert session.total_bytes == 0
        session.get("https://api/GetBets")
        assert session.total_bytes == len(resp.content)
        assert session.total_bytes > 0

    def test_call_is_recorded_even_when_route_raises(self) -> None:
        """M1 must never under-report: the request *was* made even if the fake
        had no response queued for it."""
        session = FakeSession().route("Poll", [])
        with pytest.raises(AssertionError):
            session.get("https://api/Poll")
        assert session.call_count == 1
        assert session.total_bytes == 0


class TestFakeTransport:
    def test_missing_stub_raises_attribute_error(self) -> None:
        transport = FakeTransport()
        with pytest.raises(AttributeError):
            transport.get_running_bets

    def test_configured_stub_is_returned(self) -> None:
        transport = FakeTransport(get_running_bets=lambda: [{"BetPlacementReference": "R1"}])
        assert transport.get_running_bets()[0]["BetPlacementReference"] == "R1"

    def test_set_adds_stub_later(self) -> None:
        transport = FakeTransport().set("place_bet", lambda **kw: {"ok": True})
        assert transport.place_bet(stake=5)["ok"] is True

    def test_one_shot_session_is_injectable(self) -> None:
        """The audit's F30/F1 work depends on being able to fake the
        ``GetPlacementInfo`` session, which is a second, separate session."""
        transport = FakeTransport()
        assert transport._one_shot_session is transport.session

    def test_bare_transport_has_auth_defaults(self) -> None:
        transport = FakeTransport()
        assert transport.is_authenticated is True
        transport.ensure_authenticated()  # must not raise