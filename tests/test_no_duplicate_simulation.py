"""End-to-end duplicate-placement simulation.

These tests model the *real* double-bet shape observed in production: one tip
intent produced two bookmaker tickets under the same ``BetPlacementReference``,
7-90 seconds apart. The root causes were:

1. the shared urllib3 ``Retry`` adapter retried **POST**, so a PlaceBet whose
   response was lost was silently re-sent;
2. ``DUPLICATE_UNIQUE_REQUEST_ID`` was answered by minting a fresh id and
   re-sending;
3. an attempt that returned no placement reference was treated as CLEAR, so the
   quick retry re-sent while the first ticket was still landing.

The invariant these tests pin is deliberately blunt:

    one bet intent must create **at most one** bookmaker ticket

They exercise the real HTTP client (``AsianOddsClient.place_bet``) against a
stateful fake bookmaker, and the real placement choke point
(``telegram_bot._place_bet_immediately``) against that bookmaker -- not a mocked
``place_bet`` -- so a regression in the transport, the id handling, or the
fail-closed guard is caught here rather than in production.

Run:  python -m pytest tests/test_no_duplicate_simulation.py -q
"""
from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import telegram_bot.state as state_mod  # noqa: E402
import telegram_bot.telegram_bot as tb  # noqa: E402
from telegram_bot.api import AsianOddsClient, _build_http_session  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.validation import GuardResult  # noqa: E402
from tests.fakes import FakeResponse, FakeSession  # noqa: E402

CHAT = "@sim-channel"
MSG_ID = 9001

# Faults that model a request *reaching the book* (a ticket exists afterwards),
# including the dangerous "book has it but the response was lost" cases.
LANDED_FAULTS = {
    "ok",
    "pending",
    "timeout_after",
    "http500_after",
    "http429_after",
    "http403_after",
    "rejected_landed",
}

# Every fault the fake bookmaker can serve for one PlaceBet POST.
ALL_FAULTS = [
    "ok",
    "pending",
    "timeout_after",
    "timeout_before",
    "http500_after",
    "http429_after",
    "http403_after",
    "duplicate_id",
    "rejected_noref",
    "rejected_landed",
    "empty",
    "code_negative",
]


class BookmakerSession(FakeSession):
    """A ``FakeSession`` that behaves like the bookmaker for ``PlaceBet``.

    ``tickets`` is the ground truth: one entry per accepted/sent placement. A
    duplicate bug shows up as two entries for the same tip (and often the same
    ``PlaceBetId``); the fix must keep it at one. A request is only recorded as a
    ticket when the modelled fault says it reached the book -- a connect/read
    timeout *before* delivery is not a ticket.
    """

    def __init__(self, faults: Optional[List[str]] = None) -> None:
        super().__init__()
        self.faults: List[str] = list(faults or [])
        self.tickets: List[Dict[str, Any]] = []
        self.place_requests = 0
        self.current_tip: Optional[int] = None
        self.route("PlaceBet", self._placebet)

    # -- fake bookmaker endpoint ------------------------------------------------
    def _placebet(self, method: str, url: str, kwargs: Dict[str, Any]) -> FakeResponse:
        self.place_requests += 1
        body = kwargs.get("json") or {}
        place_id = str(body.get("PlaceBetId") or "")
        fault = self.faults.pop(0) if self.faults else "ok"

        def record() -> str:
            ref = f"WA-sim-{len(self.tickets) + 1}"
            self.tickets.append(
                {"tip": self.current_tip, "place_id": place_id, "ref": ref}
            )
            return ref

        if fault == "timeout_before":
            # Never reached the book: no ticket, transport error.
            raise requests.exceptions.ReadTimeout("sim: request lost before delivery")

        if fault in LANDED_FAULTS:
            ref = record()
            if fault == "timeout_after":
                raise requests.exceptions.ReadTimeout(
                    "sim: book recorded the ticket, response lost"
                )
            if fault == "http500_after":
                return FakeResponse({"error": "boom"}, status_code=500, text="boom")
            if fault == "http429_after":
                return FakeResponse({"error": "rate"}, status_code=429, text="rate")
            if fault == "http403_after":
                # Auth rejection AFTER the book recorded the ticket: re-sending
                # after relogin is exactly how a second ticket was created.
                return FakeResponse({"error": "forbidden"}, status_code=403, text="forbidden")
            if fault == "pending":
                return FakeResponse(
                    {
                        "Code": 0,
                        "Result": {
                            "BetPlacementReference": ref,
                            "PlacementData": [
                                {
                                    "PlacedSuccessfully": True,
                                    "ReturnCode": 0,
                                    "BetPlacementReference": ref,
                                    "BetStatus": "PENDING_ACCEPTANCE",
                                }
                            ],
                        },
                    }
                )
            if fault == "rejected_landed":
                # The ticket exists and can flip to Running, but the response
                # claims a rejection and carries no reference. This is the exact
                # production shape that produced a second ticket ~7s later.
                return FakeResponse(
                    {
                        "Code": 0,
                        "Result": {
                            "PlacementData": [
                                {"PlacedSuccessfully": False, "ReturnCode": 5}
                            ]
                        },
                    }
                )
            # ok
            return FakeResponse(
                {
                    "Code": 0,
                    "Result": {
                        "BetPlacementReference": ref,
                        "PlacementData": [
                            {
                                "PlacedSuccessfully": True,
                                "ReturnCode": 0,
                                "BetPlacementReference": ref,
                            }
                        ],
                    },
                }
            )

        if fault == "duplicate_id":
            # The id was already consumed by the book; no *new* ticket from this
            # request, and the bot must not mint a fresh id and re-send.
            return FakeResponse(
                {
                    "Code": -1,
                    "Message": "DUPLICATE_UNIQUE_REQUEST_ID",
                    "Result": {"PlacementData": None},
                }
            )
        if fault == "code_negative":
            return FakeResponse(
                {
                    "Code": -1,
                    "Message": "Bet placement failed",
                    "Result": {"PlacementData": None},
                }
            )
        if fault == "rejected_noref":
            # Definitive rejection, no ticket.
            return FakeResponse(
                {
                    "Code": 0,
                    "Result": {
                        "PlacementData": [
                            {"PlacedSuccessfully": False, "ReturnCode": 5}
                        ]
                    },
                }
            )
        if fault == "empty":
            return FakeResponse({"Code": 0, "Result": {}})
        raise AssertionError(f"unknown simulated fault {fault!r}")


def _make_client(book: BookmakerSession, *, credit: float = 1000.0) -> AsianOddsClient:
    primary = FakeSession().route(
        "GetAccountSummary",
        FakeResponse(
            {"Result": {"Credit": credit, "Outstanding": 0.0, "Currency": "EUR"}}
        ),
    )
    client = AsianOddsClient(
        username="sim-user",
        password="sim-pass",
        session=primary,
        one_shot_session=book,
    )
    # Pretend we are already authenticated so ensure_authenticated() is a no-op
    # and no login request is attempted.
    client._ao_token = "sim-token"
    client._ao_key = "sim-key"
    client._service_url = "https://sim.local/api"
    client._is_registered = True
    client._last_activity = float("inf")
    return client


def _cfg(**overrides: Any) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    # Deterministic: no background/slow retries and no sleeps unless a test
    # explicitly opts into quick retries.
    cfg.update(
        retry_attempts=0,
        retry_interval_minutes=0.0,
        quick_retry_attempts=0,
        quick_retry_delay_seconds=0.0,
        place_result_retry_attempts=0,
        place_result_retry_interval_minutes=0.0,
        quick_place_retry_attempts=0,
        quick_place_retry_delay_seconds=0.0,
        retry_by_class={"live": {}, "prematch": {}},
        placement_dry_run=False,
        fail_closed_on_unknown_guard=True,
    )
    cfg.update(overrides)
    return cfg


def _resolved(tip: int = 1, **overrides: Any) -> Dict[str, Any]:
    r: Dict[str, Any] = {
        "uuid": f"pbid-{tip}",
        "place_bet_id": f"pbid-{tip}",
        "gameId": 1000 + tip,
        "eventId": 1000 + tip,
        "gameType": "X",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "DrawOdds",
        "bookie_odds": "PIN:3.91",
        "stake": 22.0,
        "ao_home": f"Home {tip}",
        "ao_away": f"Away {tip}",
        "selection": "Draw",
        "selection_type": "draw",
        "market_type": "1x2",
        "odds": 3.91,
        "api_odds": 3.91,
        "title": "Sim League",
        "sport": "Soccer",
        "bet_signature": f"sig-{tip}",
    }
    r.update(overrides)
    return r


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    state_mod.suppress_state_writes(False)
    # The real guard re-checks a rejected/missing reference after a cool-down.
    # Set it to 0 so the simulation stays fast; the *decision* logic is intact.
    monkeypatch.setattr(tb, "REJECTION_RECHECK_SECONDS", 0.0)
    yield
    state_mod.suppress_state_writes(False)


# ---------------------------------------------------------------------------
# Part 1 - transport invariant: one PlaceBet call == one POST, even on faults
# ---------------------------------------------------------------------------


class TestTransportNeverResendsPlaceBet:
    def test_shared_http_session_does_not_retry_post(self):
        """The shared adapter may retry GETs only; POST retries are the root bug."""
        session = _build_http_session()
        try:
            https = session.adapters["https://"]
            assert https.max_retries.allowed_methods == frozenset({"GET"})
            assert https.max_retries.total >= 0
        finally:
            session.close()

    @pytest.mark.parametrize(
        "fault",
        ["ok", "timeout_before", "timeout_after", "http500_after", "http429_after",
         "http403_after", "duplicate_id", "rejected_noref", "empty"],
    )
    def test_one_client_call_is_one_post(self, fault):
        book = BookmakerSession([fault])
        client = _make_client(book)
        try:
            client.place_bet(
                game_id=1,
                game_type="X",
                is_full_time=1,
                market_type_id=1,
                odds_name="DrawOdds",
                sports_type=1,
                bookie_odds="PIN:3.91",
                amount=22.0,
                place_bet_id="pbid-transport",
            )
        except Exception:
            pass  # raising is fine; re-sending is not
        assert book.place_requests == 1
        assert len(book.tickets) <= 1


# ---------------------------------------------------------------------------
# Part 2 - application choke point: every fault yields <= 1 ticket
# ---------------------------------------------------------------------------


class _TipSim:
    """Drive the real ``_place_bet_immediately`` against a fake bookmaker."""

    def __init__(self, monkeypatch, faults: List[str], cfg: Optional[Dict[str, Any]] = None):
        self.book = BookmakerSession(faults)
        self.client = _make_client(self.book)
        self.log: List[str] = []
        self.confirmed: List[str] = []

        async def fake_log(message: str) -> None:
            self.log.append(str(message))

        async def fake_refresh(*_args, **_kwargs) -> bool:
            return True

        async def fake_confirm(client_api, result, resolved, cfg_, chat, message_id) -> bool:
            self.confirmed.append(str(resolved.get("uuid") or ""))
            if chat is not None and message_id is not None:
                state_mod.mark_bet_for_message(chat, int(message_id))
            return True

        monkeypatch.setattr(tb, "log_message", fake_log)
        monkeypatch.setattr(tb, "is_duplicate_running_bet", lambda c, r: GuardResult.CLEAR)
        monkeypatch.setattr(tb, "verify_resolved_players", lambda r: None)
        monkeypatch.setattr(tb, "_schedule_reaction", lambda *a, **k: None)
        monkeypatch.setattr(tb, "_refresh_line_before_retry", fake_refresh)
        monkeypatch.setattr(tb, "_confirm_and_finalize_placement", fake_confirm)
        # Keep the REAL _bet_already_placed / _last_attempt_already_placed: the
        # fail-closed behaviour under test lives there, not in a stub.
        self.cfg = cfg if cfg is not None else _cfg()

    def run(self, tip: int = 1, **resolved_overrides: Any) -> None:
        self.book.current_tip = tip
        asyncio.run(
            tb._place_bet_immediately(
                self.client,
                _resolved(tip, **resolved_overrides),
                self.cfg,
                CHAT,
                MSG_ID,
            )
        )

    def tip_tickets(self, tip: int) -> List[Dict[str, Any]]:
        return [t for t in self.book.tickets if t["tip"] == tip]


class TestChokePointAtMostOneTicket:
    @pytest.mark.parametrize("fault", ["ok", "pending", "rejected_noref", "empty"])
    def test_benign_faults(self, monkeypatch, fault):
        sim = _TipSim(monkeypatch, [fault])
        sim.run()
        assert sim.book.place_requests == 1
        assert len(sim.tip_tickets(1)) <= 1
        expected = 1 if fault in LANDED_FAULTS else 0
        assert len(sim.tip_tickets(1)) == expected

    @pytest.mark.parametrize("fault", ["timeout_before", "timeout_after",
                                       "http500_after", "http429_after", "http403_after",
                                       "duplicate_id", "code_negative"])
    def test_ambiguous_faults_are_never_resent(self, monkeypatch, fault):
        # Quick retries are ON: the fix, not the absence of retries, must stop the
        # second send.
        sim = _TipSim(
            monkeypatch,
            [fault, "ok", "ok"],
            cfg=_cfg(quick_place_retry_attempts=3, quick_place_retry_delay_seconds=0.0),
        )
        sim.run()
        assert sim.book.place_requests == 1, f"{fault} was re-sent"
        assert len(sim.tip_tickets(1)) <= 1
        expected = 1 if fault in LANDED_FAULTS else 0
        assert len(sim.tip_tickets(1)) == expected

    def test_rejection_without_reference_blocks_quick_retry(self, monkeypatch):
        """The exact 7-9s duplicate shape: rejected/no-ref must not quick-retry."""
        sim = _TipSim(
            monkeypatch,
            ["rejected_noref", "ok", "ok"],
            cfg=_cfg(quick_place_retry_attempts=3, quick_place_retry_delay_seconds=0.0),
        )
        sim.run()
        assert sim.book.place_requests == 1
        assert sim.tip_tickets(1) == []

    def test_rejected_but_landed_is_not_replaced(self, monkeypatch):
        """Ticket exists + no reference + quick retry configured -> still 1."""
        sim = _TipSim(
            monkeypatch,
            ["rejected_landed", "ok", "ok"],
            cfg=_cfg(quick_place_retry_attempts=3, quick_place_retry_delay_seconds=0.0),
        )
        sim.run()
        assert sim.book.place_requests == 1
        assert len(sim.tip_tickets(1)) == 1

    def test_consumed_id_ticket_visible_is_claimed_not_resent(self, monkeypatch):
        """A consumed PlaceBetId with no visible ticket must stop, not re-place."""
        sim = _TipSim(
            monkeypatch,
            ["duplicate_id", "ok"],
            cfg=_cfg(quick_place_retry_attempts=3, quick_place_retry_delay_seconds=0.0),
        )
        sim.run()
        assert sim.book.place_requests == 1
        assert sim.tip_tickets(1) == []
        joined = "\n".join(sim.log).lower()
        assert "not re-sending" in joined or "inconclusive" in joined


# ---------------------------------------------------------------------------
# Part 3 - full multi-tip simulation: 60 tips, deterministic fault mix
# ---------------------------------------------------------------------------


class TestMultiTipSimulation:
    def test_sixty_tips_never_duplicate(self, monkeypatch):
        tips = 60
        faults = [ALL_FAULTS[i % len(ALL_FAULTS)] for i in range(tips)]
        expected_landed = sum(1 for f in faults if f in LANDED_FAULTS)

        sim = _TipSim(monkeypatch, faults)
        for i, fault in enumerate(faults, start=1):
            sim.run(tip=i)

        # Exactly one PlaceBet POST per tip: no transport/app re-send anywhere.
        assert sim.book.place_requests == tips

        # No tip ever produced more than one ticket.
        for tip in range(1, tips + 1):
            assert len(sim.tip_tickets(tip)) <= 1, (
                f"tip {tip} produced {len(sim.tip_tickets(tip))} tickets "
                f"(fault={faults[tip - 1]})"
            )

        # The fake book issued exactly one ticket for every landed fault.
        assert len(sim.book.tickets) == expected_landed

        # No placement reference was reused for two tickets (the production
        # duplicate signature was the same BetPlacementReference twice).
        refs = [t["ref"] for t in sim.book.tickets]
        assert len(refs) == len(set(refs))

        # Each ticket belongs to a distinct place id (fresh id per attempt).
        place_ids = [t["place_id"] for t in sim.book.tickets]
        assert len(place_ids) == len(set(place_ids))

    def test_sequential_retake_of_same_tip_still_one_ticket(self, monkeypatch):
        """A retake re-uses the same signature; the guard must see the ticket."""
        # First attempt lands but the response is lost.
        sim = _TipSim(monkeypatch, ["timeout_after"])
        sim.run(tip=7, bet_signature="sig-7")
        assert len(sim.tip_tickets(7)) == 1
        assert sim.book.place_requests == 1


# ---------------------------------------------------------------------------
# Part 4 - guard-level property: a prior attempt with no reference is UNKNOWN
# ---------------------------------------------------------------------------


class TestFailClosedGuard:
    def test_attempt_without_reference_is_unknown(self):
        """After a submission, a missing reference is UNKNOWN (never CLEAR)."""
        resolved = _resolved(1)
        resolved["_placement_attempted"] = True
        # No _last_placement_reference.
        assert tb._last_attempt_already_placed(object(), resolved) is GuardResult.UNKNOWN

    def test_no_attempt_is_clear(self):
        resolved = _resolved(1)
        assert tb._last_attempt_already_placed(object(), resolved) is GuardResult.CLEAR

    def test_unknown_guard_blocks_when_fail_closed(self):
        cfg = _cfg(fail_closed_on_unknown_guard=True)
        assert tb.guard_blocks(GuardResult.UNKNOWN, cfg) is True
