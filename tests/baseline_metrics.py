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
  M2  Response bytes per bet lifecycle (target: down >= 90% after F30)
  M3  Max event-loop stall while a feed fetch runs (target < 50 ms after F1)
  M10 state.json write rate
  M11 parser throughput

Metrics NOT capturable here, and why -- these need production or a labeled
corpus (Phase 2), so they are recorded as null rather than guessed:
  M4/M5  duplicate-guard FN/FP rates  -- needs corpus_labels.csv
  M6/M7  wrong-side and silent-default rates -- needs corpus
  M8     tips lost per 1k            -- needs fault injection in a real run
  M9     placement p50/p95 latency    -- needs a real placement
  M12    bets/day                     -- needs 30 days of production logs
  M20/M21/M22 -- captured by their own order's failing-first test (§4.3/§5.1),
                 where M20/M22 are defined inline as untracked-task-count and
                 tips-lost-at-shutdown (the master table's wording differs; the
                 inline definitions govern -- see the plan's §11 notes)
"""
from __future__ import annotations
import copy

import asyncio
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
    running + non-running lists -- and counts what it costs. M2 is summed from
    ``FakeSession.total_bytes`` (``len`` of each response body); the routed lists
    are empty, so the absolute byte count is a floor, but the *ratio*
    before/after F30 is exactly what the ">= 90%" target measures.
    """
    client = _authed_client()
    empty_list = FakeResponse({"Code": 0, "Data": []})

    client.session.route("GetRunningBets", empty_list)
    client.session.route("GetBets", empty_list)
    client.session.route("GetNonRunningBets", empty_list)

    calls_before = client.session.call_count
    bytes_before = client.session.total_bytes

    # One poll iteration of wait_for_bet_acceptance's lookup, unconfirmed.
    running = {
        str(b.get("BetPlacementReference") or "").strip()
        for b in client.parse_running_bets(client.get_running_bets())
    }
    bet = client.find_bet_by_placement_reference("BPR-UNCONFIRMED")

    per_iteration = client.session.call_count - calls_before
    per_iteration_bytes = client.session.total_bytes - bytes_before

    # 18 iterations is the default poll geometry: 90s max wait / 5s interval.
    iterations = 18
    return {
        "M1_requests_per_unconfirmed_bet": per_iteration * iterations,
        "M1_per_poll_iteration": per_iteration,
        "M1_target_after_F30": "<= 20",
        "M2_bytes_per_unconfirmed_bet": per_iteration_bytes * iterations,
        "M2_per_poll_iteration": per_iteration_bytes,
        "M2_target_after_F30": "down >= 90%",
        "iterations": iterations,
        "bet_found": bet is not None,
        "running_refs_seen": len(running),
        "note": (
            "Audit F30 predicted ~72 requests per unconfirmed bet "
            "(18 iterations x 4 fetches). Measured per_iteration below confirms "
            "or refutes that arithmetic against the real code."
        ),
    }


def measure_event_loop_stall() -> Dict[str, Any]:
    """M3: max event-loop stall while a synchronous feed fetch runs inline.

    Reproduces F1 on the current code: ``get_feeds`` is ``async def`` but does
    blocking ``requests`` I/O inline, so the loop is unavailable for the whole
    fetch. A 10 ms ticker measures how long the loop goes unserviced. ``valid``
    guards the guard: if the stall is not reproduced the probe measured nothing
    (a mistyped route would otherwise report a beautiful 0 ms).
    """
    blocking_seconds = 0.4

    def _slow_response(method: str, url: str, kwargs: Dict[str, Any]) -> FakeResponse:
        # Stand in for the real network latency the inline call blocks on.
        time.sleep(blocking_seconds)
        return FakeResponse({"Result": {"Feeds": []}})

    client = _authed_client()
    client.session.route("GetFeeds", _slow_response)

    async def _run() -> Dict[str, float]:
        ticks = 0
        max_gap = 0.0
        last = time.perf_counter()
        running = True

        async def ticker() -> None:
            nonlocal ticks, max_gap, last
            while running:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                max_gap = max(max_gap, now - last)
                last = now
                ticks += 1

        task = asyncio.create_task(ticker())
        # Let the ticker establish a baseline cadence *before* the blocking call.
        await asyncio.sleep(0.05)
        await client.get_feeds(sports_type=1)
        # The sync block froze the loop; the next tick exposes the gap it caused.
        await asyncio.sleep(0.05)
        running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return {"ticks": float(ticks), "max_gap_ms": max_gap * 1000.0}

    measured = asyncio.run(_run())
    stall_ms = round(measured["max_gap_ms"], 1)
    return {
        "M3_max_loop_stall_ms": stall_ms,
        "M3_ticks_total": int(measured["ticks"]),
        "M3_blocking_seconds": blocking_seconds,
        "M3_target_after_F1": "< 50 ms",
        "M3_valid": stall_ms > 100.0,
        "note": (
            "Current code blocks the loop for the whole fetch, so a 10 ms ticker "
            "cannot advance while it runs and max_gap_ms ~= the injected block. "
            "After F1 (asyncio.to_thread) the ticker keeps ticking and max_gap "
            "drops below 50 ms. valid=false means the stall was not reproduced "
            "and the probe measured nothing."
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
        # Writes are coalesced behind a short debounce (order 22 / F2); the
        # physical write happens on flush, so that is where M10 is counted.
        state_mod.flush_state()
    finally:
        state_mod._write_state = original
        try:
            state_mod.flush_state()
        except Exception:
            pass

    return {
        "M10_state_writes_for_10_marks": len(calls),
        "M10_target": "1 (coalesced), not 10",
        "note": (
            "Mutations are coalesced behind a debounced flush (order 22), so 10 "
            "rapid marks should produce 1 fsync. F7 re-reads config per message, "
            "and this is the write-side twin of that problem."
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

    cfg = copy.deepcopy(DEFAULT_CONFIG)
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
        "base_commit": "ede37fb",
        "python": sys.version.split()[0],
        "metrics": {
            "request_amplification": measure_request_amplification(),
            "event_loop_stall": measure_event_loop_stall(),
            "state_write_rate": measure_state_write_rate(),
            "parser_throughput": measure_parser_throughput(),
        },
        "not_capturable_here": {
            "M4_M5": "need corpus_labels.csv (Phase 2)",
            "M6_M7": "need corpus_labels.csv (Phase 2)",
            "M8": "needs fault injection against a real run",
            "M9": "needs a real placement",
            "M12": "needs 30 days of production logs",
            "M20_M22": "captured by their order's failing-first test (§4.3); defined inline as untracked tasks / tips lost at shutdown",
            "M21": "captured by its order's failing-first test (§5.1)",
        },
    }

    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)

    print(json.dumps(results, indent=2))
    print(f"\nwritten to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())