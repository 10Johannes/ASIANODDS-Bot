"""F45: the PlaceBet-response readers must agree on one shape.

The audit found (F45, HIGH) the ``PlaceBet`` ``Result`` object read two mutually
incompatible ways:

* ``is_bet_submitted_ao`` iterates a **nested** ``Result.PlacementData`` list and
  requires ``PlacedSuccessfully is True`` and ``ReturnCode == 0``.
* ``extract_placement_reference`` read a **flat** ``Result.BetPlacementReference``.

``api.py`` refuses a response whose ``Result`` lacks ``PlacementData``, so the
nested shape is the real one; whether a flat reference also exists is unverified.
If the nested shape were real and ``extract_placement_reference`` only read the
flat key, it would return "" for every real placement, ``_last_placement_reference``
would never be set, and the timeout re-place refusal -- the only guard in the money
path that fails CLOSED -- would be silently unreachable. That is a double-bet path.

Until a captured payload settles the shape, ``extract_placement_reference`` accepts
BOTH, so the failure mode is "guard fires more often than necessary" rather than
"guard never fires". These tests pin that contract and the readers' agreement, so a
later refactor cannot quietly reintroduce the silent-disable.
"""

from __future__ import annotations

import pytest

from telegram_bot.betting import extract_placement_reference, is_bet_submitted_ao
from telegram_bot.dry_run import (
    is_synthetic_result,
    synthetic_place_result,
    synthetic_placement_reference,
)

REF = "3f9c1b2a-abcdef-0001"


def _nested(ref: str = REF, *, placed: bool = True, code: int = 0):
    """A PlaceBet result in the nested shape ``is_bet_submitted_ao`` reads."""
    return {
        "Code": 0,
        "Result": {
            "PlacementData": [
                {
                    "PlacedSuccessfully": placed,
                    "ReturnCode": code,
                    "BetPlacementReference": ref,
                }
            ]
        },
    }


def _flat(ref: str = REF):
    """A PlaceBet result in the flat shape ``extract_placement_reference`` read."""
    return {"Code": 0, "Result": {"BetPlacementReference": ref}}


class TestExtractPlacementReference:
    def test_nested_shape_yields_the_reference(self):
        assert extract_placement_reference(_nested()) == REF

    def test_flat_shape_yields_the_reference(self):
        assert extract_placement_reference(_flat()) == REF

    def test_flat_reference_takes_precedence_when_both_are_present(self):
        both = {
            "Code": 0,
            "Result": {
                "BetPlacementReference": "FLAT",
                "PlacementData": [{"BetPlacementReference": "NESTED"}],
            },
        }
        assert extract_placement_reference(both) == "FLAT"

    def test_nested_record_without_a_reference_yields_empty(self):
        assert extract_placement_reference(_nested(ref="")) == ""

    @pytest.mark.parametrize(
        "result",
        [
            None,
            {},
            {"Result": None},
            {"Result": "not-a-dict"},
            {"Result": {}},
            {"Result": {"PlacementData": []}},
        ],
    )
    def test_unreadable_results_yield_empty_string(self, result):
        assert extract_placement_reference(result) == ""


class TestIsBetSubmittedAo:
    def test_nested_success_is_submitted(self):
        assert is_bet_submitted_ao(_nested()) is True

    def test_nested_reference_without_success_flags_is_submitted(self):
        """A reference proves the request reached the book.

        If this is read as "not submitted", the caller re-sends a live bet and
        the first ticket is accepted seconds later -- a guaranteed duplicate.
        """
        result = {
            "Code": 0,
            "Result": {
                "PlacementData": [
                    {"BetPlacementReference": "REF-X"},
                ]
            },
        }
        assert is_bet_submitted_ao(result) is True

    def test_explicit_rejection_is_not_submitted(self):
        assert is_bet_submitted_ao(_nested(placed=False)) is False

    def test_nonzero_return_code_is_not_submitted(self):
        assert is_bet_submitted_ao(_nested(code=-1)) is False

    def test_negative_result_code_is_not_submitted(self):
        result = _nested()
        result["Code"] = -200
        assert is_bet_submitted_ao(result) is False

    @pytest.mark.parametrize("result", [None, {}, {"Code": 0, "Result": {}}])
    def test_missing_placement_data_is_not_submitted(self, result):
        # ``api.py`` relies on this: a Result without PlacementData is not a placement.
        assert is_bet_submitted_ao(result) is False


class TestReadersAgreeOnARealResponse:
    """The F45 invariant: a real (nested) placement is seen by both readers."""

    def test_both_readers_see_the_nested_reference(self):
        result = _nested()
        assert is_bet_submitted_ao(result) is True
        assert extract_placement_reference(result) == REF

    def test_the_readers_cannot_diverge_silently(self):
        # If a future refactor drops support from either reader, one of these
        # fails -- which is the whole point of pinning the pair.
        for result in (_nested(), _flat()):
            if is_bet_submitted_ao(result):
                assert extract_placement_reference(result), (
                    "a submitted placement must expose a reference, or the "
                    "timeout re-place guard is silently disabled (F45)"
                )


class TestSyntheticResultContract:
    def test_synthetic_result_is_recognised(self):
        result = synthetic_place_result(reference=synthetic_placement_reference())
        assert is_synthetic_result(result) is True

    def test_a_real_shaped_response_is_not_synthetic(self):
        # Section 1.1: the marker must be impossible for the live API to produce.
        assert is_synthetic_result(_nested()) is False

    def test_synthetic_result_satisfies_both_readers(self):
        result = synthetic_place_result(reference=synthetic_placement_reference())
        assert is_bet_submitted_ao(result) is True
        assert extract_placement_reference(result).startswith("DRYRUN-")
