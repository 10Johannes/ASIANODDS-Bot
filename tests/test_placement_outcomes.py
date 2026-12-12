import copy
"""§3.4 F34/F35 — false failure messages and silent bet loss.

The plan's change list:

1. Give each terminal path of the retry ladder a distinct
   ``PlacementOutcomeReason``;
2. Each maps to its own message — **only ``UNKNOWN_TIMEOUT`` may say "sent to
   the bookmaker"**;
3. ``SKIPPED_*`` outcomes must NOT call ``_mark_bet_processed``; they record a
   ``bet_skip`` marker instead so catch-up can replay them;
4. ``FAILED_TRANSIENT`` stays retryable;
5. The outcome is persisted in ``state.json`` so a failed bet is distinguishable
   from a placed one after the fact.

The test table in plan section 3.4 is reproduced below. The two bolded rows
(tolerance fail → "odds below tolerance"; refresh fail → "could not refresh
line") are the F34 regression tests: before the fix, both fell into the shared
tail that claims "Bet was sent to the bookmaker but was not accepted in time"
AND wrote a ``bet_done`` marker (F35), permanently losing the tip.

Run:  python -m pytest tests/test_placement_outcomes.py
"""
import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import telegram_bot.state as state_mod  # noqa: E402
import telegram_bot.telegram_bot as tb  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.telegram_bot import PlacementOutcomeReason  # noqa: E402
from telegram_bot.validation import GuardResult  # noqa: E402

CHAT = "@outcome-channel"
MSG_ID = 5150

SUBMITTED_SHAPE = {
    "Code": 0,
    "Result": {
        "PlacementData": [
            {
                "PlacedSuccessfully": True,
                "ReturnCode": 0,
                "BetPlacementReference": "X",
            }
        ]
    },
}


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    state_mod.suppress_state_writes(False)
    yield
    state_mod.suppress_state_writes(False)


class _ManualPatch:
    """monkeypatch-compatible shim so measure_m18() works outside pytest too."""

    def __init__(self) -> None:
        self._stack: List[tuple] = []

    def setattr(self, target: Any, name: str, value: Any) -> None:
        self._stack.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def restore(self) -> None:
        for target, name, orig in reversed(self._stack):
            setattr(target, name, orig)
        self._stack.clear()


def _cfg(**overrides) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


def _resolved(**overrides) -> Dict[str, Any]:
    r = {
        "uuid": "uuid-outcome",
        "gameId": 999,
        "eventId": 999,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "HomeOdds",
        "bookie_odds": "ISN:-0.84",
        "stake": 5.0,
        "ao_home": "Arsenal",
        "ao_away": "Chelsea",
        "selection": "Arsenal",
        "selection_type": "home",
        "market_type": "handicap",
        "odds": 1.91,
        "api_odds": 1.91,
        "title": "Test League",
        "sport": "Soccer",
        "bet_signature": "sig-outcome-1",
    }
    r.update(overrides)
    return r


class LadderRun:
    """Drive ``_submit_and_confirm_placement`` with stubbed leaves.

    ``refresh_results`` controls ``_refresh_line_before_retry`` per call;
    ``place_effects`` is a list of per-call results for ``place_bet``
    (``None`` = a normal submitted payload, an ``Exception`` = raise,
    ``"not_submitted"`` = a payload ``is_bet_submitted_ao`` rejects);
    ``poll_results`` is a list of ``(outcome, bet_row)`` pairs;
    ``guard_result`` is the value (or callable) for ``_last_attempt_already_placed``.
    """

    def __init__(
        self,
        patch,
        *,
        payload: str = "PIN:1.91",
        payload_raises: bool = False,
        refresh_results: Optional[List[bool]] = None,
        place_effects: Optional[List[Any]] = None,
        poll_results: Optional[List[tuple]] = None,
        guard_result: Any = GuardResult.CLEAR,
        reference: Optional[str] = "REF-X",
        real_reference_store: bool = False,
    ) -> None:
        self.sink: List[str] = []
        self.place_calls: List[Dict[str, Any]] = []
        self._refresh_iter = iter(list(refresh_results if refresh_results is not None else [True]))
        self._place_iter = iter(list(place_effects if place_effects is not None else [None]))
        self._poll_iter = iter(
            list(poll_results if poll_results is not None else [("accepted", {"Status": "Accepted"})])
        )

        async def fake_log(message: str) -> None:
            self.sink.append(str(message))

        async def fake_refresh(client_api, bet_info, cfg, **_kwargs) -> bool:
            try:
                return next(self._refresh_iter)
            except StopIteration:
                return True

        patch.setattr(tb, "log_message", fake_log)
        patch.setattr(tb, "_refresh_line_before_retry", fake_refresh)
        patch.setattr(tb, "_renew_unique_request_id", lambda bet_info: None)
        # The stored reference is what the timeout guard looks up. Tests that
        # assert a guard result (DUPLICATE/CLEAR) are modelling "a reference
        # existed and the lookup returned X", so a reference is present by
        # default (F40). Pass reference=None to model extraction failure.
        self._reference = reference
        if not real_reference_store:
            patch.setattr(tb, "_store_placement_reference", lambda resolved, result: None)

        def fake_place(client, bet_info):
            self.place_calls.append(dict(bet_info))
            try:
                effect = next(self._place_iter)
            except StopIteration:
                effect = None
            if isinstance(effect, Exception):
                raise effect
            if effect == "not_submitted":
                return {
                    "Code": 0,
                    "Result": {
                        "PlacementData": [
                            {"PlacedSuccessfully": False, "ReturnCode": 5}
                        ]
                    },
                }
            return dict(SUBMITTED_SHAPE)

        patch.setattr(tb, "place_bet", fake_place)

        async def fake_poll(client_api, result, cfg):
            try:
                return next(self._poll_iter)
            except StopIteration:
                return ("timeout", None)

        patch.setattr(tb, "_poll_placement_acceptance", fake_poll)

        if payload_raises:
            def raising(resolved):
                raise RuntimeError("boom")

            patch.setattr(tb, "build_place_bet_payload", raising)
        else:
            patch.setattr(
                tb,
                "build_place_bet_payload",
                lambda resolved: {"bookie_odds": payload, "odds_name": "HomeOdds"},
            )

        patch.setattr(
            tb,
            "_last_attempt_already_placed",
            guard_result if callable(guard_result) else (lambda c, r: guard_result),
        )

        async def fake_attempt_guard(client_api, resolved_bet, cfg):
            # These tests exercise the tolerance/acceptance ladder, not the
            # duplicate guard. Keep it positively CLEAR so the ladder runs;
            # guard-specific tests stub this seam explicitly.
            return GuardResult.CLEAR

        patch.setattr(tb, "_guard_placement_attempt", fake_attempt_guard)

        self.client = object()

    def run(self, resolved: Optional[Dict[str, Any]] = None, cfg: Optional[Dict[str, Any]] = None) -> bool:
        target = resolved if resolved is not None else _resolved()
        if self._reference is not None:
            target["_last_placement_reference"] = self._reference
        return asyncio.run(
            tb._submit_and_confirm_placement(
                self.client,
                target,
                cfg if cfg is not None else _cfg(),
                CHAT,
                MSG_ID,
            )
        )


class _BalanceClient:
    def __init__(self, credit: float) -> None:
        self.credit = credit

    def get_account_summary(self) -> Dict[str, Any]:
        return {
            "Result": {"Credit": self.credit, "Outstanding": 0.0, "Currency": "EUR"}
        }


class ImmediateRun:
    """Drive ``_place_bet_immediately`` with stubbed leaves (balance path)."""

    def __init__(self, patch, *, credit: float = 1000.0) -> None:
        self.sink: List[str] = []
        self.place_calls: List[Dict[str, Any]] = []
        self.client = _BalanceClient(credit)

        async def fake_log(message: str) -> None:
            self.sink.append(str(message))

        patch.setattr(tb, "log_message", fake_log)
        patch.setattr(
            tb, "is_duplicate_running_bet", lambda client, resolved: GuardResult.CLEAR
        )
        patch.setattr(
            tb, "_last_attempt_already_placed", lambda client, r: GuardResult.CLEAR
        )
        patch.setattr(tb, "_bet_already_placed", lambda client, resolved: GuardResult.CLEAR)
        patch.setattr(tb, "verify_resolved_players", lambda resolved: None)
        patch.setattr(tb, "_store_placement_reference", lambda resolved, result: None)

        def fake_place(client, bet_info):
            self.place_calls.append(dict(bet_info))
            return dict(SUBMITTED_SHAPE)

        patch.setattr(tb, "place_bet", fake_place)

        async def fake_confirm(client_api, result, resolved, cfg, chat, message_id) -> bool:
            return True

        patch.setattr(tb, "_confirm_and_finalize_placement", fake_confirm)

    def run(self, resolved: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        return asyncio.run(
            tb._place_bet_immediately(self.client, resolved, cfg, CHAT, MSG_ID)
        )


# ---------------------------------------------------------------------------
# Plan section 3.4 test table
# ---------------------------------------------------------------------------


class TestLadderOutcomes:
    def test_accepted_on_level_1_is_done(self, monkeypatch):
        run = LadderRun(monkeypatch)
        assert run.run() is True
        assert len(run.place_calls) == 1
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "placed"
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is None

    def test_rejected_on_all_levels_reports_and_marks_done(self, monkeypatch):
        run = LadderRun(
            monkeypatch,
            refresh_results=[True, True],
            place_effects=[None, None, None],
            poll_results=[
                ("rejected", {"Bookie": "ISN", "Status": "Rejected"})
            ] * 3,
        )
        assert run.run() is False
        text = "\n".join(run.sink)
        assert "rejected after trying 3 price level(s)" in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "rejected_all_levels"
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is None

    def test_tolerance_fail_reports_odds_below_tolerance_and_is_skipped(self, monkeypatch):
        """F34 bolded regression: used to claim 'sent to the bookmaker'."""
        run = LadderRun(monkeypatch, payload="PIN:1.80")
        assert run.run(cfg=_cfg(odds_tolerance=0.05)) is False
        assert run.place_calls == []
        text = "\n".join(run.sink)
        assert "odds below tolerance" in text
        assert "sent to the bookmaker" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_odds_tolerance"

    def test_payload_builder_raise_is_a_tolerance_skip(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_raises=True)
        assert run.run(cfg=_cfg(odds_tolerance=0.05)) is False
        assert run.place_calls == []
        text = "\n".join(run.sink)
        assert "odds below tolerance" in text
        assert "sent to the bookmaker" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None

    def test_refresh_fail_reports_could_not_refresh_line_and_is_skipped(self, monkeypatch):
        """F34 bolded regression: refresh failure never reached the bookmaker."""
        rejected = ("rejected", {"Bookie": "ISN", "Status": "Rejected"})
        run = LadderRun(
            monkeypatch,
            refresh_results=[False, False],
            place_effects=[None, None, None],
            poll_results=[rejected],
        )
        assert run.run() is False
        text = "\n".join(run.sink)
        assert "could not refresh line" in text
        assert "sent to the bookmaker" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_no_fresh_line"

    def test_submit_raise_reports_reason_and_stays_retryable(self, monkeypatch):
        run = LadderRun(
            monkeypatch,
            refresh_results=[True, True],
            place_effects=[RuntimeError("auth exploded")] * 3,
        )
        assert run.run() is False
        text = "\n".join(run.sink)
        assert "auth exploded" in text
        assert "sent to the bookmaker" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "failed_transient"

    def test_timeout_ref_confirms_placed_is_done(self, monkeypatch):
        run = LadderRun(
            monkeypatch,
            poll_results=[("timeout", None)],
            guard_result=GuardResult.DUPLICATE,
        )
        assert run.run() is True
        text = "\n".join(run.sink)
        assert "not re-placing" in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is None

    def test_timeout_ref_unknown_is_skipped_and_not_claimed_sent(self, monkeypatch):
        """F35: an unconfirmable reference used to be marked done and lost."""
        run = LadderRun(
            monkeypatch,
            poll_results=[("timeout", None)],
            guard_result=GuardResult.UNKNOWN,
        )
        cfg = _cfg(fail_closed_on_unknown_guard=True)
        assert run.run(cfg=cfg) is False
        text = "\n".join(run.sink)
        assert "outcome unknown" in text
        assert "sent to the bookmaker" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_guard_unknown"

    def test_timeout_ref_clear_last_level_sent_but_replayable(self, monkeypatch):
        """Flag off (shipped): reference confirms NOT placed, so the last-level
        timeout is a genuinely-sent-but-unaccepted bet. It MAY say 'sent to the
        bookmaker' but must stay replayable (F35)."""
        run = LadderRun(
            monkeypatch,
            poll_results=[("timeout", None)],
            guard_result=GuardResult.CLEAR,
        )
        assert run.run() is False
        text = "\n".join(run.sink)
        assert "sent to the bookmaker" in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "unknown_timeout"

    def test_no_reference_no_replacement(self, monkeypatch):
        """F40 regression: a submitted attempt whose placement reference could
        not be extracted must NOT be re-placed.

        Before the fix, ``_store_placement_reference`` swallowed the extraction
        error, ``_last_placement_reference`` was never set, and the timeout
        branch's guard read a missing reference as CLEAR -- so the ladder
        re-placed on the next level, silently disabling the one fail-closed
        guard. With the fix, a missing reference in the timeout branch is
        UNKNOWN and the shipped policy (fail_closed_on_unknown_guard=true)
        refuses to re-place.
        """
        run = LadderRun(
            monkeypatch,
            reference=None,
            real_reference_store=True,
            poll_results=[("timeout", None)],
        )

        def boom(_result):
            raise RuntimeError("reference extraction failed")

        monkeypatch.setattr(tb, "extract_placement_reference", boom)
        assert run.run() is False
        assert len(run.place_calls) == 1  # must not re-place without a reference
        text = "\n".join(run.sink)
        assert "outcome unknown" in text
        assert "sent to the bookmaker" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_guard_unknown"


class TestDryRunSyntheticOutcome:
    def test_synthetic_outcome_is_replayable_and_not_a_failure(self, monkeypatch):
        """Plan section 1.1: dry-run's expected outcome, not a timeout.

        A dry-run placement carries a synthetic reference whose lookup is
        expected to 404. That is the *expected* outcome of a dry run, so it must
        not be reported as a failure. It is also NOT final: the tip stays
        replayable (``bet_skip``, never ``bet_done``) so a later real run can
        place it. (In live dry-run state writes are suppressed anyway; here the
        classification itself is asserted.)
        """
        run = LadderRun(monkeypatch, poll_results=[("synthetic", None)])
        assert run.run() is True
        assert len(run.place_calls) == 1
        text = "\n".join(run.sink)
        assert "Dry run" in text
        assert "expected 404" in text
        assert "sent to the bookmaker" not in text
        assert "Bet Failed" not in text
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "synthetic_dry_run"


class TestImmediateBalance:
    def test_insufficient_balance_is_skipped_not_done(self, monkeypatch):
        run = ImmediateRun(monkeypatch, credit=1.0)
        run.run(_resolved(stake=5.0), _cfg())
        text = "\n".join(run.sink)
        assert "Insufficient balance" in text
        assert run.place_calls == []
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_insufficient_balance"

    def test_sufficient_balance_places(self, monkeypatch):
        run = ImmediateRun(monkeypatch, credit=1000.0)
        run.run(_resolved(stake=5.0), _cfg())
        assert len(run.place_calls) == 1
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is None


class TestImmediateAmbiguousSubmit:
    def test_transport_timeout_is_unknown_and_not_retried(self, monkeypatch):
        """A timeout after PlaceBet may still have created a ticket.

        The old quick-retry path re-sent after 5s and produced two Running
        tickets under one reference. The ambiguous outcome must stop here.
        """
        run = ImmediateRun(monkeypatch, credit=1000.0)

        def raise_timeout(client, bet_info):
            run.place_calls.append(dict(bet_info))
            raise TimeoutError("read timed out")

        monkeypatch.setattr(tb, "place_bet", raise_timeout)
        run.run(
            _resolved(stake=5.0),
            _cfg(quick_place_retry_attempts=1, quick_place_retry_delay_seconds=0.0),
        )

        assert len(run.place_calls) == 1
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "unknown_timeout"

    def test_empty_response_is_unknown_and_not_retried(self, monkeypatch):
        """An empty/zero-code response is not proof that nothing was sent."""
        run = ImmediateRun(monkeypatch, credit=1000.0)

        def fake_place(client, bet_info):
            run.place_calls.append(dict(bet_info))
            return {"Code": 0, "Result": {}}

        monkeypatch.setattr(tb, "place_bet", fake_place)
        run.run(
            _resolved(stake=5.0),
            _cfg(quick_place_retry_attempts=1, quick_place_retry_delay_seconds=0.0),
        )

        assert len(run.place_calls) == 1
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "unknown_timeout"

    def test_consumed_place_bet_id_is_not_resent_with_a_fresh_id(self, monkeypatch):
        """A duplicate-id error means the book already has that exact request.

        Re-sending under a freshly minted id (the old behaviour) can create a
        second ticket while the first one is still landing. The guard may claim
        the ticket; if it cannot, the placement must stop ambiguous.
        """
        run = ImmediateRun(monkeypatch, credit=1000.0)

        def raise_duplicate_id(client, bet_info):
            run.place_calls.append(dict(bet_info))
            raise RuntimeError(
                "DUPLICATE_UNIQUE_REQUEST_ID: PlaceBetId already consumed"
            )

        monkeypatch.setattr(tb, "place_bet", raise_duplicate_id)
        run.run(
            _resolved(stake=5.0),
            _cfg(quick_place_retry_attempts=1, quick_place_retry_delay_seconds=0.0),
        )

        assert len(run.place_calls) == 1
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "unknown_timeout"
        text = "\n".join(run.sink)
        assert "already consumed" in text
        assert "not re-sending" in text


class TestQuickRetryCannotDoublePlace:
    def test_rejection_without_reference_blocks_quick_retry(self, monkeypatch):
        """A definitive rejection is not proof that no ticket exists.

        The first PlaceBet may be accepted a few seconds later even though the
        response said Rejected. When no reference came back, the old guard
        answered CLEAR immediately and the quick retry produced a second ticket
        5 seconds later. A missing reference after an attempt must fail closed.
        """
        sink: List[str] = []
        place_calls: List[Dict[str, Any]] = []

        async def fake_log(message: str) -> None:
            sink.append(str(message))

        def fake_place(client, bet_info):
            place_calls.append(dict(bet_info))
            # Explicit rejection with no placement reference.
            return {"Code": -1, "Result": {"PlacementData": None}}

        async def fake_refresh(client_api, bet_info, cfg, **_kwargs) -> bool:
            return True

        async def fake_confirm(*args, **kwargs) -> bool:
            raise AssertionError("a rejected attempt must not reach confirmation")

        monkeypatch.setattr(tb, "log_message", fake_log)
        monkeypatch.setattr(tb, "place_bet", fake_place)
        monkeypatch.setattr(tb, "_refresh_line_before_retry", fake_refresh)
        monkeypatch.setattr(tb, "_confirm_and_finalize_placement", fake_confirm)
        monkeypatch.setattr(
            tb,
            "is_duplicate_running_bet",
            lambda client, resolved: GuardResult.CLEAR,
        )
        monkeypatch.setattr(tb, "verify_resolved_players", lambda resolved: None)
        monkeypatch.setattr(tb, "_schedule_reaction", lambda *a, **k: None)

        cfg = _cfg(
            quick_place_retry_attempts=2,
            quick_place_retry_delay_seconds=0.0,
            place_retry_on_rejection=True,
            fail_closed_on_unknown_guard=True,
        )
        asyncio.run(
            tb._place_bet_immediately(
                _BalanceClient(1000.0),
                _resolved(stake=5.0),
                cfg,
                CHAT,
                MSG_ID,
            )
        )

        assert len(place_calls) == 1
        text = "\n".join(sink)
        assert "inconclusive" in text
        assert "fail-closed" in text


class TestDefinitiveRejection:
    def test_empty_zero_code_is_not_definitive(self):
        assert tb._placement_result_is_definitive_rejection(
            {"Code": 0, "Result": {}}
        ) is False

    def test_negative_code_is_definitive(self):
        assert tb._placement_result_is_definitive_rejection(
            {"Code": -1, "Result": {"PlacementData": None}}
        ) is True

    def test_explicit_rejected_flag_is_definitive(self):
        assert tb._placement_result_is_definitive_rejection(
            {"Code": 0, "Result": {"PlacementData": [{"Rejected": True}]}}
        ) is True

    def test_explicit_failed_flag_is_definitive(self):
        assert tb._placement_result_is_definitive_rejection(
            {"Code": 0, "Result": {"PlacementData": [{"PlacedSuccessfully": False}]}}
        ) is True

    def test_nonzero_return_code_is_definitive(self):
        assert tb._placement_result_is_definitive_rejection(
            {
                "Code": 0,
                "Result": {
                    "PlacementData": [
                        {"PlacedSuccessfully": True, "ReturnCode": -1}
                    ]
                },
            }
        ) is True


class TestDefinitiveSkipState:
    def test_definitive_skip_unmarks_ingress_markers(self):
        resolved = _resolved(bet_signature="sig-skip")
        state_mod.mark_bet_for_message(CHAT, MSG_ID)
        state_mod.mark_bet_signature("sig-skip")
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True

        tb._finalize_placement_outcome(
            resolved,
            CHAT,
            MSG_ID,
            PlacementOutcomeReason.SKIPPED_TOLERANCE,
            detail="api odds below tolerance",
        )

        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_signature("sig-skip") is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None

    def test_ambiguous_timeout_keeps_ingress_markers(self):
        resolved = _resolved(bet_signature="sig-timeout")
        state_mod.mark_bet_for_message(CHAT, MSG_ID)
        state_mod.mark_bet_signature("sig-timeout")

        tb._finalize_placement_outcome(
            resolved,
            CHAT,
            MSG_ID,
            PlacementOutcomeReason.UNKNOWN_TIMEOUT,
            detail="ambiguous outcome",
        )

        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.has_bet_signature("sig-timeout") is True
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None


class TestRelatedBetMessages:
    def test_all_known_messages_get_the_placed_reaction(self, monkeypatch):
        sig = "sig-related"
        state_mod.add_bet_message(sig, CHAT, 101)
        state_mod.add_bet_message(sig, CHAT, 102)

        reactions = []

        def fake_reaction(chat, mid, emoji, **_kwargs):
            reactions.append((int(mid), emoji))

        monkeypatch.setattr(tb, "_schedule_reaction", fake_reaction)
        monkeypatch.setattr(tb, "_TELEGRAM_CLIENT", None)

        resolved = {"bet_signature": sig, "match_date": "2026-12-07"}
        asyncio.run(
            tb._update_bet_messages_for_signature(
                CHAT, 99, resolved, tb.REACTION_PLACED
            )
        )

        # The triggering message is skipped (the caller already reacted to it).
        assert reactions == [(101, tb.REACTION_PLACED), (102, tb.REACTION_PLACED)]
        assert state_mod.has_bet_for_message(CHAT, 101) is True
        assert state_mod.has_bet_for_message(CHAT, 102) is True


# ---------------------------------------------------------------------------
# M18 metric — false "sent to the bookmaker" claims under fault injection
# ---------------------------------------------------------------------------


def _measure_m18(patch) -> Dict[str, Any]:
    """Fault-injection measurement for §3.4 M18.

    The three skip paths that used to fall into the shared "sent to the
    bookmaker" tail are driven; the metric counts how many of them emitted the
    false claim. After the fix each must be 0.
    """
    runs = []

    tolerance = LadderRun(patch, payload="PIN:1.80")
    tolerance.run(_cfg(odds_tolerance=0.05))
    runs.append(tolerance)

    rejected = ("rejected", {"Bookie": "ISN", "Status": "Rejected"})
    refresh = LadderRun(
        patch,
        refresh_results=[False, False],
        place_effects=[None, None, None],
        poll_results=[rejected],
    )
    refresh.run()
    runs.append(refresh)

    submit = LadderRun(
        patch,
        refresh_results=[True, True],
        place_effects=[RuntimeError("boom")] * 3,
    )
    submit.run()
    runs.append(submit)

    false_claims = sum(
        1 for r in runs if any("sent to the bookmaker" in m for m in r.sink)
    )
    return {"scenarios": len(runs), "M18_false_sent_claims": false_claims}


class TestM18:
    def test_no_false_sent_claims_for_skip_paths(self, monkeypatch):
        report = _measure_m18(monkeypatch)
        assert report["scenarios"] == 3
        assert report["M18_false_sent_claims"] == 0


if __name__ == "__main__":
    import json

    patch = _ManualPatch()
    try:
        print(json.dumps(_measure_m18(patch), indent=2))
    finally:
        patch.restore()