"""Tests for the decision record (plan §1.2).

The decision record exists to make F34 detectable: three different skip paths
all report the same "bookmaker timeout" message, so after the fact you cannot
tell a correct skip from a bug. These tests pin the schema, because §8.1's
refactor-invariance harness diffs these dicts -- a field that drifts in or out
would read as a behavior change.

Run: python -m pytest tests/test_decision_record.py -q
"""
from __future__ import annotations

import json

import pytest

from telegram_bot.dry_run import (
    SKIP_REASONS,
    STAGES,
    DecisionLog,
    DecisionRecord,
)

# The §1.2 schema. Every key must be present on every record, whatever the path.
REQUIRED_FIELDS = {
    "decision_id",
    "tip_hash",
    "stage",
    "outcome",
    "reason",
    "selection",
    "selection_type",
    "odds",
    "stake",
    "game_id",
    "line_id",
    "bookie",
    "confidence",
    "market_type",
    "game_type",
    "skip_reason",
    "guard_results",
}


class TestSchemaCompleteness:
    def test_all_required_fields_present(self) -> None:
        record = DecisionRecord()
        assert set(record.to_dict()) == REQUIRED_FIELDS

    def test_fields_present_even_on_the_simplest_record(self) -> None:
        """Keys must never be conditionally absent -- §8.1 diffs these dicts, and
        a key present on only some paths would read as a behavior change."""
        record = DecisionRecord().skip(stage="guard", skip_reason="GUARD_UNKNOWN")
        assert set(record.to_dict()) == REQUIRED_FIELDS

    def test_no_extra_fields_leak_into_the_record(self) -> None:
        """``created_at`` is internal and deliberately not part of the compared
        dict (see §8.1's excluded list)."""
        record = DecisionRecord()
        assert "created_at" not in record.to_dict()

    def test_record_is_json_serializable(self) -> None:
        record = DecisionRecord(tip_text="Arsenal v Chelsea @ 1.9")
        record.absorb({"odds": "1.91", "stake": "7.5", "gameId": 123})
        assert json.loads(json.dumps(record.to_dict()))


class TestStageAndOutcome:
    def test_default_stage_is_parse(self) -> None:
        assert DecisionRecord().stage == "parse"

    @pytest.mark.parametrize("stage", STAGES)
    def test_every_declared_stage_is_accepted(self, stage: str) -> None:
        assert DecisionRecord().at_stage(stage).stage == stage

    def test_unknown_stage_is_rejected(self) -> None:
        """A typo'd stage would break §8.1 comparison rather than being ignored."""
        with pytest.raises(ValueError):
            DecisionRecord().at_stage("plce")

    def test_skip_sets_outcome_and_reason(self) -> None:
        record = DecisionRecord().skip(
            stage="guard", skip_reason="GUARD_DUPLICATE_RUNNING_BET"
        )
        assert record.outcome == "SKIP"
        assert record.skip_reason == "GUARD_DUPLICATE_RUNNING_BET"
        assert record.reason == "GUARD_DUPLICATE_RUNNING_BET"

    def test_skip_accepts_a_longer_human_reason(self) -> None:
        record = DecisionRecord().skip(
            stage="guard",
            skip_reason="GUARD_ODDS_BELOW_TOLERANCE",
            reason="API odds 1.80 below tip 1.91, tolerance 0.05",
        )
        assert record.skip_reason == "GUARD_ODDS_BELOW_TOLERANCE"
        assert "1.80" in record.reason

    def test_free_text_skip_reason_is_rejected(self) -> None:
        """skip_reason must be a stable enum; free text makes §8.1 flaky."""
        with pytest.raises(ValueError) as exc:
            DecisionRecord().skip(stage="guard", skip_reason="something went wrong")
        assert "SKIP_REASONS" in str(exc.value)

    def test_failed_is_distinct_from_skip(self) -> None:
        """F34 lives in this distinction: a skip is correct, a failure is not."""
        failed = DecisionRecord().failed(stage="place", reason="API 502")
        assert failed.outcome == "FAILED"
        assert failed.skip_reason is None


class TestSkipReasonVocabulary:
    def test_reasons_are_unique(self) -> None:
        assert len(SKIP_REASONS) == len(set(SKIP_REASONS))

    def test_reasons_are_upper_snake_case(self) -> None:
        """Stability convention -- a reworded reason is a behavior change."""
        for reason in SKIP_REASONS:
            assert reason == reason.upper(), reason
            assert " " not in reason, reason

    def test_vocabulary_covers_the_known_defects(self) -> None:
        """Each fail-open / correctness finding has a reason to record itself."""
        required = {
            "GUARD_DUPLICATE_RUNNING_BET",  # F31
            "GUARD_UNKNOWN",  # F32
            "GUARD_ODDS_BELOW_TOLERANCE",  # F33
            "GUARD_INSUFFICIENT_BALANCE",  # F37
            "SELECTION_UNMATCHED",  # F16
            "PARTICIPANTS_MISMATCH",  # F28
            "MARKET_TYPE_UNRESOLVED",  # F36
            "GUARD_BOOKMAKER_REJECTED",  # F34
        }
        assert required <= set(SKIP_REASONS)

    def test_every_reason_is_usable(self) -> None:
        """No dead vocabulary -- an unused reason suggests a missing code path."""
        for reason in SKIP_REASONS:
            record = DecisionRecord().skip(stage="guard", skip_reason=reason)
            assert record.skip_reason == reason


class TestGuardResults:
    def test_guards_are_recorded_including_passes(self) -> None:
        """The whole point: a guard that ran but is unrecorded is
        indistinguishable from one that never ran (the F32 failure mode)."""
        record = (
            DecisionRecord()
            .record_guard("duplicate_running_bet", "PASS")
            .record_guard("balance", "SKIP")
            .record_guard("odds_tolerance", "UNKNOWN")
        )
        assert record.to_dict()["guard_results"] == {
            "duplicate_running_bet": "PASS",
            "balance": "SKIP",
            "odds_tolerance": "UNKNOWN",
        }

    def test_guard_values_are_stringified(self) -> None:
        """GuardResult enum members must serialize to stable strings for §8.1."""
        record = DecisionRecord().record_guard("g", 1)
        assert record.to_dict()["guard_results"]["g"] == "1"

    def test_re_recording_a_guard_overwrites(self) -> None:
        record = (
            DecisionRecord()
            .record_guard("g", "UNKNOWN")
            .record_guard("g", "PASS")
        )
        assert record.to_dict()["guard_results"]["g"] == "PASS"

    def test_guard_results_are_copied_not_aliased(self) -> None:
        """Otherwise a caller mutating the returned dict would corrupt the record."""
        record = DecisionRecord().record_guard("g", "PASS")
        snapshot = record.to_dict()
        snapshot["guard_results"]["g"] = "MUTATED"
        assert record.to_dict()["guard_results"]["g"] == "PASS"


class TestAbsorb:
    def test_absorbs_resolved_bet_fields(self) -> None:
        record = DecisionRecord().absorb(
            {
                "selection": "Arsenal",
                "selection_type": "home",
                "gameId": 42,
                "marketTypeId": 1,
                "gameType": "H",
                "stake": "7.5",
                "odds": "1.91",
                "_confidence": "medium",
            }
        )
        data = record.to_dict()
        assert data["selection"] == "Arsenal"
        assert data["selection_type"] == "home"
        assert data["game_id"] == 42
        assert data["market_type"] == 1
        assert data["game_type"] == "H"
        assert data["stake"] == 7.5
        assert data["odds"] == 1.91
        assert data["confidence"] == "medium"

    def test_absorb_tolerates_none(self) -> None:
        assert DecisionRecord().absorb(None).to_dict()["selection"] is None

    def test_absorb_ignores_unparseable_numbers(self) -> None:
        """Must never raise on an unfamiliar fixture -- an exception here would
        replace a real skip reason with a crash."""
        record = DecisionRecord().absorb({"odds": "not-a-number", "stake": None})
        assert record.to_dict()["odds"] is None

    def test_absorb_prefers_first_populated_alias(self) -> None:
        record = DecisionRecord().absorb({"gameId": 1, "eventId": 2})
        assert record.to_dict()["game_id"] == 1

    def test_absorb_skips_empty_values(self) -> None:
        record = DecisionRecord().absorb({"selection": "", "bookie": "ISN"})
        data = record.to_dict()
        assert data["selection"] is None
        assert data["bookie"] == "ISN"


class TestTipHash:
    def test_same_text_hashes_identically(self) -> None:
        assert DecisionRecord(tip_text="Arsenal v Chelsea").tip_hash == DecisionRecord(
            tip_text="Arsenal v Chelsea"
        ).tip_hash

    def test_whitespace_and_case_are_normalized(self) -> None:
        """Otherwise a reformatting refactor changes every hash and §8.1's diff
        drowns in noise."""
        assert (
            DecisionRecord(tip_text="Arsenal  v\nChelsea").tip_hash
            == DecisionRecord(tip_text="arsenal v chelsea").tip_hash
        )

    def test_different_text_hashes_differently(self) -> None:
        assert DecisionRecord(tip_text="a").tip_hash != DecisionRecord(tip_text="b").tip_hash

    @pytest.mark.parametrize("junk", ["", "   ", None, 42])
    def test_empty_or_invalid_text_hashes_to_empty_string(self, junk: object) -> None:
        """Stable and non-raising, so §8.1 doesn't see a random value change."""
        assert DecisionRecord(tip_text=junk).tip_hash == ""


class TestLogLine:
    def test_line_is_single_line(self) -> None:
        """Read in bulk when diagnosing, so an embedded newline would break
        log parsing."""
        record = DecisionRecord(tip_text="a\nb")
        record.skip(stage="guard", skip_reason="GUARD_UNKNOWN", reason="line1\nline2")
        assert "\n" not in record.to_log_line()

    def test_line_names_the_skip_reason(self) -> None:
        record = DecisionRecord().skip(
            stage="guard", skip_reason="GUARD_DUPLICATE_RUNNING_BET"
        )
        assert "GUARD_DUPLICATE_RUNNING_BET" in record.to_log_line()

    def test_line_includes_guards(self) -> None:
        record = DecisionRecord().record_guard("dup_guard", "PASS").record_guard("bal", "SKIP")
        line = record.to_log_line()
        assert "dup_guard=PASS" in line
        assert "bal=SKIP" in line

    def test_line_handles_no_guards(self) -> None:
        assert "guards=[]" in DecisionRecord().to_log_line()


class TestDecisionLog:
    def test_collects_records(self) -> None:
        log = DecisionLog()
        log.new(tip_text="a")
        log.new(tip_text="b")
        assert len(log.records) == 2

    def test_new_returns_the_record(self) -> None:
        log = DecisionLog()
        assert log.new() in log.records

    def test_count_by_outcome(self) -> None:
        log = DecisionLog()
        log.new().skip(stage="guard", skip_reason="GUARD_UNKNOWN")
        log.new().skip(stage="guard", skip_reason="GUARD_UNKNOWN")
        log.new().failed(stage="place", reason="502")
        assert log.count() == 3
        assert log.count("SKIP") == 2
        assert log.count("FAILED") == 1
        assert log.count("PLACE") == 0

    def test_skip_reason_counts(self) -> None:
        log = DecisionLog()
        log.new().skip(stage="guard", skip_reason="GUARD_UNKNOWN")
        log.new().skip(stage="guard", skip_reason="GUARD_UNKNOWN")
        log.new().skip(stage="parse", skip_reason="PARSE_FAILED")
        assert log.skip_reason_counts() == {"GUARD_UNKNOWN": 2, "PARSE_FAILED": 1}

    def test_as_dicts_is_json_serializable(self) -> None:
        """This is the oracle's raw material, consumed by the §8.1 diff."""
        log = DecisionLog()
        log.new(tip_text="a").skip(stage="guard", skip_reason="GUARD_UNKNOWN")
        json.dumps(log.as_dicts())