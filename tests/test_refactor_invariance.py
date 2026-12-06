"""Phase 6 §7.2 (F23) — parser idiom removal, proven by invariance.

Three constructs in ``parser.py`` worked but were fragile under refactor:

* a truthy ``players_match = True`` sentinel, discriminated later with
  ``players_match is not True``;
* ``if 'home' not in locals() or 'away' not in locals():`` — control flow by
  local-variable introspection, so adding any local named ``home`` or ``away``
  above it silently changed behaviour;
* ``_parse_tennis_spread_format(lines_list)`` read ``message_text`` for the odds,
  equivalent only because the caller happened to derive one from the other.

F23 is a pure refactor, so the assertion is *invariance, not behaviour change*:
``test_corpus_decisions_identical`` replays the whole corpus and compares each
decision against the recorded characterisation, and the three AST checks stop
the old idioms creeping back.

It also hosts the §8.1 refactor-invariance harness: ``build_decisions()`` (in
``tests/decision_corpus.py``) replays the real offline decision path — parser over
the tip corpus, duplicate guard over the duplicate corpus, and the resolver's own
decision functions over ``RESOLVE_CASES`` — and
``test_decisions_match_the_frozen_baseline`` compares every field of every record
against ``fixtures/decisions/baseline.jsonl``. This is the safety net every Phase 7
structural change (F11, F21) is gated on. The baseline is written only by
``tests/record_decisions_baseline.py`` after a human reviews the diff.

Run: python -m pytest tests/test_refactor_invariance.py -q
"""
from __future__ import annotations
import copy

import ast
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from tests import corpus_spec as spec  # noqa: E402
from tests import decision_corpus  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.parser import parse_bet_message  # noqa: E402

PARSER_PATH = Path(__file__).resolve().parent.parent / "telegram_bot" / "parser.py"


def _parser_tree() -> ast.Module:
    return ast.parse(PARSER_PATH.read_text(encoding="utf-8"))


def test_locals_flow_removed():
    """No control flow may depend on ``locals()`` introspection."""
    offenders = []
    for node in ast.walk(_parser_tree()):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "locals"
        ):
            offenders.append(node.lineno)
    assert not offenders, (
        "parser.py still calls locals() at line(s) "
        f"{offenders}; F23 removed the introspection because adding a local "
        "named 'home'/'away' above the check silently changed behaviour"
    )


def test_truthy_sentinel_removed():
    """No ``x is not True`` identity check may remain on a match object."""
    offenders = []
    for node in ast.walk(_parser_tree()):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(op, ast.IsNot) for op in node.ops):
            continue
        if any(
            isinstance(c, ast.Constant) and c.value is True for c in node.comparators
        ):
            offenders.append(node.lineno)
    assert not offenders, (
        "parser.py still uses an `is not True` identity check at line(s) "
        f"{offenders} (F23); track 'do we already have players' explicitly "
        "instead of overloading the match variable"
    )


def test_tennis_spread_scoped_to_lines():
    """``_parse_tennis_spread_format`` must read only its ``lines_list`` argument."""
    fn = next(
        (
            node
            for node in ast.walk(_parser_tree())
            if isinstance(node, ast.FunctionDef)
            and node.name == "_parse_tennis_spread_format"
        ),
        None,
    )
    assert fn is not None, "parser.py no longer defines _parse_tennis_spread_format"
    reads_message_text = [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Name) and node.id == "message_text"
    ]
    assert not reads_message_text, (
        "_parse_tennis_spread_format reads the closure variable message_text at "
        f"line(s) {reads_message_text}; F23 requires it to derive the odds from "
        "its lines_list argument, or a caller passing a subset silently diverges"
    )


def test_corpus_decisions_identical():
    """A pure refactor must not move a single corpus decision.

    This replays the whole tip corpus and compares the decision (outcome
    token + selection) against the committed characterisation in
    ``tests/corpus_spec.py``. Any parser change that flips a row — intended or
    not — fails here.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}

    drift = []
    for row in spec.TIPS:
        rid = str(row["id"])
        parsed = parse_bet_message(str(row["message"]), cfg)
        got = spec.REFUSED if parsed is None else str(parsed.get("selection_type"))
        want = str(spec.OBSERVED_SELECTION_TYPE[rid])
        if got != want:
            drift.append(f"{rid}: now {got!r}, characterisation says {want!r}")
        if parsed is not None:
            got_sel = str(parsed.get("selection"))
            want_sel = str(row["selection"])
            if got_sel != want_sel:
                drift.append(
                    f"{rid}: selection now {got_sel!r}, recorded {want_sel!r}"
                )

    assert not drift, (
        "the F23 refactor changed parser decisions:\n  " + "\n  ".join(drift)
    )


# ---------------------------------------------------------------------------
# §8.1 — the refactor-invariance harness (Phase 7's gate)
# ---------------------------------------------------------------------------


def test_the_baseline_exists_and_is_not_empty():
    """A missing/empty baseline would make the next test pass vacuously."""
    baseline = decision_corpus.load_baseline()
    assert baseline, (
        f"no frozen decision baseline at {decision_corpus.BASELINE_PATH}; run "
        "`python tests/record_decisions_baseline.py` and review the diff before "
        "committing it"
    )


def test_build_is_deterministic_across_runs():
    """§8.1: non-determinism (random ids, dict ordering) must not reach the diff.

    ``decision_id`` is excluded, but a record that embedded a uuid or a reordered
    guard dict in a compared field would make the gate fail on noise. Two builds
    must therefore serialise identically.
    """
    first = decision_corpus.serialize(decision_corpus.build_decisions())
    second = decision_corpus.serialize(decision_corpus.build_decisions())
    assert first == second, "decision corpus is not reproducible run-to-run"


def test_decisions_match_the_frozen_baseline():
    """Every compared §1.2 field of every case must equal the frozen baseline.

    This is the mechanical answer to "did this change any decision?" that Phase 7's
    structural changes are gated on. Only ``COMPARED_FIELDS`` are diffed;
    ``decision_id`` (random) and ``stage`` (allowed to move when a refactor
    relocates where a decision is recorded) are excluded per §8.1.
    """
    problems = decision_corpus.compare_to_baseline()
    assert not problems, (
        "a decision changed versus fixtures/decisions/baseline.jsonl:\n  "
        + "\n  ".join(problems)
        + "\nIf the change is intended, fix it deliberately and re-baseline with "
        "`python tests/record_decisions_baseline.py` after reviewing the diff; "
        "never re-baseline just to silence this failure."
    )

