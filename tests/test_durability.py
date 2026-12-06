"""Orders 22 / 22b / plan section 5.4 -- F3: placements must never be silently
lost to a full queue or a crash.

Order 22 (queue-full rejection)
-------------------------------
``enqueue_bet_placement`` writes the ingress dedup markers (``bet_done`` /
``bet_sig``) *before* it hands the job to the queue, and
``BetPlacementQueue.enqueue`` used to ``return`` silently when the queue was
full. The marker therefore stayed set for a tip that was never queued and never
placed: catch-up skipped it (``has_bet_for_message``) and the signature dedup
blocked it. A logged warning was the only trace -- a silently lost bet.

The fix keeps the pre-mark (it is what stops a duplicate copy of the same tip
being processed while the first is queued) but *un-marks* it when the queue
rejects the job, so the tip stays replayable.

Order 22b (pending/ two-phase marking + startup crash recovery, M8)
------------------------------------------------------------------
The same F3 defect class, one step wider: a process that dies *between* the
pre-mark and the terminal outcome also loses the tip, because the pre-mark
survives and catch-up will not replay it. Every accepted placement is now also
written to ``pending/`` (one JSON file per tip, ``telegram_bot.pending_store``);
the file is deleted when a terminal outcome is recorded, and on startup
``recover_pending_placements`` scans what a previous process left behind and
re-queues it (or alerts) -- the record is never silently discarded. The tests
below inject faults at each transition and assert the invariant of plan section
5.4: **every tip is placed exactly once or explicitly recorded as
skipped/failed** (M8 = 0 lost per 1,000 tips).

Run: python -m pytest tests/test_durability.py -q
"""
from __future__ import annotations
import copy

import asyncio
import os
import random
import time

import pytest

import telegram_bot.bet_queue as bq
import telegram_bot.pending_store as pending_mod
import telegram_bot.telegram_bot as tb
from telegram_bot import metrics
from telegram_bot import state as state_mod
from telegram_bot.bet_queue import BetPlacementQueue, PlacementJob
from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.validation import GuardResult


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(pending_mod, "PENDING_DIR", str(tmp_path / "pending"))
    state_mod.suppress_state_writes(False)
    metrics.reset()
    yield
    try:
        state_mod.flush_state()
    except Exception:
        pass
    state_mod.suppress_state_writes(False)
    metrics.reset()


def _patch_config(monkeypatch, **overrides):
    cfg = {
        "bet_queue_max_size": 30,
        "bet_queue_max_parallel": 1,
        "bet_queue_delay_seconds": 0,
        "maintenance_check_interval_seconds": 30,
        "bet_queue_enabled": True,
        "placement_dry_run": False,
    }
    cfg.update(overrides)
    monkeypatch.setattr(bq, "load_config", lambda: dict(cfg))
    return cfg


def _job():
    return PlacementJob(
        client_api=object(),
        resolved={"bet_signature": "sig-1", "eventId": 1, "stake": 5},
        cfg={},
        chat="@chan",
        message_id=1,
    )


async def _noop_place(*_a) -> None:
    return None


async def _noop_log(_msg: str) -> None:
    return None


# ---------------------------------------------------------------------------
# Queue level
# ---------------------------------------------------------------------------


def test_enqueue_returns_false_when_full(monkeypatch):
    _patch_config(monkeypatch, bet_queue_max_size=0)
    logs = []

    async def log(msg):
        logs.append(msg)

    async def scenario():
        q = BetPlacementQueue(place_fn=_noop_place, log_fn=log, max_workers=1)
        accepted = await q.enqueue(_job())
        await q.shutdown(grace_seconds=0.1)
        return accepted

    assert asyncio.run(scenario()) is False
    assert any("full" in m.lower() for m in logs), "no alert was raised"


def test_enqueue_returns_true_when_accepted(monkeypatch):
    _patch_config(monkeypatch, bet_queue_max_size=10)

    async def scenario():
        q = BetPlacementQueue(place_fn=_noop_place, log_fn=_noop_log, max_workers=1)
        accepted = await q.enqueue(_job())
        await q.shutdown(grace_seconds=0.1)
        return accepted

    assert asyncio.run(scenario()) is True


# ---------------------------------------------------------------------------
# Caller level -- the tip must remain replayable
# ---------------------------------------------------------------------------


def test_full_queue_leaves_the_tip_unmarked(monkeypatch):
    """The F3 loss: pre-marked, then dropped by a full queue.

    After the fix the markers are gone, so catch-up will replay the tip and the
    signature guard will not block it.
    """
    cfg = _patch_config(monkeypatch, bet_queue_max_size=0)
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))
    logs = []

    async def log(msg):
        logs.append(msg)

    q = BetPlacementQueue(place_fn=_noop_place, log_fn=log, max_workers=1)
    monkeypatch.setattr(tb, "_placement_queue", q)

    resolved = {"bet_signature": "sig-full", "uuid": "u", "stake": 5}

    async def scenario():
        await tb.enqueue_bet_placement(object(), resolved, cfg, "@chan", 42)
        await q.shutdown(grace_seconds=0.1)

    asyncio.run(scenario())

    assert state_mod.has_bet_for_message("@chan", 42) is False, (
        "a rejected tip was left marked as processed -> permanently lost"
    )
    assert state_mod.has_bet_signature("sig-full") is False
    assert pending_mod.scan_pending() == [], (
        "a rejected tip must not leave an in-flight record behind"
    )
    assert any("full" in m.lower() for m in logs), "no alert was raised"


def test_accepted_placement_keeps_the_ingress_markers(monkeypatch):
    """Control: the pre-mark must survive a successful enqueue, or the duplicate
    guard loses its purpose."""
    cfg = _patch_config(monkeypatch, bet_queue_max_size=10)
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))

    q = BetPlacementQueue(place_fn=_noop_place, log_fn=_noop_log, max_workers=1)
    monkeypatch.setattr(tb, "_placement_queue", q)

    resolved = {"bet_signature": "sig-ok", "uuid": "u", "stake": 5}

    async def scenario():
        await tb.enqueue_bet_placement(object(), resolved, cfg, "@chan", 7)
        await q.shutdown(grace_seconds=0.1)

    asyncio.run(scenario())

    assert state_mod.has_bet_for_message("@chan", 7) is True
    assert state_mod.has_bet_signature("sig-ok") is True


# ---------------------------------------------------------------------------
# Order 22b -- pending/ two-phase marking
# ---------------------------------------------------------------------------


def test_accepted_placement_writes_a_pending_record(monkeypatch):
    """On accept the tip is persisted as recoverable-until-terminal (F3)."""
    cfg = _patch_config(monkeypatch, bet_queue_max_size=10)
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))

    q = BetPlacementQueue(place_fn=_noop_place, log_fn=_noop_log, max_workers=1)
    monkeypatch.setattr(tb, "_placement_queue", q)

    resolved = {"bet_signature": "sig-pending-1", "uuid": "u", "stake": 5, "eventId": 3}

    async def scenario():
        await tb.enqueue_bet_placement(object(), resolved, cfg, "@chan", 11)
        await q.shutdown(grace_seconds=0.1)

    asyncio.run(scenario())

    records = pending_mod.scan_pending()
    assert len(records) == 1, f"pending records after accept: {records}"
    key, entry = records[0]
    assert key == pending_mod.pending_key_for("@chan", 11, "sig-pending-1")
    assert entry["chat"] == "@chan"
    assert entry["message_id"] == 11
    assert entry["resolved"]["bet_signature"] == "sig-pending-1"


def test_terminal_outcome_clears_the_pending_record(monkeypatch):
    """PLACED is terminal: the in-flight record closes and the tip is marked done."""
    resolved = {"bet_signature": "sig-final-1", "uuid": "u", "stake": 5}
    tb._write_pending_entry(resolved, "@chan", 21)
    assert len(pending_mod.scan_pending()) == 1

    tb._finalize_placement_outcome(
        resolved, "@chan", 21, tb.PlacementOutcomeReason.PLACED
    )

    assert pending_mod.scan_pending() == []
    assert state_mod.has_bet_for_message("@chan", 21) is True
    assert state_mod.has_bet_signature("sig-final-1") is True


def test_skipped_outcome_clears_pending_and_keeps_the_tip_replayable(monkeypatch):
    """SKIPPED_* is terminal for the attempt: the record closes and (F35) the
    tip stays replayable -- never marked done."""
    resolved = {"bet_signature": "sig-skip-1", "uuid": "u", "stake": 5}
    tb._write_pending_entry(resolved, "@chan", 22)
    assert len(pending_mod.scan_pending()) == 1

    tb._finalize_placement_outcome(
        resolved,
        "@chan",
        22,
        tb.PlacementOutcomeReason.SKIPPED_BALANCE,
        detail="insufficient",
    )

    assert pending_mod.scan_pending() == []
    assert state_mod.has_bet_for_message("@chan", 22) is False, (
        "F35: a skipped tip must stay replayable"
    )
    assert state_mod.has_bet_signature("sig-skip-1") is False


def test_dry_run_never_writes_a_pending_record(monkeypatch):
    """A dry run has nothing real in flight, so it must not leave a recoverable
    record -- recovering it later would place a real bet for a diagnostic tip."""
    cfg = _patch_config(monkeypatch, bet_queue_max_size=10, placement_dry_run=True)
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))

    q = BetPlacementQueue(place_fn=_noop_place, log_fn=_noop_log, max_workers=1)
    monkeypatch.setattr(tb, "_placement_queue", q)

    resolved = {"bet_signature": "sig-dry", "uuid": "u", "stake": 5}

    async def scenario():
        await tb.enqueue_bet_placement(object(), resolved, cfg, "@chan", 31)
        await q.shutdown(grace_seconds=0.1)

    asyncio.run(scenario())

    assert pending_mod.scan_pending() == []
    assert state_mod.has_bet_for_message("@chan", 31) is False


# ---------------------------------------------------------------------------
# Order 22b -- startup crash recovery
# ---------------------------------------------------------------------------


def _write_crash_record(key, *, reset_age=True):
    """Write a pending record exactly as a crashed process would leave one."""
    payload = {
        "key": key,
        "chat": "@chan",
        "message_id": 51,
        "original_message": "tip text",
        "bet_signature": "sig-crash-1",
        "eventId": 9,
        "stake": 5,
        "resolved": {"bet_signature": "sig-crash-1", "eventId": 9, "stake": 5, "uuid": "u"},
        "written_at": time.time() - 9999 if reset_age else time.time(),
    }
    pending_mod.write_pending(key, payload)
    return payload


def test_stale_pending_is_alerted_and_kept_when_recovery_off(monkeypatch):
    """recovery disabled -> the entry is alerted and left in place for manual
    review, never silently discarded."""
    cfg = _patch_config(
        monkeypatch,
        pending_recovery_on_startup=False,
        pending_recovery_threshold_seconds=0,
    )
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))
    logs = []

    async def log(msg):
        logs.append(msg)

    monkeypatch.setattr(tb, "log_message", log)

    _write_crash_record("stale-tip")

    async def scenario():
        await tb.recover_pending_placements(object(), cfg)

    asyncio.run(scenario())

    assert any("stale-tip" in m for m in logs), f"no alert was raised: {logs}"
    keys = [k for k, _ in pending_mod.scan_pending()]
    assert "stale-tip" in keys, "the record was discarded without the operator being told"


def test_crash_recovery_requeues_the_tip_and_refreshes_pending(monkeypatch):
    """Kill between mark and enqueue / between enqueue and place: on restart the
    tip is re-queued through the normal pipeline (exactly once) and a fresh
    in-flight record takes its place."""
    cfg = _patch_config(
        monkeypatch,
        bet_queue_max_size=10,
        pending_recovery_on_startup=True,
        pending_recovery_threshold_seconds=0,
    )
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))
    logs = []

    async def log(msg):
        logs.append(msg)

    monkeypatch.setattr(tb, "log_message", log)

    placed = []

    async def recorder_place(client_api, resolved, cfg, chat, message_id, original_message=None):
        placed.append(resolved.get("bet_signature"))

    q = BetPlacementQueue(place_fn=recorder_place, log_fn=log, max_workers=1)
    monkeypatch.setattr(tb, "_placement_queue", q)

    # Crash: markers set + pending record present, no terminal outcome.
    resolved = {"bet_signature": "sig-crash-1", "uuid": "u", "stake": 5}
    tb._write_pending_entry(resolved, "@chan", 51)
    assert len(pending_mod.scan_pending()) == 1

    async def scenario():
        await tb.recover_pending_placements(object(), cfg)
        await asyncio.sleep(0.1)  # let the worker drain the re-queued job
        await q.shutdown(grace_seconds=0.2)

    asyncio.run(scenario())

    assert placed == ["sig-crash-1"], f"recovery did not re-place the tip: {placed}"
    assert any("re-queuing" in m for m in logs), f"no recovery alert: {logs}"
    # the re-queued tip is in flight again: one fresh record, not two
    records = pending_mod.scan_pending()
    assert len(records) == 1, records
    assert records[0][1]["resolved"]["bet_signature"] == "sig-crash-1"
    assert state_mod.has_bet_for_message("@chan", 51) is True


def test_recovered_tip_already_on_the_book_is_not_placed_twice(monkeypatch):
    """Kill between place and mark: the re-queue runs the real duplicate guard,
    which marks + closes the record without a second PlaceBet."""
    cfg_dict = copy.deepcopy(DEFAULT_CONFIG)
    cfg_dict.update(
        bet_queue_enabled=True,
        bet_queue_max_size=10,
        bet_queue_max_parallel=1,
        bet_queue_delay_seconds=0,
        placement_dry_run=False,
        pending_recovery_on_startup=True,
        pending_recovery_threshold_seconds=0,
    )
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg_dict))
    logs = []

    async def log(msg):
        logs.append(msg)

    monkeypatch.setattr(tb, "log_message", log)
    monkeypatch.setattr(
        tb, "is_duplicate_running_bet", lambda client, resolved: GuardResult.DUPLICATE
    )
    monkeypatch.setattr(
        tb, "_last_attempt_already_placed", lambda client, r: GuardResult.CLEAR
    )

    def boom_place(client, bet_info):
        raise AssertionError("a second PlaceBet was attempted for an already-placed bet")

    monkeypatch.setattr(tb, "place_bet", boom_place)

    q = BetPlacementQueue(place_fn=tb._place_bet_immediately, log_fn=log, max_workers=1)
    monkeypatch.setattr(tb, "_placement_queue", q)

    # Crash between place and confirm: markers + pending, no terminal outcome.
    resolved = {"bet_signature": "sig-dup-1", "uuid": "u", "stake": 5, "eventId": 77}
    tb._write_pending_entry(resolved, "@chan", 61)
    assert len(pending_mod.scan_pending()) == 1

    async def scenario():
        await tb.recover_pending_placements(object(), cfg_dict)
        await asyncio.sleep(0.1)
        await q.shutdown(grace_seconds=0.2)

    asyncio.run(scenario())

    assert pending_mod.scan_pending() == [], (
        "the duplicate verdict must close the in-flight record"
    )
    assert any("Duplicate" in m for m in logs), logs
    assert state_mod.has_bet_for_message("@chan", 61) is True


def test_unreadable_pending_record_is_kept_for_manual_review(monkeypatch):
    """A torn/corrupt pending file is alerted and kept -- deleting a record we
    cannot read would be a silent drop by another name."""
    cfg = _patch_config(
        monkeypatch,
        pending_recovery_on_startup=True,
        pending_recovery_threshold_seconds=0,
    )
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))
    logs = []

    async def log(msg):
        logs.append(msg)

    monkeypatch.setattr(tb, "log_message", log)

    path = pending_mod.pending_path("garbage")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"{not json")

    async def scenario():
        await tb.recover_pending_placements(object(), cfg)

    asyncio.run(scenario())

    assert any("garbage" in m for m in logs), f"no alert was raised: {logs}"
    assert os.path.exists(path), "an unreadable record must never be deleted"


def test_randomized_crash_never_loses_or_duplicates_a_tip(monkeypatch):
    """Plan 5.4 headline (M8): 100 rapid tips, kill at random points -> 0 lost,
    0 duplicated.

    Every tip goes through the REAL accept/finalize wiring -- marked processed +
    pending written -- then one of three fates chosen by the seeded dice: the
    process died before any terminal outcome ("in flight"), or the worker got to
    a terminal PLACED outcome, or to a SKIPPED outcome. Startup recovery then
    re-queues every in-flight tip. The invariant: each tip is placed exactly
    once or explicitly recorded as skipped/failed -- never lost, never doubled.
    """
    cfg = _patch_config(
        monkeypatch,
        bet_queue_max_size=64,
        bet_queue_max_parallel=4,
        pending_recovery_on_startup=True,
        pending_recovery_threshold_seconds=0,
    )
    monkeypatch.setattr(tb, "load_config", lambda: dict(cfg))

    logs = []

    async def log(msg):
        logs.append(msg)

    monkeypatch.setattr(tb, "log_message", log)

    placed = []

    async def recorder_place(client_api, resolved, cfg, chat, message_id, original_message=None):
        placed.append(resolved.get("bet_signature"))

    q = BetPlacementQueue(place_fn=recorder_place, log_fn=log, max_workers=4)
    monkeypatch.setattr(tb, "_placement_queue", q)

    rng = random.Random(22022)
    n = 100
    final_sigs: set[str] = set()
    skipped_sigs: set[str] = set()
    for i in range(n):
        sig = f"sig-rand-{i:03d}"
        resolved = {"bet_signature": sig, "uuid": f"u-{i}", "stake": 5, "eventId": i}
        # the wiring every tip goes through on accept:
        tb._mark_bet_processed(resolved, "@chan", 1000 + i)
        tb._write_pending_entry(resolved, "@chan", 1000 + i)
        fate = rng.choice(["in_flight", "placed", "skipped"])
        if fate == "placed":
            tb._finalize_placement_outcome(
                resolved, "@chan", 1000 + i, tb.PlacementOutcomeReason.PLACED
            )
            final_sigs.add(sig)
        elif fate == "skipped":
            tb._finalize_placement_outcome(
                resolved,
                "@chan",
                1000 + i,
                tb.PlacementOutcomeReason.SKIPPED_BALANCE,
                detail="fault injection",
            )
            skipped_sigs.add(sig)
        # 'in_flight': crash before any terminal outcome -- pending remains.

    inflight_count = n - len(final_sigs) - len(skipped_sigs)
    assert inflight_count > 0 and len(final_sigs) > 0 and len(skipped_sigs) > 0, (
        "the seeded dice collapsed into a single fate; the test would not be "
        "exercising all crash points"
    )
    assert len(pending_mod.scan_pending()) == inflight_count

    async def scenario():
        await tb.recover_pending_placements(object(), cfg)
        await asyncio.sleep(0.3)  # drain the re-queued jobs
        await q.shutdown(grace_seconds=0.5)

    asyncio.run(scenario())

    placed_sigs = set(placed)
    assert len(placed) == len(placed_sigs), (
        f"a tip was placed more than once: {sorted({s for s in placed if placed.count(s) > 1})}"
    )
    assert placed_sigs & final_sigs == set(), "a placed tip was re-placed after recovery"
    assert placed_sigs & skipped_sigs == set(), "a skipped tip was placed"
    assert len(placed) == inflight_count, (len(placed), inflight_count)

    all_sigs = {f"sig-rand-{i:03d}" for i in range(n)}
    accounted = placed_sigs | final_sigs | skipped_sigs
    lost = all_sigs - accounted
    assert lost == set(), f"tips lost under fault injection: {sorted(lost)}"
    # M8: tips lost per 1,000 tips under fault injection == 0
    m8 = len(lost) * 1000 // n
    assert m8 == 0