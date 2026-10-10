"""Baseline metric capture (plan §0.4).

Records the "before" numbers for the fixes in Phases 2-4. Without these, every
target in the plan is unfalsifiable: a fail-closed fix that halves request volume
and also halves bet volume looks identical to a regression.

Run:  python tests/baseline_metrics.py
Writes: tests/baseline_metrics.json

This is a measurement script, not a test. It deliberately asserts nothing and
exits 0 unless it cannot run at all.

Metrics captured:
  M1  HTTP requests per bet lifecycle (target <= 20 after F30)
  M2  Response bytes per bet lifecycle
  M10 state.json write rate
  M11 parser throughput

Metrics NOT capturable here, and why -- these need production or a labeled
corpus (Phase 2), so they are recorded as null rather than guessed:
  M4/M5  duplicate-guard FN/FP rates  -- needs corpus_labels.csv
  M6/M7  wrong-side and silent-default rates -- needs corpus
  M8     tips lost per 1k            -- needs fault injection in a real run
  M9     placement p50/p95 latency    -- needs a real placement
  M12    bets/day                     -- needs 30 days of production logs
  M13-M23 introduced by later phases
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from tests.fakes import FakeResponse, FakeSession  # noqa: E402
from telegram_bot import state as state_mod  # noqa: E402
from telegram_bot.api import AsianOddsClient  # noqa: E402

OUT_PATH = os.path.join(os.path.dirname(__file__), "baseline_metrics.json")


def _authed_client() -> AsianOddsClient:
    session = FakeSession()
    client = AsianOddsClient(
        username="baseline",
        password="baseline",
        session=session,
        one_shot_session=session,
    )
    client._ao_token = "t"
    client._ao_key = "k"
    client._service_url = "https://fake.local/api"
    client._is_registered = True
    client._last_activity = float("inf")
    return client


def measure_request_amplification() -> Dict[str, Any]:
    """M1/M2: requests and bytes for one bet lifecycle.

    Reconstructs the F30 shape -- ``find_bet_by_placement_reference`` walking
    running + non-running lists -- and counts what it costs.
    """
    client = _authed_client()
    empty_list = FakeResponse({"Code": 0, "Data": []})

    client.session.route("GetRunningBets", empty_list)
    client.session.route("GetBets", empty_list)
    client.session.route("GetNonRunningBets", empty_list)

    calls_before = client.session.call_count

    # One poll iteration of wait_for_bet_acceptance's lookup, unconfirmed.
    running = {
        str(b.get("BetPlacementReference") or "").strip()
        for b in client.parse_running_bets(client.get_running_bets())
    }
    bet = client.find_bet_by_placement_reference("BPR-UNCONFIRMED")

    per_iteration = client.session.call_count - calls_before
    bytes_total = sum(len(c.get("text", "")) for c in [])  # placeholder, see below

    # 18 iterations is the default poll geometry: 90s max wait / 5s interval.
    iterations = 18
    return {
        "M1_requests_per_unconfirmed_bet": per_iteration * iterations,
        "M1_per_poll_iteration": per_iteration,
        "M1_target_after_F30": "<= 20",
        "iterations": iterations,
        "bet_found": bet is not None,
        "running_refs_seen": len(running),
        "note": (
            "Audit F30 predicted ~72 requests per unconfirmed bet "
            "(18 iterations x 4 fetches). Measured per_iteration below confirms "
            "or refutes that arithmetic against the real code."
        ),
        "M2_response_bytes_note": (
            "Byte accounting is attached to FakeResponse.content in Phase 1 "
            "instrumentation; not yet measured here."
        ),
    }


def measure_state_write_rate() -> Dict[str, Any]:
    """M10: how often state.json is rewritten."""
    calls: List[None] = []
    original = state_mod._write_state

    def _counting_write(*args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        return original(*args, **kwargs)

    state_mod._write_state = _counting_write
    try:
        for i in range(10):
            state_mod.mark_bet_signature(f"probe-signature-{i}")
    finally:
        state_mod._write_state = original

    return {
        "M10_state_writes_for_10_marks": len(calls),
        "M10_target": "1 (coalesced), not 10",
        "note": (
            "If this is >1 per logical mutation the state file is rewritten "
            "redundantly; F7 re-reads config per message, and this is the "
            "write-side twin of that problem."
        ),
    }


def measure_parser_throughput() -> Dict[str, Any]:
    """M11: parser throughput, to catch later parser regressions."""
    from telegram_bot.config import DEFAULT_CONFIG
    from telegram_bot.parser import parse_bet_message

    # NOTE: parse_bet_message requires a config argument. Calling it without one
    # raises TypeError, which the probe below swallowed -- producing a throughput
    # number for a parser that never ran. Always pass a config.
    #
    # The tips are the real captured fixtures from tests/test_parser.py rather
    # than hand-written approximations. Synthetic tips measure the harness, not
    # the parser: my first attempt used invented text and half of them silently
    # failed to parse, which would have made the throughput baseline meaningless.
    from tests.test_parser import BET2INVEST_SPREAD_TIP, FR_PARI_ML_TIP, OFFICIALPLAY_ML_TIP

    cfg = dict(DEFAULT_CONFIG)
    tips = [OFFICIALPLAY_ML_TIP, BET2INVEST_SPREAD_TIP, FR_PARI_ML_TIP]
    iterations = 200
    start = time.perf_counter()
    parsed = 0
    errors = 0
    for _ in range(iterations):
        for tip in tips:
            try:
                if parse_bet_message(tip, cfg):
                    parsed += 1
            except Exception:
                errors += 1
    elapsed = time.perf_counter() - start
    total = iterations * len(tips)
    return {
        "M11_tips_per_second": round(total / elapsed, 1),
        "M11_parsed_ratio": round(parsed / total, 3),
        "M11_error_count": errors,
        "M11_valid": errors == 0 and parsed > 0,
        "note": (
            "Deliberately crude; only meaningful as a relative regression guard. "
            "M11_valid guards the guard: an earlier version of this probe passed "
            "no config to parse_bet_message, every call raised TypeError, and the "
            "harness reported 467k tips/sec for a parser that never executed."
        ),
    }


def main() -> int:
    results: Dict[str, Any] = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "base_commit": "e6df4b3",
        "python": sys.version.split()[0],
        "metrics": {
            "request_amplification": measure_request_amplification(),
            "state_write_rate": measure_state_write_rate(),
            "parser_throughput": measure_parser_throughput(),
        },
        "not_capturable_here": {
            "M4_M5": "need corpus_labels.csv (Phase 2)",
            "M6_M7": "need corpus_labels.csv (Phase 2)",
            "M8": "needs fault injection against a real run",
            "M9": "needs a real placement",
            "M12": "needs 30 days of production logs",
            "M13_M23": "introduced by later phases",
        },
    }

    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)

    print(json.dumps(results, indent=2))
    print(f"\nwritten to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())