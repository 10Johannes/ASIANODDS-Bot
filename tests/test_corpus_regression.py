"""Corpus regression harness -- makes M4, M5, M6 and M7 measurable.

Run:  python -m pytest tests/test_corpus_regression.py -q
Report: python tests/record_corpus_baseline.py

What this is for
----------------
Phase 2's fixes all *reduce* the number of bets placed: F16 stops the silent
"home" default, F28 stops one team being mistaken for another, F31 stops the
duplicate guard from under-matching. Every one of those will show up as "fewer
bets", which is indistinguishable from "broke the bot" unless there is a
recorded before-picture. This module is that before-picture, and it turns the
before-picture into an assertion.

Three properties, in order of importance
----------------------------------------
1. **Drift lock.** Observed behaviour must still equal the hand-verified
   characterisation for every row. Any change anywhere in parsing or the
   duplicate guard fails here, including changes nobody intended.

2. **No unexplained divergence.** A row may disagree with its ground truth only
   if it declares which finding explains it. A new disagreement with a blank
   ``defect`` fails the suite. This is what stops the corpus being quietly
   re-labelled to match whatever the code happens to do -- the failure mode that
   would make a "characterization baseline" worthless.

3. **Pinned baseline counts.** M4/M5/M6/M7 are asserted at their exact measured
   values, so the numbers in the plan cannot drift away from reality.

And one property that is easy to get wrong
-----------------------------------------
**The suite must not pass vacuously.** If every defect-tagged row were removed,
the remaining rows would all agree with their labels and every assertion would
still hold. So there is an explicit test that each finding named in the corpus is
actually exercised -- the same reasoning as the standalone socket-guard CI job.
"""
from __future__ import annotations
import copy

import csv
import io
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import corpus_spec as spec  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.parser import parse_bet_message  # noqa: E402
from telegram_bot.validation import GuardResult, is_duplicate_running_bet  # noqa: E402

CORPUS_DIR = HERE / "corpus"
MESSAGES_DIR = CORPUS_DIR / "messages"

# Measured baselines. Phase 2 targets all four at 0; changing a number here is a
# deliberate act that belongs in the commit message, not a side effect of editing
# a test.
#
# M4 and M5 are ZERO as of the F31 fix (remediation plan section 2.3). Before it
# they were 4 and 3: the guard compared team names by *substring containment*,
# which both missed real duplicates ("Man Utd" vs "Manchester United" placed a
# SECOND bet -- D03/D04/D06/D07) and blocked distinct clubs ("Inter" vs "Inter
# Miami" -- D09). One comparison error produced errors in both directions, so a
# single count could never have described it; hence two.
#
# The replacement is canonical *equality* plus a small, curated alias table
# (validation._CLUB_ALIASES). As with M6/M7 above, zero is derived from live
# observation, not asserted from the constant, so any regression that makes a
# duplicate row disagree with its ground truth re-populates M4 or M5 immediately.
# The pre-fix numbers survive as a property: spec-row defect histories and the
# per-row notes record what each row used to do.
BASELINE_M4 = 0  # missed duplicates  -> a SECOND bet gets placed
BASELINE_M5 = 0  # false blocks       -> a legitimate bet is never placed
#
# M6 and M7 are ZERO as of the F16 fix (remediation plan section 2.1). Before it
# they were 5 and 5: five tips were placed on a side the matcher had refused to
# name, because both fallback sites read `fuzzy or "home"`. The fix made both
# sites abstain instead, so the parser now returns None and places nothing.
#
# Zero here does NOT mean the corpus stopped measuring anything. It means the
# defect it was built to measure is gone, and the two tests below that would catch
# it coming back are:
#
#   * any re-introduction of a default puts a side back on these rows, and
#     M6/M7 leave zero immediately (they are derived from live observation, not
#     asserted to be zero from a constant), and
#   * a *different* kind of regression -- a row that starts resolving wrongly for
#     an unrelated reason -- lands in M6 too, because M6 is simply "observed side
#     disagrees with ground truth", with no reference to F16 at all.
#
# The pre-fix numbers are not lost: spec.pre_fix_wrong_side_rows() re-derives them
# from ground truth and the (unchanged) fallback-branch set, so 5 and 4 survive as
# a property of the corpus rather than as a stale constant.
BASELINE_M6 = 0
BASELINE_M7 = 0

# ---------------------------------------------------------------------------
# The cost of the fix, tracked as its own quantity
# ---------------------------------------------------------------------------
# Fixing "wrong bet" by producing "no bet" is only safe if the conversion is
# counted. M6 and M7 both go to zero the moment the parser refuses everything,
# so on their own they would cheerfully endorse a parser that places nothing at
# all -- the most catastrophic regression the bot could have, and one that looks
# like perfect safety on this page.
#
# REFUSED_ROWS is the counterweight: the set of tips that used to place and now
# do not. M12 (bets per day) is its live counterpart; this is its corpus
# counterpart. Any change that raises REFUSED_ROWS above 9 has over-blocked, and
# any change that lowers it has re-introduced a guess -- neither is visible in M6.
BASELINE_REFUSED = 9

# The nine are NOT one population, and reading them as one produces a figure that
# is wrong in the direction that matters -- it overstates the win.
#
#   correctly refused (2)  T22, T25. Ground truth is "ambiguous", so placing no
#                          bet is the *goal*. This is the fix working exactly as
#                          intended: previously both were placed on "home".
#
#   missed bets       (7)  Ground truth is a real side, so a bet SHOULD be
#                          placed and is not. This is the M12-relevant cost --
#                          every one of these is a stake the tipster wanted and
#                          the bot silently declined. A refusal here is safer
#                          than the wrong side it replaces, but it is not free
#                          and it is not a win.
#
# The seven split by what they did before the fix:
#
#   were WRONG before (3)  T06, T12, T18 -- placed on "home" against an "away"
#                          truth. Refusing them stops a bad bet AND loses a good
#                          one; net effect depends on the odds, and the corpus
#                          records the conversion rather than pretending it is
#                          unambiguous.
#   were RIGHT before (4)  T11, T15, T16, T17 -- placed on the correct side by
#                          luck. These are a straight regression in volume, and
#                          they are the number a matcher improvement (section
#                          2.2) is supposed to win back.
BASELINE_REFUSED_CORRECTLY = 2
BASELINE_REFUSED_MISSED_BETS = 7
BASELINE_REFUSED_WAS_CORRECT = 4
BASELINE_REFUSED_MISSED_WAS_WRONG = 3

# ---------------------------------------------------------------------------
# M7 was ambiguous as originally written, so the ambiguity is resolved in code
# ---------------------------------------------------------------------------
# "Unresolved-name silent-default rate" admits two readings, and they differ:
#
#   (a) every row that reached the fallback branch            -> 9 rows
#   (b) every *wrong-side* row that reached it                -> 5 rows  == pre-fix M6
#
# Both are defensible and they measure different things. (a) counts how often the
# parser guesses; (b) counts how often the guess costs money. M7 is (b) -- which
# is why it went to zero with the fix while (a), the row count, did not move at
# all. The set in (a) is still exactly nine rows; what changed is that the branch
# now abstains instead of answering "home".
#
# M7 == M6 was load-bearing before the fix: it meant no route to a wrong-side bet
# avoided the default, so closing the default closed M6. Both are now zero, and
# the invariant that replaces it is stronger -- see
# test_every_placed_side_is_confirmed_by_the_matcher -- asserting that no *placed*
# tip got its side from the fallback branch at all.
BASELINE_RIGHT_BY_ACCIDENT = 4
BASELINE_PRE_FIX_M6 = 5

FINDINGS_TAGGED = sorted(
    {d for row in spec.TIPS + spec.DUPLICATES for d in str(row["defect"]).split("|") if d}
)


def _config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    # Mirrors tests/test_parser.py so the corpus cannot depend on the operator's
    # live config.json. Notably placement_dry_run is irrelevant here: this harness
    # calls the parser and the guard directly, never the placement path.
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}
    return cfg


class _ProbeClient:
    """Client surface for the duplicate guard -- the only two methods it calls."""

    def __init__(self, rows):
        self._rows = rows

    def get_running_bets(self):
        return {"Code": 0, "Data": list(self._rows)}

    def parse_running_bets(self, data):
        return list(data.get("Data") or [])


# ---------------------------------------------------------------------------
# Observation (module scope: the corpus is small and immutable, and recomputing
# it per test would run the parser 17xN times for no benefit)
# ---------------------------------------------------------------------------


def _observe_tips():
    cfg = _config()
    out = {}
    for row in spec.TIPS:
        parsed = parse_bet_message(str(row["message"]), cfg)
        out[str(row["id"])] = None if parsed is None else {
            "selection_type": parsed.get("selection_type"),
            "selection": parsed.get("selection"),
        }
    return out


def _observe_duplicates():
    out = {}
    for row in spec.DUPLICATES:
        home, away, sel_type = row["cand"]
        client = _ProbeClient([row["rb"]] if row["rb"] else [])
        bet = {
            "home": home,
            "away": away,
            "selection_type": sel_type,
            "gameType": row["game_type"],
        }
        if sel_type is None:
            # D22 needs the key ABSENT, not empty: the guard's fallback is
            # `or "home"`, which "" would also trigger, but an empty string would
            # additionally change the `.lower()` result path. Absent is the shape
            # that actually represents "the parser did not say".
            bet.pop("selection_type")
        try:
            out[str(row["id"])] = bool(
                is_duplicate_running_bet(client, bet) is GuardResult.DUPLICATE
            )
        except Exception as exc:  # noqa: BLE001 - a raising guard is a finding
            out[str(row["id"])] = f"RAISED {type(exc).__name__}: {exc}"
    return out


OBSERVED_TIPS = _observe_tips()
OBSERVED_DUPES = _observe_duplicates()

TIP_TRUTH = {str(r["id"]): str(r["selection_type"]) for r in spec.TIPS}
TIP_DEFECT = {str(r["id"]): str(r["defect"]) for r in spec.TIPS}
TIP_SELECTION = {str(r["id"]): str(r["selection"]) for r in spec.TIPS}
DUPE_TRUTH = {str(r["id"]): bool(r["expect_duplicate"]) for r in spec.DUPLICATES}
DUPE_DEFECT = {str(r["id"]): str(r["defect"]) for r in spec.DUPLICATES}
# M4/M5 describe production behaviour, so unreachable cases are excluded from the
# counts while remaining covered by the drift lock and the control assertions.
DUPE_REACHABLE = {str(r["id"]): spec.dupe_reachable(r) for r in spec.DUPLICATES}

M4_ROWS = [
    rid
    for rid, t in DUPE_TRUTH.items()
    if DUPE_REACHABLE[rid] and t and OBSERVED_DUPES.get(rid) is False
]
M5_ROWS = [
    rid
    for rid, t in DUPE_TRUTH.items()
    if DUPE_REACHABLE[rid] and not t and OBSERVED_DUPES.get(rid) is True
]
# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------
# A refusal (parse_bet_message returning None) is a first-class outcome after F16,
# not a parsing failure. Mapping it to a token here rather than at each call site
# is what keeps the rest of this file from subscripting None on exactly the nine
# rows the fix changed -- which would have read as "the harness is broken" instead
# of "the harness is reporting a refusal".
def observed_outcome(rid: str) -> str:
    obs = OBSERVED_TIPS.get(rid)
    return spec.REFUSED if obs is None else str(obs["selection_type"])


OBSERVED = {rid: observed_outcome(rid) for rid in TIP_TRUTH}
EXPECTED_REFUSED = sorted(spec.rows_expected_refused())

M6_ROWS = [
    rid
    for rid, t in TIP_TRUTH.items()
    if OBSERVED[rid] != spec.REFUSED and OBSERVED[rid] != t
]
M7_ROWS = [
    rid for rid in M6_ROWS if OBSERVED[rid] == "home" and TIP_TRUTH[rid] != "home"
]
# Every row whose side is decided at the fallback branch rather than by a match.
SILENT_DEFAULT_ROWS = sorted(spec.REACHED_BY_SILENT_DEFAULT)
# Split as they were BEFORE the fix, by whether guessing cost money. Derived from
# ground truth, so these two survive the fix that erased the behaviour they name.
PRE_FIX_WRONG = sorted(spec.pre_fix_wrong_side_rows())
RIGHT_BY_ACCIDENT = sorted(spec.pre_fix_right_by_accident())
# What the fix did with all nine: refused them. This is the cost half of the
# result, and without it M6 = 0 is indistinguishable from "the parser stopped
# placing bets", which would be the worst regression in the repository.
REFUSED_ROWS = sorted(rid for rid in TIP_TRUTH if OBSERVED[rid] == spec.REFUSED)
# Split the refusals by whether refusing was the right answer at all. Ground truth
# "ambiguous" means no side is correct, so a refusal there is the goal, not a cost.
REFUSED_CORRECTLY = sorted(rid for rid in REFUSED_ROWS if TIP_TRUTH[rid] == "ambiguous")
REFUSED_MISSED_BETS = sorted(rid for rid in REFUSED_ROWS if TIP_TRUTH[rid] != "ambiguous")
# ...and the missed bets by what the pre-fix code had been doing with them.
REFUSED_MISSED_WAS_RIGHT = sorted(set(REFUSED_MISSED_BETS) & set(RIGHT_BY_ACCIDENT))
REFUSED_MISSED_WAS_WRONG = sorted(set(REFUSED_MISSED_BETS) & set(PRE_FIX_WRONG))


# ---------------------------------------------------------------------------
# 1. The corpus itself must be well-formed
# ---------------------------------------------------------------------------


class TestCorpusIsWellFormed:
    def test_every_row_has_a_unique_id(self):
        ids = [str(r["id"]) for r in spec.TIPS] + [str(r["id"]) for r in spec.DUPLICATES]
        assert len(ids) == len(set(ids)), "duplicate corpus ids"

    def test_every_row_has_a_recorded_characterisation(self):
        for row in spec.TIPS:
            rid = str(row["id"])
            assert rid in spec.OBSERVED_SELECTION_TYPE, f"{rid} has no observed_selection_type"
        for row in spec.DUPLICATES:
            rid = str(row["id"])
            assert rid in spec.OBSERVED_DUPLICATE, f"{rid} has no observed_duplicate"

    def test_selection_actually_appears_in_its_message(self):
        """Cheap guard against a typo'd ground-truth label.

        If the label does not literally appear in the message, the label is
        describing something other than what was parsed, and every metric
        derived from it is measuring the wrong thing.
        """
        for row in spec.TIPS:
            rid = str(row["id"])
            message = str(row["message"])
            selection = TIP_SELECTION[rid]
            if selection.lower() == "draw":
                continue  # the literal token is a market label, not a team name
            assert selection in message or selection.replace("\u00e9", "e") in message, (
                f"{rid}: labelled selection {selection!r} does not appear in the "
                f"message. Either the label or the message is wrong."
            )

    def test_every_diverging_row_declares_a_finding(self):
        """The contract that makes this a corpus and not a rubber stamp.

        A row may disagree with its ground truth only if it names the finding
        that explains it. Otherwise "fix" the corpus by relabelling and every
        metric below becomes a description of the bug rather than a measure of it.

        This covers refusals as well as wrong-side placements, which is why
        T11/T15/T16/T17 carry a defect tag they never used to need: since the fix
        they disagree with their labels by being *absent*, and an unattributed
        absence is exactly as invisible as an unattributed wrong answer.
        """
        unexplained = []
        for rid in sorted(divergent_rows()):
            if rid in DUPE_TRUTH:
                if not DUPE_DEFECT[rid]:
                    unexplained.append(f"{rid} (duplicate guard)")
            elif not TIP_DEFECT[rid]:
                unexplained.append(f"{rid} (tip parsing: {OBSERVED[rid]!r})")
        assert not unexplained, (
            "these rows disagree with their ground truth but declare no finding: "
            + ", ".join(unexplained)
            + ". Either the code regressed or a label is wrong -- resolve it "
            "explicitly rather than re-baselining."
        )

    def test_clean_rows_agree_with_truth(self):
        """Rows with no declared defect must be exactly right today.

        "Exactly right" now admits one alternative: the parser declining to place
        the tip, but only for rows the spec derives as refused. That trade is
        asserted explicitly by test_refused_rows_are_exactly_the_fallback_branch
        and by test_the_cost_of_the_fix_is_recorded_not_just_the_win, so it
        cannot slip past by being folded into "clean rows may do whatever".
        """
        for rid, truth in TIP_TRUTH.items():
            if TIP_DEFECT[rid]:
                continue
            observed = OBSERVED[rid]
            if observed == spec.REFUSED:
                assert rid in EXPECTED_REFUSED, (
                    f"{rid} is tagged clean but the parser now refuses it, and the "
                    f"spec does not predict that refusal. Either the matcher "
                    f"regressed or the row's label is wrong."
                )
                continue
            assert observed == truth, (
                f"{rid} is tagged clean but now resolves to "
                f"{observed!r}, not {truth!r}"
            )

    def test_selection_extraction_is_exact(self):
        """The name the bot bets on must be the name in the tip.

        Refused rows are exempt because a refusal produces no bet to name -- but
        only those the spec predicts; an unexpected refusal still fails, and an
        *expected* one is caught by the pinning test rather than silently skipped
        here.
        """
        for rid, want in TIP_SELECTION.items():
            observed = OBSERVED_TIPS[rid]
            if observed is None:
                assert rid in EXPECTED_REFUSED, (
                    f"{rid} stopped parsing and is not an expected refusal"
                )
                continue
            assert observed["selection"] == want, (
                f"{rid}: selection drifted to {observed['selection']!r} from {want!r}"
            )


# ---------------------------------------------------------------------------
# 2. Drift lock
# ---------------------------------------------------------------------------


class TestNoBehaviourDrift:
    def test_tip_behaviour_matches_the_recorded_baseline(self):
        """Live parser output must equal the recorded characterisation.

        Both sides use the same token, so ``REFUSED`` is comparable here like any
        other outcome. That is deliberate: a row that starts parsing again after
        being refused is as much a behaviour change as one that stops, and before
        the refusal had its own token this test could only express the second.
        """
        drifted = []
        for row in spec.TIPS:
            rid = str(row["id"])
            want = spec.OBSERVED_SELECTION_TYPE[rid]
            got = OBSERVED[rid]
            if got != want:
                drifted.append(f"{rid}: now {got!r}, baseline says {want!r}")
        assert not drifted, (
            "parser behaviour changed:\n  "
            + "\n  ".join(drifted)
            + "\n\nIf this change is intentional (a Phase 2 fix landing), update "
            "OBSERVED_SELECTION_TYPE in tests/corpus_spec.py AND the affected "
            "expect_* labels in the same commit, so the diff shows both the code "
            "fix and the metric it moved -- and check BASELINE_REFUSED, which "
            "records how many tips the change stopped placing."
        )

    def test_duplicate_guard_matches_the_recorded_baseline(self):
        drifted = []
        for row in spec.DUPLICATES:
            rid = str(row["id"])
            want = spec.OBSERVED_DUPLICATE[rid]
            observed = OBSERVED_DUPES[rid]
            if isinstance(observed, str):
                drifted.append(f"{rid}: {observed}")
            elif observed != want:
                drifted.append(f"{rid}: now {observed}, baseline says {want}")
        assert not drifted, (
            "duplicate guard behaviour changed:\n  "
            + "\n  ".join(drifted)
            + "\n\nIf this change is intentional (a Phase 2 fix landing), update "
            "OBSERVED_* in tests/corpus_spec.py AND the affected expect_* labels "
            "in the same commit, so the diff shows both the code fix and the "
            "metric it moved."
        )

    def test_duplicate_guard_never_raises(self):
        raised = {
            rid: v for rid, v in OBSERVED_DUPES.items() if isinstance(v, str)
        }
        assert not raised, f"the duplicate guard raised: {raised}"

    def test_unreachable_rows_stay_out_of_the_metrics(self):
        """A case the live path cannot produce must not inflate a live metric.

        M4/M5 are meant to describe what is actually happening in production.
        D22 exercises a real defect but only on a ``bet_info`` the parser never
        produces, so counting it would overstate the problem. It is pinned here
        instead: the drift lock and the control assertions still cover it.
        """
        excluded_from_counts = {
            rid for rid, truth in DUPE_TRUTH.items() if not DUPE_REACHABLE[rid]
        }
        assert excluded_from_counts == spec.UNREACHABLE_ROWS, (
            f"unreachable rows drifted: {sorted(excluded_from_counts)} declared "
            f"as {sorted(spec.UNREACHABLE_ROWS)}. Re-audit each one -- if it has "
            f"become reachable, move it into the counts and raise the baseline."
        )
        for rid in spec.UNREACHABLE_ROWS:
            assert rid not in M4_ROWS and rid not in M5_ROWS, (
                f"{rid} is declared unreachable but was counted"
            )
            if OBSERVED_DUPES[rid] != DUPE_TRUTH[rid]:
                assert DUPE_DEFECT[rid], (
                    f"{rid} is excluded from the counts AND diverges from its "
                    f"ground truth, so the divergence must be explained by a "
                    f"declared finding -- otherwise the exclusion just hides it"
                )
            row = next(r for r in spec.DUPLICATES if str(r["id"]) == rid)
            assert len(str(row["note"])) > 120, (
                f"{rid} is excluded from the metrics; its note must explain why, "
                f"not merely assert that it is unreachable"
            )

    def test_unreachable_rows_are_documented(self):
        """An excluded row need not be a defect -- but it must be deliberate.

        Exclusion is a statement about production *reachability* (the live parser
        cannot emit the case), not about correctness. After the F31 fix D22 is
        correct yet still unreachable, so requiring excluded rows to be wrong
        would force a fixed case into a production metric it can never affect.
        What must hold instead:

          * the row declares reachability consistently with the exclusion set, so
            the per-row ``reachable`` field and ``UNREACHABLE_ROWS`` cannot drift
            apart (one saying "count me", the other "do not");
          * it carries a recorded observation, so the drift lock actually pins it
            (``test_duplicate_guard_matches_the_recorded_baseline`` iterates every
            row, excluded ones included);
          * its note is substantive.

        The strong requirement -- an excluded *diverging* row must declare a
        finding -- lives in ``test_unreachable_rows_stay_out_of_the_metrics``.
        """
        for rid in spec.UNREACHABLE_ROWS:
            row = next(r for r in spec.DUPLICATES if str(r["id"]) == rid)
            if "reachable" in row:
                assert bool(row["reachable"]) == spec.dupe_reachable(row), (
                    f"{rid}: reachable={row['reachable']!r} disagrees with "
                    f"UNREACHABLE_ROWS membership"
                )
            assert rid in spec.OBSERVED_DUPLICATE, (
                f"{rid} is excluded but has no recorded observation to pin it"
            )
            assert len(str(row["note"])) > 120, (
                f"{rid} is excluded from the metrics; its note must explain why"
            )


# ---------------------------------------------------------------------------
# 3. Pinned baselines -- these are the numbers the plan quotes
# ---------------------------------------------------------------------------


class TestBaselineCounts:
    def test_m4_missed_duplicates(self):
        assert len(M4_ROWS) == BASELINE_M4, (
            f"M4 baseline moved: {sorted(M4_ROWS)} "
            f"(expected {BASELINE_M4} rows: {sorted(spec_rows_for(M4_ROWS))})"
        )

    def test_m5_false_blocks(self):
        assert len(M5_ROWS) == BASELINE_M5, (
            f"M5 baseline moved: {sorted(M5_ROWS)}"
        )

    def test_m6_wrong_side_bets(self):
        """M6 is zero, and zero is a result rather than an absence of measurement.

        M6 is derived from live observation on every run: it is "the parser placed
        a side that disagrees with ground truth", with no reference to F16. It is
        zero because the fix removed the only route to a wrong-side bet, not
        because the rows stopped being checked -- the 18 rows that still place are
        compared against their labels exactly as before, and a regression on any
        of them lands here.
        """
        assert len(M6_ROWS) == BASELINE_M6, (
            f"M6 baseline moved: {sorted(M6_ROWS)}"
        )

    def test_m7_silent_home_defaults(self):
        assert len(M7_ROWS) == BASELINE_M7, (
            f"M7 baseline moved: {sorted(M7_ROWS)}"
        )

    def test_m7_is_a_subset_of_m6(self):
        """M7 counts the dangerous direction, so it cannot exceed M6."""
        assert set(M7_ROWS) <= set(M6_ROWS)

    def test_m7_equals_m6_and_that_is_load_bearing(self):
        """Both are zero, and both must reach zero by the same route.

        Before the fix this asserted M7 == M6 == 5: that no wrong-side bet avoided
        the default, which is what made "close the default and M6 follows" true.
        The equality survives the fix in the only form that still means anything
        when neither set can be non-empty -- see
        test_every_placed_side_is_confirmed_by_the_matcher for the non-vacuous
        replacement, and PRE_FIX_WRONG below for the number this used to pin.
        """
        assert set(M7_ROWS) == set(M6_ROWS), (
            f"M7 is no longer equal to M6.\n"
            f"  wrong-side rows not explained by a home default: "
            f"{sorted(set(M6_ROWS) - set(M7_ROWS))}\n"
            f"There is a second route to a wrong-side bet and it needs its own "
            f"finding."
        )

    def test_every_placed_side_is_confirmed_by_the_matcher(self):
        """No placed tip got its side from a fallback. This is M7's real meaning.

        With both M7 and M6 at zero, asserting the equality between them proves
        nothing -- two empty sets are always equal. This is the invariant the old
        equality was standing in for, and unlike it, it does not become vacuous:
        it fails the instant a default is re-introduced on ANY row, including a
        row whose guess would happen to be correct.

        That is the case the truth-divergence metrics structurally cannot see.
        A re-introduced `or "home"` on T11 changes nothing about T11's label --
        it is still home -- but this test fails, because the side would no longer
        have come from a match.
        """
        wrongly_placed = []
        wrongly_refused = []
        for row in spec.TIPS:
            rid = str(row["id"])
            _side, via_default = spec.predicted_side(row)
            placed = OBSERVED[rid] != spec.REFUSED
            if placed and via_default:
                wrongly_placed.append(rid)
            if not placed and not via_default:
                wrongly_refused.append(rid)
        assert not wrongly_placed, (
            "these tips were placed with a side decided at the fallback branch: "
            f"{sorted(wrongly_placed)}. A default has been re-introduced; M6 may "
            "still be zero because the guess happens to be right, which is exactly "
            "the failure this test exists to catch."
        )
        assert not wrongly_refused, (
            "these tips were refused even though the matcher resolves them: "
            f"{sorted(wrongly_refused)}. The refusal path has spread past the "
            "fallback branch -- a missed bet that no wrong-side metric reports."
        )

    def test_refused_rows_are_exactly_the_fallback_branch(self):
        """Refusing everything would score M6 = 0. This makes that impossible.

        The anti-vacuity guard for the whole post-fix arrangement. M6 and M7 can
        both be driven to zero by a parser that places no bets at all, so the
        refusal set is pinned to the nine rows the matcher actually fails on --
        derived from the threshold, not from observation. Over-refusal and
        under-refusal both fail here rather than showing up as quiet under-betting
        in production.
        """
        assert REFUSED_ROWS == EXPECTED_REFUSED, (
            "the set of refused tips no longer equals the set the matcher cannot "
            f"resolve.\n  refused:  {REFUSED_ROWS}\n  expected: {EXPECTED_REFUSED}\n"
            f"  over-refused:  {sorted(set(REFUSED_ROWS) - set(EXPECTED_REFUSED))}\n"
            f"  under-refused: {sorted(set(EXPECTED_REFUSED) - set(REFUSED_ROWS))}"
        )
        assert len(REFUSED_ROWS) == BASELINE_REFUSED, (
            f"refused set moved: {REFUSED_ROWS} (expected {BASELINE_REFUSED}). "
            f"Any change here changes how many tips the bot places at all -- check "
            f"M12 before accepting it."
        )

    def test_the_cost_of_the_fix_is_recorded_not_just_the_win(self):
        """Two refusals are the goal; seven are missed bets. Both must be pinned.

        M6 falling 5 -> 0 is the win, and it is the only number a wrong-side
        metric can express. Seven tips that a tipster asked to be placed are now
        not placed at all, and no wrong-side count can see that: they are simply
        absent from every metric on this page. This pins them so the trade stays
        visible in the suite that will be read when someone asks why bet volume
        dropped -- and so that a future fix cannot quietly widen the refusal set
        while M6 stays at zero.
        """
        assert len(REFUSED_CORRECTLY) == BASELINE_REFUSED_CORRECTLY, (
            f"{REFUSED_CORRECTLY} -- only the ambiguous-ground-truth rows may be "
            f"refused at no cost"
        )
        for rid in REFUSED_CORRECTLY:
            assert TIP_TRUTH[rid] == "ambiguous"
        assert len(REFUSED_MISSED_BETS) == BASELINE_REFUSED_MISSED_BETS, (
            f"missed bets moved: {REFUSED_MISSED_BETS} "
            f"(expected {BASELINE_REFUSED_MISSED_BETS}). This is the number M12 "
            f"corresponds to -- check it against live volume before accepting."
        )
        assert set(REFUSED_CORRECTLY) | set(REFUSED_MISSED_BETS) == set(REFUSED_ROWS), (
            "every refused row is either correctly refused or a missed bet"
        )
        assert set(REFUSED_CORRECTLY) & set(REFUSED_MISSED_BETS) == set()

        # ...and the missed bets by what the pre-fix code had been doing.
        assert len(REFUSED_MISSED_WAS_RIGHT) == BASELINE_REFUSED_WAS_CORRECT, (
            f"{REFUSED_MISSED_WAS_RIGHT} -- these were placed on the correct side "
            f"before the fix and are now unplaced, which is a straight volume loss "
            f"that section 2.2 exists to recover"
        )
        assert len(REFUSED_MISSED_WAS_WRONG) == BASELINE_REFUSED_MISSED_WAS_WRONG, (
            f"{REFUSED_MISSED_WAS_WRONG} -- these were placed on the wrong side "
            f"before, so refusing them stops a bad bet as well as losing a good one"
        )
        assert (
            set(REFUSED_MISSED_WAS_RIGHT) | set(REFUSED_MISSED_WAS_WRONG)
            == set(REFUSED_MISSED_BETS)
        ), "every missed bet was either right or wrong before the fix, with no third option"
        assert set(REFUSED_ROWS) >= set(PRE_FIX_WRONG), (
            "every row that used to be placed on the wrong side must now be "
            "refused -- if one of them is placing again, the default is back"
        )

    def test_right_by_accident_is_tracked(self):
        """The rows a lazy fix silently breaks must not fall out of the metrics.

        Derived from ground truth and the (unchanged) fallback-branch set rather
        than from observation, so it survives the fix that removed the behaviour
        it describes. That matters because the rows are still there: flipping a
        re-introduced default from "home" to "away" would make all four a
        wrong-side bet while M7 appeared to improve, and each row's own
        truth-vs-observation check would still pass throughout, because the label
        is right and only the code path is wrong.
        """
        assert len(RIGHT_BY_ACCIDENT) == BASELINE_RIGHT_BY_ACCIDENT, (
            f"right-by-accident set moved: {RIGHT_BY_ACCIDENT} "
            f"(expected {BASELINE_RIGHT_BY_ACCIDENT})"
        )
        assert not (set(RIGHT_BY_ACCIDENT) & set(PRE_FIX_WRONG)), (
            "a row cannot be both right-by-accident and wrong-side"
        )
        assert set(RIGHT_BY_ACCIDENT) | set(PRE_FIX_WRONG) == set(SILENT_DEFAULT_ROWS)

    def test_pre_fix_m6_is_still_reconstructable(self):
        """Before the fix, five of these nine rows were placed on the wrong side.

        The fix set M6 to zero, which is indistinguishable from the corpus having
        always been clean. This re-derives the pre-fix number from ground truth
        alone -- the fallback's value was the literal ``"home"``, so "was this row
        wrong" is a fact about the labels, not about any run -- and pins it, so a
        reader can see what section 2.1 actually changed.
        """
        assert len(PRE_FIX_WRONG) == BASELINE_PRE_FIX_M6, (
            f"pre-fix wrong-side set moved: {PRE_FIX_WRONG} "
            f"(expected {BASELINE_PRE_FIX_M6})"
        )

    def test_the_two_definitions_of_m7_are_both_reported(self):
        """Nine rows reach the branch; five of those guesses cost money.

        Collapsing these into one figure is the mistake this class exists to
        prevent. Reporting "9" as the defect would imply the fix must eliminate
        all nine, and it cannot: the branch membership is a property of the name
        matcher and did not move. Reporting "5" alone loses the fact that nine of
        27 tips have no name match at all, which is the fragility section 2.2
        exists to address.
        """
        assert len(SILENT_DEFAULT_ROWS) == BASELINE_PRE_FIX_M6 + BASELINE_RIGHT_BY_ACCIDENT, (
            f"fallback-branch rows ({len(SILENT_DEFAULT_ROWS)}) should partition "
            f"into {BASELINE_PRE_FIX_M6} money-losing + "
            f"{BASELINE_RIGHT_BY_ACCIDENT} correct-by-accident"
        )

    def test_every_m4_row_is_a_second_bet(self):
        """M4 rows are the money-losing direction; re-assert what they mean."""
        for rid in M4_ROWS:
            assert DUPE_TRUTH[rid] is True, f"{rid} is in M4 but was not expected to match"

    def test_every_m5_row_is_a_lost_bet(self):
        for rid in M5_ROWS:
            assert DUPE_TRUTH[rid] is False, f"{rid} is in M5 but was expected to match"


class TestMatcherContract:
    """Absolute pins on the matcher, independent of any corpus row.

    The corpus compares prediction against observation, which proves the corpus
    and the parser agree. It cannot prove either is *right*. These tests supply
    the external truth, and they are the reason three normalisation mutations were
    caught after the corpus stopped carrying its own copy of the normaliser.
    """

    @pytest.mark.parametrize(
        "raw,expected",
        spec.NORMALIZATION_CONTRACT,
        ids=[f"{raw!r}" for raw, _ in spec.NORMALIZATION_CONTRACT],
    )
    def test_normalisation_matches_the_documented_contract(self, raw, expected):
        got = spec.normalize_name_for_compare(raw)
        assert got == expected, (
            f"_normalize_name_for_compare({raw!r}) returned {got!r}, contract says "
            f"{expected!r}. Documented intent: lowercase, strip diacritics, reduce "
            f"punctuation to spaces, collapse runs of whitespace."
        )

    def test_normalisation_is_idempotent(self):
        """Re-normalising an already-normalised name must not change it.

        Worth pinning because every comparison site normalises both sides, and a
        non-idempotent normaliser would make "same team" depend on which spelling
        reached it first.
        """
        for raw, _ in spec.NORMALIZATION_CONTRACT:
            if raw is None:
                continue
            once = spec.normalize_name_for_compare(raw)
            assert spec.normalize_name_for_compare(once) == once, (
                f"{raw!r} -> {once!r} -> "
                f"{spec.normalize_name_for_compare(once)!r} is not stable"
            )

    def test_normalisation_is_case_and_accent_insensitive_but_not_token_insensitive(self):
        """The property the whole name-matching layer rests on.

        Case and diacritics are cosmetic, so they must fold. The rest is identity:
        'Barcelona' and 'Barcelona W' are different clubs, and 'Bayern Munich' and
        'Bayern Munich U21' are different teams. If a future normalisation change
        starts stripping those tokens, every duplicate-guard verdict inverts.
        """
        assert spec.normalize_name_for_compare("Atlético Madrid") == spec.normalize_name_for_compare(
            "ATLETICO MADRID"
        )
        # These must stay DISTINCT -- F28/F31 both fail when they do not.
        for a, b in (
            ("Barcelona", "Barcelona W"),
            ("Bayern Munich", "Bayern Munich U21"),
            ("Real Madrid", "Real Madrid Castilla"),
            ("Everton", "Everton Reserves"),
        ):
            assert spec.normalize_name_for_compare(a) != spec.normalize_name_for_compare(b), (
                f"{a!r} and {b!r} normalise to the same string. These are different "
                f"teams; collapsing them is exactly the F28/F31 false-block bug."
            )

    def test_exact_matches_beat_fuzzy_scores(self):
        """The matcher returns ``(side, score)``, and an exact match scores 1.0.

        The tuple shape is part of the contract now, not an implementation detail:
        the score is what the parser puts in its skip message, and an operator
        reading "best fuzzy score 0.316, threshold 0.780" can tell a near miss
        (retune) from a tip naming a team that is not in the fixture (a wrong
        tip) -- which "could not match" alone cannot distinguish.
        """
        side, score = spec._best_name_match("Roma", "Roma", "Lazio")
        assert side == "home"
        assert score == 1.0, f"an exact match must score 1.0, got {score}"
        side, score = spec._best_name_match("Lazio", "Roma", "Lazio")
        assert side == "away"
        assert score == 1.0, f"an exact match must score 1.0, got {score}"

    def test_unrelated_names_return_none_rather_than_guessing(self):
        """The matcher's contract: None means 'I do not know', not a default.

        This is the function F16 used to defeat one layer up. Asserting it
        abstains here, and that the abstention still carries a score, is what
        makes a reintroduced ``or "home"`` downstream a *visible override of a
        deliberate abstention* rather than a fallback for missing data.
        """
        side, score = spec._best_name_match("MCFC", "Manchester United", "Manchester City")
        assert side is None, f"MCFC must not resolve, got {side!r}"
        assert 0.0 < score < spec.name_match_threshold(), (
            f"a refusal must still report how close it came; got {score}. Without "
            f"a number the skip message cannot separate a near miss from a "
            f"nonsense selection."
        )
        side, score = spec._best_name_match("Bayern Munchen", "Dortmund", "Leverkusen")
        assert side is None, f"Bayern Munchen must not resolve, got {side!r}"
        assert score < spec.name_match_threshold()

    def test_identical_participant_names_refuse_rather_than_pick_a_side(self):
        """When both participants normalise to the same name there is no side.

        Reachable only on a malformed fixture, but the alternative is a matcher
        that answers "home" for a fixture whose two teams are indistinguishable --
        a bet decided by argument order. Pinned here rather than in the corpus
        because no corpus row can carry an identical pair without every other row
        disagreeing about which team is which.
        """
        side, score = spec._best_name_match("Somewhere", "Somewhere", "Somewhere")
        assert side is None, (
            f"identical participants returned {side!r}; there is no side to pick, "
            f"and picking one is the guess F16 removed one layer up"
        )
        assert score == 1.0, (
            "the score must still reflect that the name matched perfectly, even "
            "though no side can be chosen -- otherwise the skip message reads as a "
            "near miss and the operator retunes a threshold that was never at fault"
        )

    def test_the_threshold_constant_is_the_one_the_matcher_uses(self):
        """Pin the number, so it cannot be retuned without this failing."""
        assert spec.name_match_threshold() == 0.78, (
            f"NAME_MATCH_THRESHOLD is {spec.name_match_threshold()}, not 0.78. A "
            f"retune is legitimate, but it must be a deliberate commit with the "
            f"corpus boundary rows revisited -- not a drive-by edit."
        )

    def test_tie_break_prefers_home(self, monkeypatch):
        """Unreachable in production; pinned so it is not rewritten blind.

        See spec.MATCHER_TIE_IS_PRODUCTION_REACHABLE for why no corpus row can
        exercise this branch. The threshold is lowered on the *parser* module,
        not the spec, because that is where the matcher reads it from -- an
        earlier version patched the spec's copy and silently did nothing.

        The tie-break is deliberately NOT changed to abstain. It is unreachable
        for any fixture whose two names differ, so changing it would be a
        behaviour change on a dead path -- unmeasurable, and therefore exactly
        the kind of edit section 2.1's discipline forbids. It is pinned instead,
        with the consequence recorded: **section 2.2 must invert this test** if
        token-aware matching makes a tie reachable above the cut, because at that
        point `h_score >= a_score` stops being a coin flip nobody observes and
        becomes a systematic preference for the home side on every tied fixture.
        """
        from telegram_bot import parser as parser_module

        h_score, a_score, _ = spec.name_match_score("Inter", "Inter Milan", "Inter Miami")
        assert h_score == a_score, f"fixture is no longer a tie: {h_score} vs {a_score}"
        assert max(h_score, a_score) < spec.name_match_threshold(), (
            "this fixture now clears the real threshold, so the tie-break IS "
            "reachable in production -- update MATCHER_TIE_IS_PRODUCTION_REACHABLE, "
            "invert this test so a tie abstains, and re-check which corpus rows "
            "resolve differently as a result."
        )
        monkeypatch.setattr(parser_module, "NAME_MATCH_THRESHOLD", 0.0)
        side, score = parser_module._best_name_match("Inter", "Inter Milan", "Inter Miami")
        assert side == "home", (
            f"tie-break moved to {side!r}. If this is the switch to abstaining, "
            f"that is a deliberate change: update this test AND "
            f"MATCHER_TIE_IS_PRODUCTION_REACHABLE, then re-run the corpus to see "
            f"which rows moved."
        )
        assert score == h_score, (
            "the score returned alongside a resolved side must still be the "
            "measured score, not a synthetic 1.0 -- an exact-match shortcut would "
            "show up here"
        )

    def test_the_threshold_is_read_from_the_parser_not_a_copy(self):
        """Guards against re-introducing a stale re-export in the spec.

        A module-level ``NAME_MATCH_THRESHOLD = <literal>`` in corpus_spec.py
        would compile, pass every behavioural test, and silently diverge from the
        parser the first time the parser's constant was retuned. Checked via the
        AST rather than a substring search, because the module's own comments
        mention the assignment by name.
        """
        import ast

        assert callable(spec.name_match_threshold), (
            "spec.name_match_threshold must be a function that reads through to "
            "the parser, not a bound copy of the value"
        )
        tree = ast.parse(_spec_source())
        offenders = [
            f"line {node.lineno}"
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name) and target.id == "NAME_MATCH_THRESHOLD"
        ]
        assert not offenders, (
            f"corpus_spec.py assigns NAME_MATCH_THRESHOLD directly at {offenders}, "
            f"creating a second copy of the value that can go stale without any "
            f"test failing. Read it through spec.name_match_threshold() instead."
        )


class TestAmbiguousGroundTruth:
    """Rows whose tip does not determine a side.

    The corpus needs to be able to say "this cannot be resolved", because not every
    wrong-side bet is fixable by matching better. Some tips are genuinely
    ambiguous, and the correct behaviour there is to place no bet at all.
    """

    def test_ambiguous_rows_span_both_matcher_branches(self):
        """F16 has TWO sites; ambiguity has to be expressed on both.

        parser.py resolves a side on two different branches -- :1189 for ML/HDP and
        French formats, :1201 for team totals. A fix applied to only one leaves the
        other guessing, and a corpus whose ambiguous rows all sit on one branch
        cannot see that. T22 is :1189, T25 is :1201.
        """
        by_branch = {}
        for row in spec.TIPS:
            if str(row["selection_type"]) != "ambiguous":
                continue
            by_branch.setdefault(str(row.get("path", "ml")), []).append(
                str(row["id"])
            )
        assert "ml" in by_branch and by_branch["ml"], (
            "no ambiguous row on the :1189 branch -- a fix could regress it unseen"
        )
        assert "team_totals" in by_branch and by_branch["team_totals"], (
            "no ambiguous row on the :1201 branch. F16 has two sites; if only one is "
            "represented here, a fix that touches :1189 alone will look complete "
            "while :1201 keeps guessing."
        )

    def test_ambiguous_rows_exist(self):
        ambiguous = sorted(
            rid for rid, truth in TIP_TRUTH.items() if truth == "ambiguous"
        )
        assert ambiguous, (
            "no row is labelled 'ambiguous'. If better matching genuinely resolves "
            "every tip, say so deliberately -- otherwise the corpus cannot "
            "distinguish 'fixed by matching' from 'should have been skipped'."
        )

    def test_an_ambiguous_tip_is_never_resolved_to_a_side(self):
        """An ambiguous tip is placed nowhere, or placed wrongly. Never placed.

        Both outcomes are wrong-side outcomes in the money sense, so neither is
        acceptable -- but only one of them is currently happening. ``REFUSED`` is
        the correct answer here and the reason this row exists: a fix that merely
        flips the default to ``"away"`` would satisfy a naive label comparison
        while still committing stake to a team the tip never named.
        """
        for rid, truth in TIP_TRUTH.items():
            if truth != "ambiguous":
                continue
            observed = OBSERVED[rid]
            assert observed != "ambiguous", (
                f"{rid}: the parser reports 'ambiguous', which it has no way to do "
                f"-- selection_type is home/away/draw. Either the parser grew a "
                f"refusal path (good, update the baseline) or the plumbing leaked."
            )
            if observed == spec.REFUSED:
                continue  # the correct outcome: no side, therefore no bet
            assert observed in ("home", "away", "draw"), (
                f"{rid}: the parser produced selection_type={observed!r}, which is "
                f"not a side at all."
            )
            assert observed != truth, (
                f"{rid}: resolved to {observed!r} but the tip is ambiguous. A tie "
                f"must be refused, not guessed -- guessing 'home' and guessing "
                f"'away' are equally wrong."
            )

    def test_ambiguous_rows_are_refused_or_counted_as_wrong_side(self):
        """An ambiguous row resolved to a side IS a wrong-side bet.

        The refusal branch is not an escape hatch: an ambiguous row may only be
        absent from M6 if the parser declined to place it, and that decline must
        be one the spec derives. Anything else -- a row that starts resolving for
        any reason -- is in M6, because excluding it would hide a live wrong-side
        bet from the baseline.
        """
        for rid, truth in TIP_TRUTH.items():
            if truth != "ambiguous":
                continue
            if OBSERVED[rid] == spec.REFUSED:
                assert rid in EXPECTED_REFUSED, (
                    f"{rid} is refused but the matcher resolves it -- the refusal "
                    f"has spread beyond the fallback branch"
                )
                continue
            assert rid in M6_ROWS, (
                f"{rid} is ambiguous, is being placed on "
                f"{OBSERVED[rid]!r}, and is not counted in M6. Excluding it would "
                f"hide a live wrong-side bet from the baseline."
            )


class TestTotalsPathIsNotAnF16Site:
    """parser.py:1203 -- `selection_type_val = selection_clean.upper()`.

    This is the branch that makes F16 look bigger than it is. It assigns a value that
    is neither `home` nor `away`, on the same variable as the two real defects, in the
    same 30-line block. Anyone auditing F16 by reading the block -- or by grepping for
    an assignment that is not home/away -- would 'fix' this one too, and break every
    totals bet, because the value is correct: on a totals market the selection IS the
    direction, and both consumers handle it explicitly.

    The guard is the same shape as D21's. D21 exists because every duplicate case
    shared a fixture, so the guard's away-side check could be deleted silently. Here,
    every pre-T23 row resolved through :1189, so the :1201 and :1203 branches could
    be deleted silently. Three test files in this repo make exactly that mistake
    pattern the reason for their existence.
    """

    def test_totals_rows_exist_on_both_directions(self):
        totals = [
            str(r["id"])
            for r in spec.TIPS
            if str(r.get("path", "ml")) == "totals"
        ]
        assert sorted(totals) == ["T26", "T27"], (
            f"expected one totals row per direction, found {totals}. A single "
            f"totals row cannot distinguish an inverted direction check from a "
            f"correct one -- the test passes under both implementations."
        )

    def test_totals_rows_never_reach_the_name_matcher(self):
        """A direction is not a name. Running the matcher over one is meaningless.

        If this fails, someone has started treating totals selections as team names,
        which would make `Inter` in a totals market look like a resolvable side.
        """
        for rid in ("T26", "T27"):
            row = next(r for r in spec.TIPS if str(r["id"]) == rid)
            predicted, reached_default = spec.predicted_side(row)
            assert not reached_default, (
                f"{rid} is a totals row but was derived as reaching the silent "
                f"default. The totals branch never calls _best_name_match, so this "
                f"is a bug in predicted_side -- it would corrupt M7 and the derived "
                f"REACHED_BY_SILENT_DEFAULT set without changing M6 at all."
            )
            assert predicted == OBSERVED[rid], (
                f"{rid}: predicted {predicted!r} but observed {OBSERVED[rid]!r}"
            )

    def test_a_totals_direction_is_never_scored_against_team_names(self):
        """Guard the actual claim, not just the current values.

        `predicted_side` could be made to return the right answer for T26/T27 by
        special-casing their ids. This checks the property: for any totals row, the
        matcher must not be consulted at all.
        """
        for row in spec.TIPS:
            if str(row.get("path", "ml")) != "totals":
                continue
            home, away = spec.teams_from_message(str(row["message"]))
            direction = str(row["selection"]).strip().upper()
            assert direction in ("OVER", "UNDER"), (
                f"{row['id']}: a totals row whose selection is {direction!r} is not "
                f"a direction. The branch this path names sets selection_type to the "
                f"raw selection, so anything other than OVER/UNDER is being passed "
                f"through to a consumer that only understands the two directions."
            )
            assert direction not in (home.strip(), away.strip()), (
                f"{row['id']}: totals selection collides with a team name"
            )

    def test_the_path_field_is_required_and_known(self):
        """`path` defaults to 'ml', so a wrong declaration would be invisible.

        The failure this guards against: someone adds a totals row and forgets
        `path`. `predicted_side` would then run the name matcher, report the row as
        reaching the fallback, and the derived set would gain a member that is not
        there -- with M6 and M7 both unchanged, so no pinned count would move.

        Comparison is now on `predicted_outcome`, which maps a modelled refusal to
        REFUSED. The old `or truth == "ambiguous"` exemption is gone: before the
        fix the model had to paper over ambiguous rows by predicting "home" for
        them, and now that both sides model the refusal there is nothing to
        exempt. A re-appearance of that exemption would be the model going stale.
        """
        for row in spec.TIPS:
            path = str(row.get("path", "ml"))
            assert path in ("ml", "team_totals", "totals"), (
                f"{row['id']}: unknown path {path!r}"
            )
            predicted = spec.predicted_outcome(row)
            observed = OBSERVED[str(row["id"])]
            assert predicted == observed, (
                f"{row['id']}: path={path} derives {predicted!r} but the parser "
                f"produces {observed!r}. Either the declared path is wrong or the "
                f"branch moved."
            )

    def test_rows_without_an_explicit_path_are_not_totals(self):
        """The default cannot be allowed to hide a totals row."""
        for row in spec.TIPS:
            observed = OBSERVED[str(row["id"])]
            is_direction = observed.upper() in ("OVER", "UNDER")
            declares_totals = str(row.get("path", "ml")) == "totals"
            if observed == spec.REFUSED:
                # A refusal is not a direction. Totals rows are never refused --
                # the branch does not consult the matcher -- so a refused totals
                # row would show up here as declares_totals without is_direction.
                assert not declares_totals, (
                    f"{row['id']}: a totals row was refused. The totals branch "
                    f"never calls the matcher, so it cannot refuse for F16's "
                    f"reason -- something else has started returning None."
                )
                continue
            assert is_direction == declares_totals, (
                f"{row['id']}: observed selection_type={observed!r} but path="
                f"{row.get('path', 'ml')!r}. A direction without a totals path (or a "
                f"totals path without a direction) means the branch and the label "
                f"have diverged, and predicted_side would silently derive the wrong "
                f"answer for it."
            )


def spec_rows_for(ids):
    lookup = {str(r["id"]): r for r in spec.TIPS + spec.DUPLICATES}
    return [lookup[i]["note"] for i in ids if i in lookup]


# ---------------------------------------------------------------------------
# 4. Cannot pass vacuously
# ---------------------------------------------------------------------------


class TestCorpusIsNotVacuous:
    def test_each_tagged_finding_is_actually_exercised(self):
        """Every finding named in the corpus must still change an outcome.

        Without this, deleting every defect-tagged row leaves a suite that still
        passes -- which would mean the corpus provides no protection at all while
        looking thorough.

        ``divergent_rows`` includes refusals, so a finding whose remedy is "stop
        placing this bet" still counts as exercised. That is the honest reading:
        F16's tagged rows now differ from truth by being absent rather than by
        being wrong, and the difference is still something only the labels can
        see -- a row that silently started placing again would leave this set.
        """
        divergent = divergent_rows()
        unexercised = []
        for finding in FINDINGS_TAGGED:
            tagged = set(spec.rows_with_defect(finding))
            if not (tagged & divergent):
                unexercised.append(finding)
        assert not unexercised, (
            f"these findings are tagged in the corpus but no tagged row actually "
            f"diverges from truth, so they protect nothing: {unexercised}"
        )

    def test_the_corpus_contains_failures_on_purpose(self):
        """If every row agreed with truth the corpus would be measuring nothing."""
        assert divergent_count() > 0, (
            "every corpus row now matches its ground truth. That may be good news, "
            "but it means the corpus no longer exercises any finding -- extend it "
            "with a new case rather than deleting the old ones."
        )

    def test_controls_exist_for_each_finding_family(self):
        """Each tagged finding needs both a failing row and a passing control.

        A fix that made every row 'pass' by matching everything would satisfy the
        assertions above. Only the controls -- rows that must NOT match, and rows
        that already behave correctly -- can tell an over-broad fix from a right one.
        """
        # D01/D05/D08 pass today and must keep passing (no over-blocking).
        for rid in ("D01", "D05", "D08"):
            assert rid not in M4_ROWS, f"{rid} is a passing control that now under-matches"
            assert rid not in M5_ROWS, f"{rid} is a passing control that now over-blocks"
        # D10/D11/D12/D16/D17 must keep NOT matching.
        for rid in ("D10", "D11", "D12", "D16", "D17"):
            assert rid not in M4_ROWS and rid not in M5_ROWS, (
                f"{rid} is a not-a-duplicate control that now matches"
            )
        # T04/T05/T13/T14 are exact-match controls for the F16 rows.
        for rid in ("T04", "T05", "T13", "T14"):
            assert rid not in M6_ROWS, f"{rid} is a clean control that now resolves wrong"


def divergent_rows() -> set:
    """Rows whose outcome is not their ground-truth label.

    Two ways for a TIP to get here: place the wrong side (M6), or place nothing at
    all (REFUSED). Both count as "not what the label says", which is what the
    vacuity guard is really asking -- is any finding still producing an outcome
    that only the labels notice? Before F16 was fixed the second route did not
    exist and this set was exactly M6; folding the refusals in rather than
    replacing M6 with them keeps both meanings available. Duplicate-guard rows
    (M4/M5) join through their own truth column, as they always have.
    """
    return {
        rid for rid, t in TIP_TRUTH.items() if OBSERVED[rid] != t
    } | set(M4_ROWS) | set(M5_ROWS)


def divergent_count() -> int:
    return len(divergent_rows())


class TestCorpusExplainsItsOwnBehaviour:
    """A corpus that only records outcomes cannot tell you it still understands the code.

    Every row's observed ``selection_type`` is re-derived here from the parser's
    own threshold. If the prediction matches observation for all rows, the corpus
    has a working model of the name matcher; if the threshold or the normalisation
    is retuned, the prediction breaks and the suite says the model is stale instead
    of quietly re-baselining to whatever the code now does.
    """

    def test_every_row_has_an_extractable_matchup_line(self):
        for row in spec.TIPS:
            home, away = spec.teams_from_message(str(row["message"]))
            assert home and away, (
                f"{row['id']}: no '🆚 Home vs Away' line found, so the corpus cannot "
                f"model this row. A new channel format needs the matchup pattern "
                f"added before it can be labelled."
            )

    def test_extracted_teams_match_what_the_parser_read(self):
        """The corpus's own view of the teams must equal the parser's.

        Refused rows are checked for expectedness rather than skipped silently:
        the parser returns no dict at all, so there is nothing to compare the
        teams against -- but an *unexpected* None here would be a real regression,
        and one that would otherwise surface as a confusing subscript error.
        """
        for row in spec.TIPS:
            rid = str(row["id"])
            home, away = spec.teams_from_message(str(row["message"]))
            parsed = parse_bet_message(str(row["message"]), _config())
            if parsed is None:
                assert rid in EXPECTED_REFUSED, (
                    f"{rid} stopped parsing and is not an expected refusal"
                )
                continue
            assert parsed["home"] == home, (
                f"{rid}: corpus thinks home={home!r}, parser read {parsed['home']!r}"
            )
            assert parsed["away"] == away, (
                f"{rid}: corpus thinks away={away!r}, parser read {parsed['away']!r}"
            )

    def test_the_corpus_explains_its_own_behaviour(self):
        """Predicted outcome must equal observed outcome, for every row.

        This is the assertion that makes the similarity threshold measurable
        rather than incidental. It is also what caught a labelling error during
        construction: four rows scored below the cut yet were tagged clean,
        because they reached the right answer through the fallback.

        Since the fix it does strictly more work: ``predicted_outcome`` returns
        REFUSED for exactly the rows the matcher fails on, so this now verifies
        the *decision to place nothing* as well as the side. A matcher change
        that starts resolving or failing a row breaks prediction and observation
        together here instead of being quietly re-baselined.
        """
        unexplained = []
        for row in spec.TIPS:
            rid = str(row["id"])
            predicted = spec.predicted_outcome(row)
            observed = OBSERVED[rid]
            if observed != predicted:
                unexplained.append(
                    f"{rid}: observed {observed!r} but the corpus "
                    f"model predicts {predicted!r} (best similarity "
                    f"{spec.name_match_score(str(row['selection']), *spec.teams_from_message(str(row['message'])))[2]:.3f})"
                )
        assert not unexplained, (
            "the corpus can no longer explain its own rows -- the name matcher or "
            "its threshold changed:\n  " + "\n  ".join(unexplained)
        )

    def test_silent_default_set_is_accurate(self):
        """REACHED_BY_SILENT_DEFAULT must match what the code actually does.

        Hand-set, then verified against a live derivation. If the threshold moves,
        this fails and forces a re-audit of which rows are guessing.

        The set did NOT move when F16 was fixed, and that is the point of keeping
        it: it counts rows where the fallback branch decides, which is a property
        of the matcher, not of the branch's value. The re-audit question has
        changed from "is its answer right" to "should this row be resolvable by
        section 2.2 instead of refused".
        """
        derived = spec.rows_reaching_silent_default()
        assert derived == spec.REACHED_BY_SILENT_DEFAULT, (
            "REACHED_BY_SILENT_DEFAULT is stale.\n"
            f"  recorded: {sorted(spec.REACHED_BY_SILENT_DEFAULT)}\n"
            f"  derived:  {sorted(derived)}\n"
            "Re-audit each affected row: is its score still below the cut, and is "
            "refusing it still better than guessing at it?"
        )

    def test_the_rows_that_used_to_guess_are_now_refused(self):
        """The gap a truth-divergence count cannot see, pinned from the other side.

        Pre-fix these nine rows were labelled correct and produced a side, so
        nothing looked wrong -- four of them were right only by luck. The fix
        converted every one into a refusal, and this pins that conversion against
        the HAND-SET constant rather than against the derived one.

        Three legs, deliberately: the hand-set constant says what a human believes,
        ``rows_expected_refused()`` re-derives it from the threshold, and
        ``REFUSED_ROWS`` reads it back out of a live parse. ``test_silent_default_
        set_is_accurate`` joins the first two, and
        ``test_refused_rows_are_exactly_the_fallback_branch`` joins the last two.
        A change that moves all three together -- a threshold retune that nobody
        re-audited -- is caught by the constant, which no code can rewrite.
        """
        assert REFUSED_ROWS == sorted(spec.REACHED_BY_SILENT_DEFAULT), (
            "the refused rows are no longer the hand-set fallback-branch rows.\n"
            f"  refused:  {REFUSED_ROWS}\n"
            f"  recorded: {sorted(spec.REACHED_BY_SILENT_DEFAULT)}\n"
            "Either the matcher changed and the set wants re-auditing, or a "
            "default has come back for some of them."
        )
        for rid in sorted(spec.REACHED_BY_SILENT_DEFAULT):
            assert OBSERVED[rid] == spec.REFUSED, (
                f"{rid} is recorded as reaching the fallback branch but now "
                f"produces {OBSERVED[rid]!r}. It is placing again -- the silent "
                f"default is back, and because that row's label happens to match "
                f"its guess in four of nine cases, M6 would barely move."
            )

    def test_the_threshold_is_bracketed_by_the_corpus(self):
        """Something must sit just below the cut and just above it.

        The corpus is naturally bimodal -- exact matches score 1.000 and real
        failures score far under 0.78 -- so without deliberate boundary rows the
        threshold itself is untested, and raising it from 0.78 to 0.95 changes
        nothing the suite can see. This pins that hole shut.
        """
        scores = []
        for row in spec.TIPS:
            home, away = spec.teams_from_message(str(row["message"]))
            if str(row["selection"]).lower() == "draw":
                continue
            scores.append(spec.name_match_score(str(row["selection"]), home, away)[2])
        assert scores, "no scores computed"

        threshold = spec.name_match_threshold()
        above = [s for s in scores if threshold <= s <= threshold + 0.10]
        below = [s for s in scores if threshold - 0.10 <= s < threshold]
        assert above, (
            f"no row scores within 0.10 above the {threshold} cut, so the "
            f"threshold can be raised invisibly. Add a row whose best match lands "
            f"just above {threshold:.2f}."
        )
        assert below, (
            f"no row scores within 0.10 below the {threshold} cut, so lowering the "
            f"threshold has no visible effect and the M6 baseline cannot improve. "
            f"Add a row landing just below {threshold:.2f}."
        )

    def test_boundary_rows_straddle_the_threshold(self):
        """The specific pairs that bracket it, named so the intent is explicit."""
        assert spec.predicted_side(
            {"message": _officialplay_pair("Benfica", "Porto", "FC Porto"),
             "selection": "FC Porto"}
        )[1] is True, (
            "T18's pair is expected to fall through to the silent default "
            "(FC Porto scores 0.769 against Porto). If this fails the threshold "
            "moved and the corpus's boundary rows need revisiting."
        )
        assert spec.predicted_side(
            {"message": _officialplay_pair("Celtic FC", "Rangers", "Celtic"),
             "selection": "Celtic"}
        )[1] is False, (
            "T19's pair is expected to resolve by name match (Celtic scores 0.800 "
            "against Celtic FC). If this fails the threshold moved."
        )


def _officialplay_pair(home: str, away: str, selection: str) -> str:
    return (
        "\u27a1\ufe0f \U0001f3af New tip from OfficialPlay\n"
        f"\u26bd Soccer \u2022 \U0001f4c5 Pre-match\n"
        f"\U0001f19a {home} vs {away}\n"
        "\U0001f3c6 League\n"
        "\U0001f552 Sat, Aug 15, 02:00 PM\n"
        f"\U0001f3af ML Match : {selection} @ 2.10 (1 U)"
    )


# ---------------------------------------------------------------------------
# 4a. The refusal must say WHY (F16's other half)
# ---------------------------------------------------------------------------


class TestTheSkipReasonIsUsable:
    """A refusal nobody can explain is only half a fix.

    F16's remedy replaces "bet on the wrong team" with "place nothing". From the
    channel, those look identical to a tip that was never posted: no bet appears.
    Section 2.1 therefore also threads an optional ``skip_detail`` out-parameter
    through ``parse_bet_message`` so a caller can report the refusal.

    That parameter is easy to add and impossible to trust without a test, because
    nothing on the placement path reads it -- a caller that forgot to pass it
    would still get ``None`` back and still do the right thing operationally,
    while the operator silently lost the only diagnostic. These tests drive the
    parameter directly.
    """

    def _row(self, rid):
        return next(r for r in spec.TIPS if str(r["id"]) == rid)

    def test_a_refused_tip_reports_why(self):
        for rid in REFUSED_ROWS:
            row = self._row(rid)
            detail = {}
            parsed = parse_bet_message(
                str(row["message"]), _config(), skip_detail=detail
            )
            assert parsed is None, f"{rid} was expected to be refused"
            assert detail, (
                f"{rid} was refused but wrote nothing to skip_detail. The caller "
                f"cannot tell this tip apart from one that was never posted."
            )
            assert detail["skip_reason"] == "SELECTION_UNMATCHED", (
                f"{rid}: skip_reason={detail.get('skip_reason')!r}"
            )
            assert detail["site"] in ("ml_or_french", "team_totals"), (
                f"{rid}: site={detail.get('site')!r} does not name one of the two "
                f"matcher sites, so the message cannot say which branch refused it"
            )
            assert str(row["selection"]) in str(detail["reason"]), (
                f"{rid}: the reason does not name the selection that failed:\n"
                f"  {detail['reason']}"
            )

    def test_the_reported_score_is_the_matchers_own_score(self):
        """The number an operator retunes the threshold from must be real.

        The reason string exists to separate "near miss, retune the cut" from
        "this tip names a team that is not in the fixture". That distinction is
        only as good as the score in it, so the score is compared against the
        matcher's measured value rather than merely asserted to exist.
        """
        for rid in REFUSED_ROWS:
            row = self._row(rid)
            detail = {}
            parse_bet_message(str(row["message"]), _config(), skip_detail=detail)
            home, away = spec.teams_from_message(str(row["message"]))
            expected = spec.name_match_score(
                str(row["selection"]), home, away
            )[2]
            assert detail["best_score"] == pytest.approx(expected, abs=1e-4), (
                f"{rid}: skip_detail reports best_score={detail['best_score']!r} "
                f"but the matcher scores it {expected:.4f}"
            )
            assert detail["best_score"] < spec.name_match_threshold(), (
                f"{rid}: reported as refused with a score at or above the threshold"
            )

    def test_the_two_sites_are_distinguishable(self):
        """T25 exercises the team-totals branch; it must not report the ML site.

        The two sites existed for the whole life of F16 and nobody counted them.
        Labelling which one refused a tip is the cheapest possible guard against
        that happening again.
        """
        detail = {}
        parse_bet_message(
            str(self._row("T25")["message"]), _config(), skip_detail=detail
        )
        assert detail.get("site") == "team_totals", (
            f"T25 resolved through {detail.get('site')!r}; it is the only corpus "
            f"row that reaches the team-totals matcher site"
        )
        detail = {}
        parse_bet_message(
            str(self._row("T06")["message"]), _config(), skip_detail=detail
        )
        assert detail.get("site") == "ml_or_french"

    def test_a_placed_tip_never_touches_skip_detail(self):
        """The out-parameter must stay empty on the success path.

        A refusal field left populated after a successful parse would be worse
        than no field: a caller logging it would report a placed bet as skipped.
        """
        for rid in sorted(TIP_TRUTH):
            if OBSERVED[rid] == spec.REFUSED:
                continue
            row = self._row(rid)
            detail = {}
            parsed = parse_bet_message(
                str(row["message"]), _config(), skip_detail=detail
            )
            assert parsed is not None, f"{rid} stopped parsing"
            assert detail == {}, (
                f"{rid} placed a bet but wrote {detail!r} to skip_detail"
            )

    def test_callers_that_pass_no_skip_detail_still_work(self):
        """The parameter is optional, and that is load-bearing.

        Both production call sites and every existing test call this positionally
        with two arguments. Requiring the parameter would have been an API break
        disguised as a diagnostic.
        """
        assert parse_bet_message(str(self._row("T06")["message"]), _config()) is None
        assert (
            parse_bet_message(str(self._row("T01")["message"]), _config())
            is not None
        )

    def test_the_production_caller_actually_reads_the_refusal(self):
        """Parser-level plumbing is worthless if the caller drops it on the floor.

        Checked against the source rather than by driving ``_process_bet_text``,
        because that coroutine needs the full API seam. This is the same
        AST-not-substring approach the threshold check uses, for the same
        reason: the module's comments discuss the mechanism by name, so a
        substring search would match prose.
        """
        import ast

        source = (ROOT / "telegram_bot" / "telegram_bot.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source)
        callers = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "parse_bet_message"
        ]
        assert callers, "telegram_bot.py no longer calls parse_bet_message at all"
        uses_skip_detail = [
            c for c in callers if any(k.arg == "skip_detail" for k in c.keywords)
        ]
        assert uses_skip_detail, (
            "no caller in telegram_bot.py passes skip_detail, so every refusal is "
            "silent in production. The parser would still work -- which is exactly "
            "why this needs a test."
        )
        # ...and the reason it read must reach the log, not just a local variable.
        assert "SELECTION_UNMATCHED" in source, (
            "telegram_bot.py does not branch on the skip reason, so the refusal is "
            "captured and then discarded"
        )


# ---------------------------------------------------------------------------
# 5. Committed artifacts must agree with the spec
# ---------------------------------------------------------------------------


class TestCommittedArtifacts:
    def test_message_files_exist_and_match_the_spec_byte_for_byte(self):
        """A message edited on disk but not in the spec would silently diverge."""
        for row in spec.TIPS:
            rid = str(row["id"])
            path = MESSAGES_DIR / f"{rid}.txt"
            assert path.exists(), f"{path} is missing; run tests/record_corpus_baseline.py"
            assert path.read_bytes() == str(row["message"]).encode("utf-8"), (
                f"{path} on disk differs from corpus_spec.TIPS[{rid}]. One of them "
                f"was edited without the other."
            )

    def test_message_files_are_utf8_without_bom(self):
        for path in sorted(MESSAGES_DIR.glob("*.txt")):
            raw = path.read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf"), f"{path} has a UTF-8 BOM"
            raw.decode("utf-8")  # raises if not valid UTF-8

    def test_tip_labels_csv_is_consistent_with_the_spec(self):
        rows = _read_csv(CORPUS_DIR / "tip_labels.csv")
        assert len(rows) == len(spec.TIPS)
        by_id = {str(r["id"]): r for r in spec.TIPS}
        for row in rows:
            rid = row["id"]
            assert rid in by_id, f"tip_labels.csv has unknown id {rid}"
            assert row["selection_type"] == by_id[rid]["selection_type"]
            assert row["observed_selection_type"] == spec.OBSERVED_SELECTION_TYPE[rid]
            assert row["defect"] == by_id[rid]["defect"]
            assert row["message_file"] == f"messages/{rid}.txt"

    def test_duplicate_labels_csv_is_consistent_with_the_spec(self):
        rows = _read_csv(CORPUS_DIR / "duplicate_labels.csv")
        assert len(rows) == len(spec.DUPLICATES)
        by_id = {str(r["id"]): r for r in spec.DUPLICATES}
        for row in rows:
            rid = row["id"]
            assert rid in by_id, f"duplicate_labels.csv has unknown id {rid}"
            assert (row["expect_duplicate"] == "true") == by_id[rid]["expect_duplicate"]
            assert (row["observed_duplicate"] == "true") == spec.OBSERVED_DUPLICATE[rid]
            assert (row["reachable"] == "true") == spec.dupe_reachable(by_id[rid]), (
                f"{rid}: the CSV's reachable column disagrees with the spec. A "
                f"reader auditing the corpus by CSV alone would miscount M4/M5."
            )
            assert row["defect"] == by_id[rid]["defect"]

    def test_csv_observed_column_agrees_with_a_live_run(self):
        """The committed CSV is not trusted on its own -- it is re-derived.

        A hand-edited CSV that disagreed with the code would otherwise make the
        artifacts look authoritative while measuring nothing.
        """
        for row in _read_csv(CORPUS_DIR / "duplicate_labels.csv"):
            rid = row["id"]
            assert (row["observed_duplicate"] == "true") == OBSERVED_DUPES[rid], (
                f"{rid}: duplicate_labels.csv records "
                f"{row['observed_duplicate']!r} but a live run returns "
                f"{OBSERVED_DUPES[rid]!r}"
            )
        for row in _read_csv(CORPUS_DIR / "tip_labels.csv"):
            rid = row["id"]
            observed = OBSERVED[rid]
            assert row["observed_selection_type"] == observed, (
                f"{rid}: tip_labels.csv records "
                f"{row['observed_selection_type']!r} but a live run returns "
                f"{observed!r}"
            )


def _spec_source() -> str:
    return (HERE / "corpus_spec.py").read_text(encoding="utf-8")


def _read_csv(path: Path):
    assert path.exists(), f"{path} is missing; run tests/record_corpus_baseline.py"
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))


# ---------------------------------------------------------------------------
# 6. Provenance: the live-channel formats must stay in the corpus
# ---------------------------------------------------------------------------


class TestProvenance:
    @pytest.mark.parametrize("tipster", ["OfficialPlay"])
    def test_live_tipster_formats_are_present(self, tipster):
        assert any(tipster in str(r["message"]) for r in spec.TIPS), (
            f"no corpus row carries the {tipster} channel format that "
            f"tests/test_parser.py locks"
        )

    def test_the_three_original_formats_are_covered(self):
        """T01/T02/T03 mirror tests/test_parser.py's three fixtures.

        If someone edits this corpus and drops one, the corpus stops being a
        superset of the pre-existing suite's coverage.
        """
        joined = "\n".join(str(r["message"]) for r in spec.TIPS)
        for fragment in ("ML Match", "sets", "PARI"):
            assert fragment in joined, f"no corpus row uses the {fragment!r} format"

    def test_corpus_covers_every_sport_the_parser_supports(self):
        """A sport with no corpus rows has no regression protection."""
        covered = {str(r["sport"]) for r in spec.TIPS}
        for sport in ("Tennis", "Soccer"):
            assert sport in covered, f"no corpus rows for {sport}"