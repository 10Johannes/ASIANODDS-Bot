"""Order 22 / plan section 5.4 -- F3 (in part): a full queue must be a
**rejection**, not a silent drop.

The defect
----------
``enqueue_bet_placement`` writes the ingress dedup markers (``bet_done`` /
``bet_sig``) *before* it hands the job to the queue, and
``BetPlacementQueue.enqueue`` used to ``return`` silently when the queue was
full. The marker therefore stayed set for a tip that was never queued and never
placed: catch-up skipped it (``has_bet_for_message``) and the signature dedup
blocked it. A logged warning was the only trace -- a silently lost bet.

The fix here keeps the pre-mark (it is what stops a duplicate copy of the same
tip being processed while the first is queued) but *un-marks* it when the queue
rejects the job, so the tip stays replayable.

Order 22b extends this file with the ``pending/`` two-phase marking and the
startup crash-recovery tests; only the queue-full rejection lands in order 22.

Run: python -m pytest tests/test_durability.py -q
"""
from __future__ import annotations

import asyncio

import pytest

import telegram_bot.bet_queue as bq
import telegram_bot.telegram_bot as tb
from telegram_bot import metrics
from telegram_bot import state as state_mod
from telegram_bot.bet_queue import BetPlacementQueue, PlacementJob


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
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
