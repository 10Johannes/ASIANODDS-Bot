"""Dry-run mode and the decision record (plan Phase 1).

**Why this exists.** Every fail-closed fix in Phase 2 reduces bet volume by
design. Without a way to observe a decision without committing money, there is no
distinction between "correctly skipped a bad bet" and "broke the bot". This module
provides that observation surface. It ships no behavioral change on its own.

Two responsibilities, deliberately in one file because they share the same
``stage`` vocabulary:

1. :func:`dry_run_enabled` / :func:`synthetic_place_result` -- intercept
   ``PlaceBet`` so the pipeline runs end to end and places nothing.
2. :class:`DecisionRecord` -- one structured log line per placement decision,
   with the field set defined in the plan's §1.2. This is what makes F34 (three
   skip paths reporting the same false message) detectable after the fact rather
   than merely fixable.

Design rules worth preserving:

* A synthetic result carries ``_dry_run: True``. The real API has no such key,
  so no production path can mistake one for the other -- checked by
  ``test_dry_run_marker_cannot_come_from_api``.
* Dry-run must not write ``bet_done`` / ``bet_sig`` markers or advance
  ``last_id``. If it did, a subsequent real run would see the markers and skip
  the tip, silently losing a bet. Enforced by :func:`suppress_state_writes`.
* ``skip_reason`` is a stable enum, never free text. §8.1's refactor-invariance
  harness compares these; free text would make the gate flaky.
"""
from __future__ import annotations

import hashlib
import time
import uuid
from typing import Any, Dict, List, Optional

__all__ = [
    "SKIP_REASONS",
    "STAGES",
    "DecisionRecord",
    "DecisionLog",
    "dry_run_enabled",
    "is_synthetic_reference",
    "is_synthetic_result",
    "should_suppress_state",
    "synthetic_place_result",
    "synthetic_placement_reference",
]

# --- Decision record schema (plan §1.2) -------------------------------------
# Keep in sync with §8.1's required-identical list. Anything not emitted here
# cannot be checked for refactor safety.

STAGES = ("parse", "resolve", "guard", "stake", "place", "confirm")

# Machine-stable skip reasons. Adding a value here is safe; rewording one is a
# behavior change that will show up in the §8.1 invariance diff.
SKIP_REASONS = (
    # Guards (F31/F32/F33/F37/F38 territory)
    "GUARD_DUPLICATE_RUNNING_BET",
    "GUARD_LAST_ATTEMPT_PLACED",
    "GUARD_ODDS_BELOW_TOLERANCE",
    "GUARD_INSUFFICIENT_BALANCE",
    "GUARD_STAKE_BELOW_MINIMUM",
    "GUARD_BOOKMAKER_REJECTED",
    # Fail-open family: the check was ambiguous, so the bet is held back
    "GUARD_UNKNOWN",
    "GUARD_CHECK_FAILED",
    # Resolution (F16/F28/F29/F36/F19)
    "SELECTION_UNMATCHED",
    "PARTICIPANTS_MISMATCH",
    "MARKET_TYPE_UNRESOLVED",
    "NO_MATCHING_MARKET",
    # Policy filters
    "SPORT_NOT_ALLOWED",
    "CONFIDENCE_BELOW_THRESHOLD",
    "ODDS_BELOW_MINIMUM",
    "MATCH_TOO_FAR_IN_TIME",
    # Lifecycle
    "ALREADY_PROCESSED",
    "PARSE_FAILED",
    "RESOLVE_FAILED",
    # Dry-run only
    "DRY_RUN_NOT_PLACED",
)

# Marker key. The AsianOdds API does not return this, so its presence can only
# come from us.
_SYNTHETIC_KEY = "_dry_run"

_SYNTHETIC_PREFIX = "DRYRUN-"


def _coerce_bool(value: Any, default: bool = False) -> bool:
    """String-aware boolean parser, equivalent to ``config._coerce_bool``.

    Kept local (rather than imported) so the decision-record machinery does not
    depend on config loading. The vocabulary is deliberately identical: bare
    ``bool("false")`` is True, which would silently turn a typo into live money.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in {"1", "true", "yes", "on"}:
            return True
        if v in {"0", "false", "no", "off"}:
            return False
    return default


def dry_run_enabled(cfg: Optional[Dict[str, Any]]) -> bool:
    """Whether ``PlaceBet`` must be replaced by a synthetic result.

    The corrupt-config fallback stays in ``config._normalize_config`` (which
    sets ``placement_dry_run`` to True before this function ever sees it); this
    function only decides what the already-loaded value means.
    """
    if not isinstance(cfg, dict):
        return False
    return _coerce_bool(cfg.get("placement_dry_run", False))


def should_suppress_state(cfg: Optional[Dict[str, Any]]) -> bool:
    """Whether state mutations must be skipped.

    True whenever dry-run is on. Writing ``bet_done`` / ``bet_sig`` in dry-run
    would make the *next real run* skip a tip that was never actually placed --
    a silent, permanent bet loss created by a diagnostic mode.

    The enforcement itself lives in ``state.suppress_state_writes`` so that a
    marker write at a *new* call site is still suppressed. This function only
    answers the policy question.
    """
    return dry_run_enabled(cfg)


def synthetic_placement_reference() -> str:
    """A reference that cannot collide with a real one.

    The real API returns something like a GUID; ``DRYRUN-`` plus a uuid4 makes
    collisions impossible and makes a stray synthetic reference obvious in logs.
    """
    return f"{_SYNTHETIC_PREFIX}{uuid.uuid4().hex[:16]}"


def synthetic_place_result(
    *,
    game_id: Optional[int] = None,
    stake: Optional[float] = None,
    odds: Optional[float] = None,
    reference: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a PlaceBet response that is structurally valid but inert.

    Shape matches ``api.py:751-754``, which raises unless
    ``Result.PlacementData`` is present -- an ``{"ok": True}`` stub would be
    reported as a placement failure and the pipeline would take the wrong branch.
    """
    ref = reference or synthetic_placement_reference()
    record = {
        "PlacedSuccessfully": True,
        "ReturnCode": 0,
        "BetPlacementReference": ref,
        "ReferenceNumber": f"REF-{ref}",
        "Status": "ACCEPTED",
        "Stake": stake,
        "Odds": odds,
        "GameId": game_id,
        # Explicit so downstream code reports honestly rather than claiming a
        # real confirmation it never received.
        "Message": "dry run: no bet was placed",
    }
    return {
        "Code": 0,
        _SYNTHETIC_KEY: True,
        "Result": {
            # The codebase reads this response two incompatible ways:
            #   is_bet_submitted_ao (betting.py:306) ITERATES PlacementData and
            #     requires PlacedSuccessfully True AND ReturnCode 0;
            #   extract_placement_reference (betting.py:285) reads a FLAT
            #     Result.BetPlacementReference.
            # Both are populated so the synthetic result survives either reader.
            # Only one can be right against the real API -- see the shape note in
            # extract_placement_reference. Populating both here is not a licence
            # to keep both readers.
            "BetPlacementReference": ref,
            "PlacementData": [record],
        },
    }


def is_synthetic_reference(reference: Any) -> bool:
    """True when *reference* carries this module's dry-run prefix.

    A real AsianOdds reference is a GUID, so ``DRYRUN-`` cannot collide. The
    acceptance poll (plan section 1.1) keys off this: a dry-run placement's
    reference can never land on the bookmaker, so its lookup is expected to 404.
    """
    return str(reference or "").startswith(_SYNTHETIC_PREFIX)


def is_synthetic_result(result: Any) -> bool:
    """True only for results this module produced.

    Deliberately strict: checks the marker on the payload *and* that the
    reference carries our prefix. A real API response cannot satisfy either.
    """
    if not isinstance(result, dict):
        return False
    if result.get(_SYNTHETIC_KEY) is not True:
        return False
    data = result.get("Result")
    if not isinstance(data, dict):
        return False
    placements = data.get("PlacementData")
    # A list of records, per is_bet_submitted_ao. Accept a bare dict too, since
    # that shape is what some fixtures use -- but require the prefix either way.
    records = placements if isinstance(placements, list) else [placements]
    for record in records:
        if isinstance(record, dict):
            if is_synthetic_reference(record.get("BetPlacementReference")):
                return True
    return False


class DecisionRecord:
    """One placement decision, in the §1.2 schema.

    Emitted once per decision regardless of dry-run. In dry-run it is the primary
    output; in live mode it is the observability layer that lets a human tell a
    correct skip from a bug after the fact.
    """

    __slots__ = (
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
        "created_at",
    )

    def __init__(self, *, tip_text: str = "") -> None:
        self.decision_id = uuid.uuid4().hex
        self.tip_hash = _hash_tip(tip_text)
        self.stage: str = "parse"
        self.outcome: str = "PLACE"
        self.reason: str = ""
        self.selection: Optional[str] = None
        self.selection_type: Optional[str] = None
        self.odds: Optional[float] = None
        self.stake: Optional[float] = None
        self.game_id: Optional[int] = None
        self.line_id: Optional[int] = None
        self.bookie: Optional[str] = None
        self.confidence: Optional[str] = None
        self.market_type: Optional[int] = None
        self.game_type: Optional[str] = None
        self.skip_reason: Optional[str] = None
        self.guard_results: Dict[str, str] = {}
        # Not in the compared field set (see §8.1 excluded list).
        self.created_at = time.time()

    # -- mutation helpers ------------------------------------------------

    def at_stage(self, stage: str) -> "DecisionRecord":
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage!r}; expected one of {STAGES}")
        self.stage = stage
        return self

    def record_guard(self, name: str, result: str) -> "DecisionRecord":
        """Record a guard's outcome.

        Every guard that *ran* must be recorded, including passes. A guard that
        ran but is unrecorded is indistinguishable from a guard that never ran,
        which is exactly the F32 failure mode the record exists to expose.
        """
        self.guard_results[name] = str(result)
        return self

    def skip(self, *, stage: str, skip_reason: str, reason: str = "") -> "DecisionRecord":
        """Mark the decision skipped with a machine-stable reason.

        ``skip_reason`` must come from :data:`SKIP_REASONS`. Free text here
        would make §8.1's invariance comparison flaky.
        """
        if skip_reason not in SKIP_REASONS:
            raise ValueError(
                f"skip_reason {skip_reason!r} is not in SKIP_REASONS. "
                f"Add it there first -- stable strings only, no free text."
            )
        self.stage = stage
        self.outcome = "SKIP"
        self.skip_reason = skip_reason
        self.reason = reason or skip_reason
        return self

    def failed(self, *, stage: str, reason: str) -> "DecisionRecord":
        self.stage = stage
        self.outcome = "FAILED"
        self.reason = reason
        return self

    def absorb(self, bet_info: Optional[Dict[str, Any]]) -> "DecisionRecord":
        """Copy the resolved-bet fields we record, ignoring absent keys.

        Tolerant by design: bet_info's shape varies by sport and market, and this
        must never raise on an unfamiliar fixture.
        """
        if not isinstance(bet_info, dict):
            return self
        mapping = {
            "selection": ("selection", "ao_selection"),
            "selection_type": ("selection_type",),
            "confidence": ("_confidence", "confidence"),
            "bookie": ("bookie", "preferred_bookie"),
            "game_id": ("gameId", "eventId"),
            "line_id": ("lineId", "betLineId"),
            "market_type": ("marketTypeId", "market_type"),
            "game_type": ("gameType", "game_type"),
        }
        for attr, keys in mapping.items():
            for key in keys:
                value = bet_info.get(key)
                if value not in (None, ""):
                    setattr(self, attr, value)
                    break
        for attr in ("odds", "stake"):
            value = bet_info.get(attr)
            if value is None:
                continue
            try:
                setattr(self, attr, float(value))
            except (TypeError, ValueError):
                continue
        return self

    # -- output ----------------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        """The §1.2 record. Keys are always present; values may be None.

        Stable keys matter: §8.1 diffs these dicts, and a key that appears only
        in some code paths would read as a behavior change.
        """
        return {
            "decision_id": self.decision_id,
            "tip_hash": self.tip_hash,
            "stage": self.stage,
            "outcome": self.outcome,
            "reason": self.reason,
            "selection": self.selection,
            "selection_type": self.selection_type,
            "odds": self.odds,
            "stake": self.stake,
            "game_id": self.game_id,
            "line_id": self.line_id,
            "bookie": self.bookie,
            "confidence": self.confidence,
            "market_type": self.market_type,
            "game_type": self.game_type,
            "skip_reason": self.skip_reason,
            "guard_results": dict(self.guard_results),
        }

    def to_log_line(self) -> str:
        """Single-line form for the log channel.

        Compact and greppable rather than pretty: this is read in bulk when
        diagnosing a wrong-side bet. Newlines in any free-text field are
        collapsed -- a multi-line error reason would otherwise split one
        decision across several log lines and make bulk parsing impossible.
        """
        d = self.to_dict()
        guards = ",".join(f"{k}={_one_line(v)}" for k, v in sorted(d["guard_results"].items()))
        return (
            f"DECISION id={d['decision_id'][:8]} stage={d['stage']} "
            f"outcome={d['outcome']} skip={d['skip_reason'] or '-'} "
            f"sel={_one_line(d['selection']) or '-'}/{d['selection_type'] or '-'} "
            f"odds={d['odds']} stake={d['stake']} game={d['game_id']} "
            f"mt={d['market_type']}/{d['game_type']} conf={d['confidence'] or '-'} "
            f"guards=[{guards}] reason={_one_line(d['reason']) or '-'}"
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<DecisionRecord {self.to_log_line()}>"


def _one_line(value: Any) -> str:
    """Collapse any whitespace run (including newlines) to single spaces.

    Reason strings frequently come from exception messages, which frequently
    span lines.
    """
    if value is None:
        return ""
    return " ".join(str(value).split())


def _hash_tip(tip_text: str) -> str:
    """Stable short hash of the tip text.

    Normalized (whitespace collapsed, casefolded) so a reformatting refactor
    does not change every hash -- otherwise §8.1's comparison would drown in
    noise.
    """
    if not isinstance(tip_text, str) or not tip_text.strip():
        return ""
    normalized = " ".join(tip_text.split()).strip().casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


class DecisionLog:
    """Collects records for a run; the decision oracle's raw material."""

    def __init__(self) -> None:
        self.records: List[DecisionRecord] = []

    def add(self, record: DecisionRecord) -> DecisionRecord:
        self.records.append(record)
        return record

    def new(self, *, tip_text: str = "") -> DecisionRecord:
        return self.add(DecisionRecord(tip_text=tip_text))

    def as_dicts(self) -> List[Dict[str, Any]]:
        return [r.to_dict() for r in self.records]

    def count(self, outcome: Optional[str] = None) -> int:
        if outcome is None:
            return len(self.records)
        return sum(1 for r in self.records if r.outcome == outcome)

    def skip_reason_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for r in self.records:
            if r.skip_reason:
                counts[r.skip_reason] = counts.get(r.skip_reason, 0) + 1
        return counts