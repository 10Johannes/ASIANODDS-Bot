"""Dry-run mode tests (plan §1.1).

Dry-run is the keystone of the remediation plan: it is the only way to observe a
placement decision without committing money, and therefore the only way to tell
"correctly skipped a bad bet" from "broke the bot" once Phase 2 starts failing
guards closed.

The tests below pin the five properties the plan calls out, plus the failure
modes that would be most damaging if dry-run itself were wrong:

* ``PlaceBet`` must never be called (no money moves)
* no state markers may be written (else the next real run skips a live bet)
* the catch-up cursor must not advance (else tips vanish from every replay path)
* the synthetic marker must be unforgeable by a real API response
* decisions must be identical to live mode apart from the placement result

Run: python -m pytest tests/test_dry_run.py -q
"""
from __future__ import annotations

import json
import os
import tempfile

import pytest

from tests.fakes import FakeResponse, FakeSession
from telegram_bot import state as state_mod
from telegram_bot.betting import place_bet
from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.dry_run import (
    DecisionLog,
    DecisionRecord,
    dry_run_enabled,
    is_synthetic_reference,
    is_synthetic_result,
    should_suppress_state,
    synthetic_place_result,
    synthetic_placement_reference,
)


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Point state.json at a temp file and reset the suppression flag.

    Without this the tests would read and write the real state.json next to the
    repo, and one ordering of assertions would poison the next.
    """
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(state_mod, "STATE_FILE", str(state_file))
    state_mod.suppress_state_writes(False)
    yield state_file
    state_mod.suppress_state_writes(False)


@pytest.fixture
def bet_info() -> dict:
    """A realistic resolved bet, as build_place_bet_payload expects to receive."""
    return {
        "uuid": "test-uuid-1",
        "gameId": 987654,
        "eventId": 987654,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "HomeOdds",
        "bookie_odds": "ISN:-0.84",
        "stake": 7.5,
        "ao_home": "Arsenal",
        "ao_away": "Chelsea",
        "selection": "Arsenal",
        "selection_type": "home",
        "odds": 1.91,
        "api_odds": 1.9,
        "bet_signature": "sig-arsenal-chelsea-1",
    }


@pytest.fixture
def client() -> "object":
    """Authenticated client with a fake transport that records every call."""
    session = FakeSession()
    from telegram_bot.api import AsianOddsClient

    c = AsianOddsClient(
        username="dryrun",
        password="dryrun",
        session=session,
        one_shot_session=session,
    )
    c._ao_token = "t"
    c._ao_key = "k"
    c._service_url = "https://fake.local/api"
    c._is_registered = True
    c._last_activity = float("inf")
    return c


# --- The five plan-mandated properties -------------------------------------


class TestNoPlaceBetCall:
    def test_dryrun_makes_no_place_bet_call(self, client, bet_info) -> None:
        """The money guarantee: zero PlaceBet requests reach the transport."""
        client.session.route("PlaceBet", FakeResponse({"Code": 0, "Result": {}}))
        bet_info["_dry_run"] = True

        place_bet(client, bet_info)

        assert client.session.calls_to("PlaceBet") == []

    def test_live_mode_does_call_place_bet(self, client, bet_info) -> None:
        """The control. Without this, a bug that suppressed all placements would
        make the dry-run test above pass for entirely the wrong reason."""
        from tests.test_api_seam import accepted_bet

        client.session.route("PlaceBet", accepted_bet())
        bet_info.pop("_dry_run", None)

        result = place_bet(client, bet_info)

        assert len(client.session.calls_to("PlaceBet")) == 1
        assert not is_synthetic_result(result)

    def test_total_request_count_is_lower_in_dryrun(self, client, bet_info) -> None:
        from tests.test_api_seam import accepted_bet

        client.session.route("PlaceBet", accepted_bet())

        bet_info["_dry_run"] = True
        place_bet(client, bet_info)
        dry_calls = client.session.call_count

        bet_info.pop("_dry_run", None)
        place_bet(client, bet_info)
        live_calls = client.session.call_count - dry_calls

        assert live_calls == dry_calls + 1


class TestNoStateMarkers:
    def test_dryrun_writes_no_bet_done_marker(self, isolated_state, bet_info) -> None:
        state_mod.mark_bet_for_message("@chan", 555)
        assert state_mod.has_bet_for_message("@chan", 555) is True

        state_mod.suppress_state_writes(True)
        state_mod.mark_bet_for_message("@chan", 556)

        assert state_mod.has_bet_for_message("@chan", 556) is False
        # The pre-existing marker is untouched.
        assert state_mod.has_bet_for_message("@chan", 555) is True

    def test_dryrun_writes_no_signature_marker(self) -> None:
        state_mod.suppress_state_writes(True)
        state_mod.mark_bet_signature("sig-abc")

        assert state_mod.has_bet_signature("sig-abc") is False

    def test_live_mode_still_writes_markers(self) -> None:
        """Control: suppression must be reversible, or turning dry-run on once
        would permanently disable deduplication."""
        state_mod.suppress_state_writes(False)
        state_mod.mark_bet_signature("sig-xyz")
        assert state_mod.has_bet_signature("sig-xyz") is True

    def test_suppression_leaves_state_file_untouched(self, isolated_state) -> None:
        state_mod.set_last_id("@chan", 100)
        state_mod.flush_state()  # coalesced write must be on disk before snapshot
        before = isolated_state.read_text()

        state_mod.suppress_state_writes(True)
        state_mod.mark_bet_for_message("@chan", 1)
        state_mod.mark_bet_signature("s")
        state_mod.set_last_id("@chan", 999)
        state_mod.flush_state()  # no-op under suppression; file unchanged

        assert isolated_state.read_text() == before

    def test_should_suppress_follows_dry_run_flag(self) -> None:
        assert should_suppress_state({"placement_dry_run": True}) is True
        assert should_suppress_state({"placement_dry_run": False}) is False
        assert should_suppress_state({}) is False
        assert should_suppress_state(None) is False


class TestCursorDoesNotAdvance:
    def test_dryrun_advances_no_cursor(self, isolated_state) -> None:
        state_mod.set_last_id("@chan", 42)
        assert state_mod.get_last_id("@chan") == 42

        state_mod.suppress_state_writes(True)
        state_mod.set_last_id("@chan", 43)

        # Still 42, so catch-up will replay messages 43+ once dry-run is off.
        assert state_mod.get_last_id("@chan") == 42

    def test_cursor_reads_still_work_while_suppressed(self) -> None:
        """Reads must not be suppressed -- guards need to see existing markers."""
        state_mod.set_last_id("@chan", 7)
        state_mod.mark_bet_signature("existing")

        state_mod.suppress_state_writes(True)

        assert state_mod.get_last_id("@chan") == 7
        assert state_mod.has_bet_signature("existing") is True


class TestSyntheticMarkerIsUnforgeable:
    def test_dry_run_marker_cannot_come_from_api(self) -> None:
        """A realistic real PlaceBet response must never be treated as synthetic.

        This is the property that makes the whole mode safe to reason about: if a
        real response could be mistaken for a synthetic one, results would be
        quietly discarded as diagnostics.
        """
        real = {
            "Code": 0,
            "Result": {
                "PlacementData": {
                    "BetPlacementReference": "a1b2c3d4-1234-5678-9012-abcdef123456",
                    "ReferenceNumber": "REF-9",
                    "Status": "ACCEPTED",
                    "Stake": 7.5,
                    "Odds": 1.9,
                }
            },
        }
        assert is_synthetic_result(real) is False

    @pytest.mark.parametrize(
        "malicious",
        [
            {"Code": 0, "_dry_run": True, "Result": {}},
            {"_dry_run": True},
            {"_dry_run": "true", "Result": {"PlacementData": [{"BetPlacementReference": "DRYRUN-x"}]}},
            {"_dry_run": 1, "Result": {"PlacementData": [{"BetPlacementReference": "DRYRUN-x"}]}},
            {"Code": 0, "Result": {"PlacementData": [{"BetPlacementReference": "DRYRUN-forged"}]}},
        ],
        ids=[
            "marker-without-placementdata",
            "marker-only",
            "string-marker-not-bool",
            "int-marker-not-bool",
            "dryrun-prefix-without-marker",
        ],
    )
    def test_partial_forgeries_are_rejected(self, malicious: dict) -> None:
        """Both conditions are required: the strict-True marker AND the reference
        prefix. A response satisfying only one is not ours."""
        assert is_synthetic_result(malicious) is False

    @pytest.mark.parametrize("junk", [None, [], "string", 42, {}])
    def test_non_dict_results_are_not_synthetic(self, junk: object) -> None:
        assert is_synthetic_result(junk) is False

    def test_our_own_result_is_recognised(self) -> None:
        assert is_synthetic_result(synthetic_place_result()) is True

    def test_references_cannot_collide_with_real_ones(self) -> None:
        refs = {synthetic_placement_reference() for _ in range(200)}
        assert len(refs) == 200
        assert all(r.startswith("DRYRUN-") for r in refs)

    def test_synthetic_result_survives_json_round_trip(self) -> None:
        """It crosses a logging boundary, so it must be plain serializable data
        with the marker intact."""
        result = synthetic_place_result(game_id=1, stake=5.0, odds=1.9)
        revived = json.loads(json.dumps(result))
        assert is_synthetic_result(revived) is True
        assert revived["Result"]["PlacementData"][0]["BetPlacementReference"].startswith(
            "DRYRUN-"
        )

    def test_placement_data_is_a_list_of_records(self) -> None:
        """is_bet_submitted_ao (:306) iterates PlacementData.

        A dict here raises AttributeError deep in the placement path rather than
        returning False, so the shape is part of the contract.
        """
        placements = synthetic_place_result()["Result"]["PlacementData"]
        assert isinstance(placements, list)
        assert isinstance(placements[0], dict)


class TestIsSyntheticReference:
    """Plan section 1.1: the acceptance poll keys off the reference prefix."""

    def test_generated_reference_is_synthetic(self) -> None:
        assert is_synthetic_reference(synthetic_placement_reference()) is True

    @pytest.mark.parametrize(
        "ref",
        ["", None, "a1b2c3d4-1234-5678-9012-abcdef123456", "REF-1", "dryrun-x"],
    )
    def test_real_or_malformed_references_are_not_synthetic(self, ref: object) -> None:
        # Case-sensitive and prefix-anchored: a real GUID cannot match, and a
        # lowercase lookalike must not be mistaken for ours.
        assert is_synthetic_reference(ref) is False


class TestSyntheticResultIsStructurallyValid:
    def test_result_passes_the_api_submission_check(self) -> None:
        """The synthetic result must satisfy ``is_bet_submitted_ao``.

        If it does not, the pipeline takes the retry ladder in dry-run, which
        would exercise the wrong code path and misreport the decision.
        """
        from telegram_bot.betting import extract_placement_reference, is_bet_submitted_ao

        result = synthetic_place_result(game_id=42, stake=7.5)
        assert is_bet_submitted_ao(result) is True
        assert extract_placement_reference(result).startswith("DRYRUN-")

    def test_placement_data_is_present(self) -> None:
        """api.py:751-754 raises unless Result.PlacementData exists."""
        result = synthetic_place_result()
        assert result["Result"]["PlacementData"] is not None

    def test_result_declares_itself_synthetic(self) -> None:
        """Honesty: downstream code must be able to tell the user nothing was
        placed rather than claiming a real confirmation."""
        message = synthetic_place_result()["Result"]["PlacementData"][0]["Message"]
        assert "dry run" in message.lower()


class TestConfigDefault:
    def test_dry_run_defaults_off(self) -> None:
        """A diagnostic mode must never be the default -- that would silently
        stop the bot placing real bets."""
        assert DEFAULT_CONFIG["placement_dry_run"] is False

    def test_dry_run_enabled_only_for_true(self) -> None:
        assert dry_run_enabled({"placement_dry_run": True}) is True
        assert dry_run_enabled({"placement_dry_run": False}) is False
        assert dry_run_enabled({"placement_dry_run": "yes"}) is True  # truthy
        assert dry_run_enabled({"placement_dry_run": ""}) is False
        assert dry_run_enabled({}) is False
        assert dry_run_enabled(None) is False

    def test_dry_run_is_independent_of_force_flags(self) -> None:
        """force_incoming/force_outgoing must not imply or suppress dry-run."""
        cfg = {"force_incoming": True, "force_outgoing": True}
        assert dry_run_enabled(cfg) is False
        cfg["placement_dry_run"] = True
        assert dry_run_enabled(cfg) is True


class TestDebugFileNotWrittenInDryRun:
    def test_no_debug_file_is_created(self, client, bet_info, tmp_path) -> None:
        """betting.place_bet writes debug_placebet_response.json on every live
        placement. In dry-run that file would describe a bet that never happened,
        which is worse than not writing it."""
        cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            bet_info["_dry_run"] = True
            place_bet(client, bet_info)
            assert not os.path.exists("debug_placebet_response.json")
        finally:
            os.chdir(cwd)