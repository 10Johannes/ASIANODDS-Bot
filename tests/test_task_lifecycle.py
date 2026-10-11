"""Order 21 / plan section 4.3 -- F5 (task registry) and F6 (bounded shutdown).

Two lifecycle defects the audit found:

* **F5** -- the retry coroutines are spawned with bare ``asyncio.create_task``
  and no reference is kept, so a raising task is silently dropped (GC logs
  *"exception was never retrieved"*) and nothing can be inspected or cancelled.
* **F6** -- ``BetPlacementQueue`` workers are abandoned on shutdown. A worker
  sitting mid-``PlaceBet`` can be killed in the window between the API accepting
  the bet and the reference being recorded (F35's permanent loss), and a bare
  ``except Exception: pass`` in the worker hid every worker-level failure.

The plan's metrics:

* **M20** -- untracked task count at shutdown. Must be 0.
* **M22** -- tips lost at shutdown. Must be 0 (implemented here as: an in-flight
  placement is allowed to finish, so its reference is recorded, before the
  worker is cancelled).

Run: python -m pytest tests/test_task_lifecycle.py -q
"""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

import telegram_bot.bet_queue as bq
import telegram_bot.telegram_bot as tb
from telegram_bot.bet_queue import BetPlacementQueue, PlacementJob

SRC = open(tb.__file__, encoding="utf-8").read()


# --------------------------------------------------------------------------
# F5 -- background-task registry
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_registry():
    tb._BACKGROUND_TASKS.clear()
    yield
    tb._BACKGROUND_TASKS.clear()


def test_spawn_background_tracks_and_discards():
    async def scenario():
        ran = []

        async def work():
            await asyncio.sleep(0)
            ran.append(True)

        task = tb.spawn_background(work())
        tracked_before = task in tb._BACKGROUND_TASKS
        await task
        await asyncio.sleep(0)  # let the done-callback run
        return ran, tracked_before, task

    ran, tracked_before, task = asyncio.run(scenario())
    assert ran == [True]
    assert tracked_before is True
    assert task not in tb._BACKGROUND_TASKS


def test_m20_no_untracked_tasks():
    """Every live task must be in the registry (M20 == 0)."""

    async def scenario():
        async def slow():
            await asyncio.sleep(30)

        tracked = tb.spawn_background(slow())
        await asyncio.sleep(0)
        current = asyncio.current_task()
        untracked = [
            t for t in asyncio.all_tasks() if t is not current and t is not tracked
        ]
        return untracked

    assert asyncio.run(scenario()) == []


def test_task_exception_is_retrieved_and_logged(caplog):
    async def scenario():
        async def boom():
            raise RuntimeError("retry blew up")

        task = tb.spawn_background(boom())
        try:
            await task
        except RuntimeError:
            pass
        await asyncio.sleep(0)  # let the done-callback log
        return task

    with caplog.at_level(logging.ERROR, logger=tb.logger.name):
        task = asyncio.run(scenario())

    assert task not in tb._BACKGROUND_TASKS
    assert any("retry blew up" in (r.getMessage() or "") for r in caplog.records), (
        "the retrieved task exception was not logged"
    )


def test_task_failure_does_not_kill_siblings():
    async def scenario():
        done = []

        async def fail():
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        async def ok():
            await asyncio.sleep(0)
            done.append(True)

        bad = tb.spawn_background(fail())
        good = tb.spawn_background(ok())
        try:
            await bad
        except RuntimeError:
            pass
        await good
        await asyncio.sleep(0)
        return done

    assert asyncio.run(scenario()) == [True]


def test_no_bare_create_task_in_module():
    """F5: retry spawns must go through the registry, not bare create_task."""
    assert "asyncio.create_task(" not in SRC, (
        "a bare asyncio.create_task remains; route it through spawn_background"
    )
    assert SRC.count("spawn_background(") >= 5


# --------------------------------------------------------------------------
# F6 -- bounded worker shutdown
# --------------------------------------------------------------------------


def _patch_config(monkeypatch, **overrides):
    cfg = {
        "bet_queue_max_size": 1000,
        "bet_queue_max_parallel": 1,
        "bet_queue_delay_seconds": 0,
        "maintenance_check_interval_seconds": 30,
    }
    cfg.update(overrides)
    monkeypatch.setattr(bq, "load_config", lambda: dict(cfg))
    return cfg


class _FakeClient:
    def is_logged_in(self):
        return {"Code": 0, "Result": {"CurrentlyLoggedIn": True}}


def _job():
    return PlacementJob(
        client_api=_FakeClient(),
        resolved={"bet_signature": "sig-1", "eventId": 1, "stake": 5},
        cfg={},
        chat="chat",
        message_id=1,
    )


async def _noop_log(_msg: str) -> None:
    return None


def test_double_shutdown_is_safe(monkeypatch):
    _patch_config(monkeypatch)
    logs = []

    async def log(msg):
        logs.append(msg)

    async def place(*_a):
        await asyncio.sleep(0)

    async def scenario():
        q = BetPlacementQueue(place_fn=place, log_fn=log, max_workers=1)
        await q.enqueue(_job())
        await asyncio.sleep(0.1)
        await q.shutdown(grace_seconds=0.5)
        await q.shutdown(grace_seconds=0.5)  # must not raise

    asyncio.run(scenario())


def test_shutdown_is_fast_when_idle(monkeypatch):
    _patch_config(monkeypatch)
    done = asyncio.Event()

    async def place(*_a):
        done.set()

    async def scenario():
        q = BetPlacementQueue(place_fn=place, log_fn=_noop_log, max_workers=1)
        await q.enqueue(_job())
        await asyncio.wait_for(done.wait(), timeout=2.0)
        await asyncio.sleep(0)  # worker loops back to the (now empty) queue
        t0 = time.perf_counter()
        await q.shutdown(grace_seconds=5.0)
        return time.perf_counter() - t0

    assert asyncio.run(scenario()) < 1.0, "idle shutdown waited on the grace period"


def test_shutdown_bounded_with_slow_placement(monkeypatch):
    _patch_config(monkeypatch)
    started = asyncio.Event()

    async def place(*_a):
        started.set()
        await asyncio.sleep(30)

    async def scenario():
        q = BetPlacementQueue(place_fn=place, log_fn=_noop_log, max_workers=1)
        await q.enqueue(_job())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        t0 = time.perf_counter()
        await q.shutdown(grace_seconds=0.5)
        return time.perf_counter() - t0

    elapsed = asyncio.run(scenario())
    assert elapsed < 3.0, f"shutdown was not bounded (took {elapsed:.2f}s)"


def test_m22_shutdown_does_not_lose_inflight_placement(monkeypatch):
    """A placement already in flight is allowed to finish (reference recorded)."""
    _patch_config(monkeypatch)
    started = asyncio.Event()
    completed = []

    async def place(*_a):
        started.set()
        await asyncio.sleep(0.15)
        completed.append(True)

    async def scenario():
        q = BetPlacementQueue(place_fn=place, log_fn=_noop_log, max_workers=1)
        await q.enqueue(_job())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await q.shutdown(grace_seconds=3.0)

    asyncio.run(scenario())
    assert completed == [True], "shutdown cancelled an in-flight placement"


def test_worker_exception_is_logged(monkeypatch, caplog):
    _patch_config(monkeypatch)
    logs = []

    async def log(msg):
        logs.append(msg)

    async def place(*_a):
        raise RuntimeError("kaboom")

    async def scenario():
        q = BetPlacementQueue(place_fn=place, log_fn=log, max_workers=1)
        await q.enqueue(_job())
        await asyncio.sleep(0.1)
        await q.shutdown(grace_seconds=0.5)

    with caplog.at_level(logging.ERROR, logger="telegram_bot.bet_queue"):
        asyncio.run(scenario())

    assert any("kaboom" in (m or "") for m in logs), (
        "the worker's failure was not surfaced to the operator log"
    )
    assert any(
        "kaboom" in (r.getMessage() or "") or (r.exc_info and "kaboom" in str(r.exc_info))
        for r in caplog.records
    ), "the worker's failure was not logged with a traceback"
