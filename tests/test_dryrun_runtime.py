"""Runtime verification of the dry-run wiring in telegram_bot.py.

``test_dryrun_wiring.py`` checks the wiring by source inspection (AST), which
catches the shape of a mistake but not its runtime effect. This module drives
``enqueue_bet_placement`` for real, with only the deepest layer stubbed, so the
ordering invariant is asserted against observable state:

    when ``enqueue_bet_placement`` reaches the placement step, no bet marker
    may already exist.

That single property is what makes dry-run safe. If a marker were written
earlier in the function, the next real run would see it and skip the tip, and
the bet would be lost with nothing in any log to explain why.

Run: python -m pytest tests/test_dryrun_runtime.py -q
"""
from __future__ import annotations
import copy

import asyncio
from typing import Any, Dict, List

import pytest

import telegram_bot.pending_store as pending_mod
import telegram_bot.telegram_bot as tb
from telegram_bot import state as state_mod
from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.validation import GuardResult

CHAT = "@testchannel"
MSG_ID = 4242


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(pending_mod, "PENDING_DIR", str(tmp_path / "pending"))
    state_mod.suppress_state_writes(False)
    yield
    state_mod.suppress_state_writes(False)


@pytest.fixture
def captured_cfg(monkeypatch):
    """Point ``load_config`` inside telegram_bot at a controllable dict.

    ``enqueue_bet_placement`` re-reads config itself rather than trusting the
    caller's copy, which is deliberate: it means a mid-run toggle is honoured.
    The tests therefore have to intercept the read, not just pass a dict in.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["bet_queue_enabled"] = False  # take the immediate path
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))
    return cfg


def _resolved() -> Dict[str, Any]:
    return {
        "uuid": "uuid-dryrun",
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
        "odds": 1.9,
        "api_odds": 1.9,
        "bet_signature": "sig-dryrun-1",
    }


def _stub_placement(monkeypatch, sink: List[Dict[str, Any]]) -> None:
    """Replace the placement coroutine, recording state at entry.

    Everything above it -- the ingress marker write, the flag stamping, the
    suppression toggle -- still runs for real, which is exactly the span under
    test. Only the API-facing leaf is replaced.
    """

    async def fake_place(client_api, resolved, cfg, chat, message_id, original_message=None):
        sink.append(
            {
                "dry_run_flag": resolved.get("_dry_run"),
                "marker_present": state_mod.has_bet_for_message(chat, message_id),
                "signature_present": state_mod.has_bet_signature(
                    resolved.get("bet_signature", "")
                ),
                "suppressed": state_mod.state_writes_suppressed(),
            }
        )
        return None

    monkeypatch.setattr(tb, "_place_bet_immediately", fake_place)


def _noop_logger(monkeypatch, sink: List[str]) -> None:
    async def fake_log(message: str) -> None:
        sink.append(str(message))

    monkeypatch.setattr(tb, "log_message", fake_log)


class FakeAccount:
    """Enough account surface for ``_place_bet_immediately``'s balance check."""

    def get_account_summary(self) -> Dict[str, Any]:
        return {"Result": {"Credit": 1000.0, "Outstanding": 0.0, "Currency": "EUR"}}


def stub_leaf_dependencies(monkeypatch, seen: List[Dict[str, Any]]) -> None:
    """Stub everything beneath ``_place_bet_immediately``'s dry-run block.

    The span under test is the function entry through the ``place_bet`` call, so
    only leaves are replaced. Every guard above ``place_bet`` still executes for
    real; otherwise the test would only be exercising the stub.
    """
    monkeypatch.setattr(tb, "is_duplicate_running_bet", lambda client, resolved: GuardResult.CLEAR)
    monkeypatch.setattr(tb, "_last_attempt_already_placed", lambda client, r: GuardResult.CLEAR)
    monkeypatch.setattr(tb, "verify_resolved_players", lambda resolved: None)
    monkeypatch.setattr(tb, "_bet_already_placed", lambda client, resolved: GuardResult.CLEAR)

    def fake_place_bet(client, bet_info):
        seen.append(
            {
                "dry_run_flag": bet_info.get("_dry_run"),
                "suppressed": state_mod.state_writes_suppressed(),
            }
        )
        # Structurally valid, so is_bet_submitted_ao takes the normal branch.
        return {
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

    monkeypatch.setattr(tb, "place_bet", fake_place_bet)

    # Short-circuit the confirmation ladder. It sits well past the span under
    # test, and driving it for real walks a ~15s acceptance poll against the
    # client -- pure test latency. True is its own "handled, stop here" return.
    async def fake_confirm(client_api, result, resolved, cfg, chat, message_id) -> bool:
        return True

    monkeypatch.setattr(tb, "_confirm_and_finalize_placement", fake_confirm)


class TestNoMarkerExistsWhenPlacementStarts:
    """The core safety property, asserted at runtime."""

    def test_dryrun_leaves_no_marker_at_placement_time(self, monkeypatch, captured_cfg):
        captured_cfg["placement_dry_run"] = True
        sink: List[Dict[str, Any]] = []
        _stub_placement(monkeypatch, sink)
        _noop_logger(monkeypatch, [])

        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )

        assert len(sink) == 1, "placement was not reached"
        assert sink[0]["dry_run_flag"] is True
        assert sink[0]["marker_present"] is False, (
            "the ingress dedup marker existed before placement during a dry run; "
            "the next real run would skip this tip and the bet would be lost"
        )
        assert sink[0]["signature_present"] is False, (
            "the bet signature marker existed before placement during a dry run"
        )
        assert sink[0]["suppressed"] is True

    def test_live_mode_does_write_the_marker_at_placement_time(
        self, monkeypatch, captured_cfg
    ):
        """The control.

        Without this, a broken ``enqueue_bet_placement`` that never marks
        anything would make the dry-run test above pass for the wrong reason --
        and would silently disable deduplication in production.
        """
        captured_cfg["placement_dry_run"] = False
        sink: List[Dict[str, Any]] = []
        _stub_placement(monkeypatch, sink)
        _noop_logger(monkeypatch, [])

        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )

        assert sink[0]["dry_run_flag"] is False
        assert sink[0]["marker_present"] is True
        assert sink[0]["signature_present"] is True
        assert sink[0]["suppressed"] is False


class TestPostRunState:
    def test_dryrun_leaves_state_file_clean(self, monkeypatch, captured_cfg):
        captured_cfg["placement_dry_run"] = True
        _stub_placement(monkeypatch, [])
        _noop_logger(monkeypatch, [])

        state_mod.set_last_id(CHAT, 100)
        before = (state_mod.get_last_id(CHAT), state_mod.has_bet_signature("sig-dryrun-1"))

        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )

        assert state_mod.get_last_id(CHAT) == before[0]
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_signature("sig-dryrun-1") is False

    def test_live_mode_records_state(self, monkeypatch, captured_cfg):
        captured_cfg["placement_dry_run"] = False
        _stub_placement(monkeypatch, [])
        _noop_logger(monkeypatch, [])

        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )

        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.has_bet_signature("sig-dryrun-1") is True


class TestDryRunThenLiveLeavesNoResidue:
    def test_a_tip_can_still_be_placed_afterwards(self, monkeypatch, captured_cfg):
        """The operator flow: dry run, inspect, disable, go live.

        The whole reason suppression is centralised is that this must not lose a
        bet. If a marker leaked, the live pass below would be silently skipped.
        """
        _stub_placement(monkeypatch, [])
        _noop_logger(monkeypatch, [])

        captured_cfg["placement_dry_run"] = True
        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False

        captured_cfg["placement_dry_run"] = False
        sink: List[Dict[str, Any]] = []
        _stub_placement(monkeypatch, sink)
        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )
        assert sink[0]["dry_run_flag"] is False
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True

    def test_live_then_dryrun_does_not_disturb_live_markers(
        self, monkeypatch, captured_cfg
    ):
        """Turning dry-run on must not erase or bypass what live mode recorded."""
        _stub_placement(monkeypatch, [])
        _noop_logger(monkeypatch, [])

        captured_cfg["placement_dry_run"] = False
        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID)
        )
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True

        captured_cfg["placement_dry_run"] = True
        asyncio.run(
            tb.enqueue_bet_placement(object(), _resolved(), captured_cfg, CHAT, MSG_ID + 1)
        )
        # The earlier live marker is intact and still readable.
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.has_bet_for_message(CHAT, MSG_ID + 1) is False


class TestFlagIsAuthoritativeAtTheLeaf:
    """Drive the REAL ``_place_bet_immediately`` and observe the flag it applies.

    An earlier version of this class stubbed the function under test and
    reimplemented its logic, so it passed whether or not the production code was
    correct -- a tautological test that a mutation check proved worthless. These
    call the real coroutine and stub only the leaves beneath it (see
    :func:`stub_leaf_dependencies`): the two duplicate guards, the player
    verifier, the "already placed" check, the account summary and the network leaf
    ``place_bet``. Everything from the function entry down to ``place_bet`` runs
    for real, which is the span where the flag is stamped.
    """

    def _run_leaf(
        self, monkeypatch, cfg: Dict[str, Any], *, stamped: bool
    ) -> List[Dict[str, Any]]:
        seen: List[Dict[str, Any]] = []
        stub_leaf_dependencies(monkeypatch, seen)
        _noop_logger(monkeypatch, [])

        bet = _resolved()
        bet["_dry_run"] = stamped  # whatever the enqueue-time stamp was

        asyncio.run(tb._place_bet_immediately(FakeAccount(), bet, cfg, CHAT, MSG_ID))
        return seen

    def test_leaf_stamps_true_when_config_turns_dryrun_on(
        self, monkeypatch, captured_cfg
    ):
        """A job enqueued while dry-run was OFF, executed after it was turned on.

        ``_place_bet_immediately`` is the queue worker's ``place_fn``, so this is
        an ordinary occurrence, not a contrived one. The stale ``False`` must be
        overwritten or real money moves during a diagnostic mode.
        """
        captured_cfg["placement_dry_run"] = True
        seen = self._run_leaf(monkeypatch, captured_cfg, stamped=False)

        assert seen, "place_bet was never reached -- this test is not exercising the path"
        assert seen[0]["dry_run_flag"] is True, (
            "the leaf kept the stale False; a real PlaceBet would have gone out "
            "during a dry run"
        )
        assert seen[0]["suppressed"] is True

    def test_leaf_stamps_false_when_config_turns_dryrun_off(
        self, monkeypatch, captured_cfg
    ):
        """The mirror case: a job enqueued mid-dry-run, executed after it ends.

        Equally load-bearing. A stale ``True`` would make the bot silently stop
        placing bets after the operator turned dry-run off -- indistinguishable
        from a broken bot, with real money left on the table.
        """
        captured_cfg["placement_dry_run"] = False
        seen = self._run_leaf(monkeypatch, captured_cfg, stamped=True)

        assert seen, "place_bet was never reached -- this test is not exercising the path"
        assert seen[0]["dry_run_flag"] is False, (
            "the leaf kept a stale True; the bot would silently stop placing bets "
            "after dry-run was turned off"
        )
        assert seen[0]["suppressed"] is False

    @pytest.mark.parametrize("config_value", [True, False])
    def test_flag_and_suppression_never_disagree(
        self, monkeypatch, captured_cfg, config_value: bool
    ):
        """A divergence is the dangerous state: real money moves while the markers
        are discarded, leaving no evidence anywhere that a bet was placed.
        """
        captured_cfg["placement_dry_run"] = config_value
        seen = self._run_leaf(monkeypatch, captured_cfg, stamped=not config_value)

        assert seen[0]["dry_run_flag"] is config_value
        assert seen[0]["suppressed"] is config_value

    def test_no_marker_is_written_when_the_leaf_places(self, monkeypatch, captured_cfg):
        """Belt and braces at the leaf, independent of the choke point.

        ``_place_bet_immediately`` writes markers on several of its own exit paths
        (duplicate detected, insufficient balance, player mismatch). In dry-run
        none of those may persist. The matching live-mode control lives in
        :class:`TestLeafOwnMarkerWritesAreSuppressed`, which probes one of those
        exit paths directly.
        """
        captured_cfg["placement_dry_run"] = True
        self._run_leaf(monkeypatch, captured_cfg, stamped=False)

        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_signature("sig-dryrun-1") is False


class TestLeafOwnMarkerWritesAreSuppressed:
    """``_place_bet_immediately`` has marker writes of its own, on its guard-exit
    paths (telegram_bot.py:2039-2048 and the retry ladders). Those are separate
    from the choke point's ingress write, so they need their own coverage.

    The duplicate-detected path is the probe: it is the earliest such exit, needs
    no further mocking, and matters most -- marking a duplicate as processed is
    what stops it being retried.

    Note the marker write on the *success* path is not here: it lives deeper, in
    ``_submit_and_confirm_placement``, so asserting it from this span would be
    asserting a different function's behaviour.
    """

    def _run_with_duplicate_detected(self, monkeypatch, cfg) -> List[Dict[str, Any]]:
        seen: List[Dict[str, Any]] = []
        stub_leaf_dependencies(monkeypatch, seen)
        # Only change: the duplicate guard now reports a hit.
        monkeypatch.setattr(tb, "is_duplicate_running_bet", lambda client, resolved: GuardResult.DUPLICATE)
        _noop_logger(monkeypatch, [])
        asyncio.run(
            tb._place_bet_immediately(FakeAccount(), _resolved(), cfg, CHAT, MSG_ID)
        )
        return seen

    def test_dryrun_suppresses_the_leaf_duplicate_marker(self, monkeypatch, captured_cfg):
        captured_cfg["placement_dry_run"] = True
        self._run_with_duplicate_detected(monkeypatch, captured_cfg)

        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_signature("sig-dryrun-1") is False

    def test_live_mode_writes_the_leaf_duplicate_marker(self, monkeypatch, captured_cfg):
        """Control for the assertion above -- without it, a leaf that never marked
        anything would satisfy the dry-run case for the wrong reason."""
        captured_cfg["placement_dry_run"] = False
        self._run_with_duplicate_detected(monkeypatch, captured_cfg)

        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is True
        assert state_mod.has_bet_signature("sig-dryrun-1") is True





