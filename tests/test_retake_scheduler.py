"""Automatic/manual retake budget, deadline, and sweeper."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from telegram_bot import state as state_mod
from telegram_bot import telegram_bot as tb
from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.reactions import (
    REACTION_PLACED,
    REACTION_RETAKE,
    REACTION_SKIPPED,
)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    monkeypatch.setattr(state_mod, "STATE_FILE", str(path))
    state_mod.suppress_state_writes(False)
    tb._RETAKE_ACTIVE.clear()
    yield path
    try:
        state_mod.flush_state()
    except Exception:
        pass
    state_mod.suppress_state_writes(False)
    tb._RETAKE_ACTIVE.clear()


def _cfg(**overrides):
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


def test_retake_state_roundtrip() -> None:
    state_mod.set_retake("@c", 7, attempts=1, next_ts=123.0, kickoff_ts=456.0)
    assert state_mod.get_retake("@c", 7) == {
        "attempts": 1,
        "next_ts": 123.0,
        "kickoff_ts": 456.0,
    }
    assert state_mod.list_retakes() == [
        ("@c", 7, {"attempts": 1, "next_ts": 123.0, "kickoff_ts": 456.0})
    ]
    state_mod.clear_retake("@c", 7)
    assert state_mod.get_retake("@c", 7) is None


def test_claim_consumes_one_attempt(monkeypatch) -> None:
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    allowed, reason = tb._claim_retake_attempt("@c", 7)
    assert allowed is True
    assert reason == ""
    data = state_mod.get_retake("@c", 7)
    assert data is not None
    assert data["attempts"] == 1


def test_claim_budget_exhausted_marks_skipped(monkeypatch) -> None:
    state_mod.set_retake("@c", 7, attempts=3, next_ts=0, kickoff_ts=None)
    captured = []
    monkeypatch.setattr(
        tb, "_schedule_reaction", lambda *a, **k: captured.append((a, k))
    )
    monkeypatch.setattr(tb, "load_config", lambda: _cfg(retake_max_attempts=3))
    allowed, reason = tb._claim_retake_attempt("@c", 7)
    assert allowed is False
    assert "budget" in reason
    assert state_mod.get_retake("@c", 7) is None
    assert captured[0][0][2] == REACTION_SKIPPED


def test_claim_before_kickoff_deadline_marks_skipped(monkeypatch) -> None:
    kickoff = time.time() + 60  # one minute away; deadline is five
    state_mod.set_retake("@c", 7, attempts=0, next_ts=0, kickoff_ts=kickoff)
    captured = []
    monkeypatch.setattr(
        tb, "_schedule_reaction", lambda *a, **k: captured.append((a, k))
    )
    monkeypatch.setattr(
        tb,
        "load_config",
        lambda: _cfg(retake_deadline_minutes_before_kickoff=5.0),
    )
    allowed, reason = tb._claim_retake_attempt("@c", 7)
    assert allowed is False
    assert "deadline" in reason
    assert state_mod.get_retake("@c", 7) is None
    assert captured[0][0][2] == REACTION_SKIPPED


def test_claim_disabled_allows_manual_without_state(monkeypatch) -> None:
    monkeypatch.setattr(tb, "load_config", lambda: _cfg(retake_enabled=False))
    allowed, reason = tb._claim_retake_attempt("@c", 7)
    assert allowed is True
    assert reason == ""
    assert state_mod.get_retake("@c", 7) is None


def test_claim_denies_when_retake_already_active(monkeypatch) -> None:
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    tb._RETAKE_ACTIVE.add("@c:7")
    allowed, reason = tb._claim_retake_attempt("@c", 7)
    assert allowed is False
    assert "in progress" in reason


def test_schedule_reaction_registers_retake(monkeypatch) -> None:
    spawns = []

    def fake_spawn(coro):
        spawns.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(tb, "_TELEGRAM_CLIENT", object())
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    kickoff = time.time() + 3600
    tb._schedule_reaction(
        "@c", 7, REACTION_RETAKE, bet_info={"kickoff_ts": kickoff}
    )
    data = state_mod.get_retake("@c", 7)
    assert data is not None
    assert data["attempts"] == 0
    assert data["kickoff_ts"] == kickoff


def test_schedule_reaction_deadline_marks_skipped(monkeypatch) -> None:
    spawns = []
    recorded = []

    async def fake_set(*args):
        recorded.append(args[3])

    def fake_spawn(coro):
        spawns.append(coro)
        return None

    monkeypatch.setattr(tb, "_TELEGRAM_CLIENT", object())
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    monkeypatch.setattr(tb, "set_bet_reaction", fake_set)
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    tb._schedule_reaction(
        "@c", 7, REACTION_RETAKE, bet_info={"kickoff_ts": time.time() + 60}
    )
    assert state_mod.get_retake("@c", 7) is None
    asyncio.run(spawns[0])
    assert recorded == [REACTION_SKIPPED]


def test_schedule_reaction_live_marks_skipped(monkeypatch) -> None:
    spawns = []
    recorded = []

    async def fake_set(*args):
        recorded.append(args[3])

    def fake_spawn(coro):
        spawns.append(coro)
        return None

    monkeypatch.setattr(tb, "_TELEGRAM_CLIENT", object())
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    monkeypatch.setattr(tb, "set_bet_reaction", fake_set)
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    tb._schedule_reaction(
        "@c",
        7,
        REACTION_RETAKE,
        bet_info={"is_live": True, "kickoff_ts": time.time() + 3600},
    )
    assert state_mod.get_retake("@c", 7) is None
    asyncio.run(spawns[0])
    assert recorded == [REACTION_SKIPPED]


def test_schedule_reaction_success_clears_retake(monkeypatch) -> None:
    state_mod.set_retake("@c", 7, attempts=1, next_ts=0, kickoff_ts=None)
    spawns = []

    def fake_spawn(coro):
        spawns.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(tb, "_TELEGRAM_CLIENT", object())
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    tb._schedule_reaction("@c", 7, REACTION_PLACED)
    assert state_mod.get_retake("@c", 7) is None


class _FakeTelegramClient:
    def __init__(self, message):
        self.message = message

    async def get_input_entity(self, _entity):
        return "peer"

    async def get_messages(self, _peer, ids=None):
        return self.message


def _marked_message():
    return SimpleNamespace(
        id=7,
        message="Team A vs Team B\n🕒 Sat, Dec 5, 08:00 PM",
        date=None,
        reactions=SimpleNamespace(
            results=[
                SimpleNamespace(
                    chosen_order=0,
                    reaction=SimpleNamespace(emoticon=REACTION_RETAKE),
                )
            ]
        ),
    )


def test_sweeper_due_retake_spawns_processing(monkeypatch) -> None:
    state_mod.set_retake(
        "@c", 7, attempts=0, next_ts=0, kickoff_ts=time.time() + 3600
    )
    spawns = []
    processed = []

    async def fake_process(*args, **kwargs):
        processed.append((args, kwargs))

    def fake_spawn(coro):
        spawns.append(coro)
        return None

    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    monkeypatch.setattr(tb, "_process_bet_text", fake_process)
    asyncio.run(
        tb._sweep_retakes_once(_FakeTelegramClient(_marked_message()), object())
    )
    data = state_mod.get_retake("@c", 7)
    assert data is not None
    assert data["attempts"] == 1
    assert "@c:7" in tb._RETAKE_ACTIVE
    asyncio.run(spawns[0])
    assert processed
    assert "@c:7" not in tb._RETAKE_ACTIVE


def test_sweeper_budget_exhausted_marks_skipped(monkeypatch) -> None:
    state_mod.set_retake("@c", 7, attempts=3, next_ts=0, kickoff_ts=None)
    captured = []
    monkeypatch.setattr(
        tb, "_schedule_reaction", lambda *a, **k: captured.append((a, k))
    )
    monkeypatch.setattr(tb, "load_config", lambda: _cfg(retake_max_attempts=3))
    asyncio.run(tb._sweep_retakes_once(None, object()))
    assert state_mod.get_retake("@c", 7) is None
    assert captured[0][0][2] == REACTION_SKIPPED


def test_sweeper_refuses_unknown_outcome(monkeypatch) -> None:
    state_mod.set_retake("@c", 7, attempts=0, next_ts=0, kickoff_ts=None)
    state_mod.record_placement_outcome(
        "@c", 7, "unknown_timeout", skipped=True
    )
    captured = []
    monkeypatch.setattr(
        tb, "_schedule_reaction", lambda *a, **k: captured.append((a, k))
    )
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    asyncio.run(tb._sweep_retakes_once(None, object()))
    assert state_mod.get_retake("@c", 7) is None
    assert captured[0][0][2] == REACTION_SKIPPED


def test_sweeper_marks_stale_placed_state_as_taken(monkeypatch) -> None:
    state_mod.set_retake("@c", 7, attempts=0, next_ts=0, kickoff_ts=None)
    state_mod.record_placement_outcome("@c", 7, "placed")
    captured = []
    monkeypatch.setattr(
        tb, "_schedule_reaction", lambda *a, **k: captured.append((a, k))
    )
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    asyncio.run(tb._sweep_retakes_once(None, object()))
    assert state_mod.get_retake("@c", 7) is None
    assert captured[0][0][2] == REACTION_PLACED


def test_sweeper_allows_safe_outcome(monkeypatch) -> None:
    state_mod.set_retake("@c", 7, attempts=0, next_ts=0, kickoff_ts=None)
    state_mod.record_placement_outcome(
        "@c", 7, "skipped_bookie_limits", skipped=True
    )
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    asyncio.run(tb._sweep_retakes_once(None, object()))
    assert state_mod.get_retake("@c", 7) is not None


def test_sweeper_not_due_is_untouched(monkeypatch) -> None:
    state_mod.set_retake(
        "@c", 7, attempts=0, next_ts=time.time() + 3600, kickoff_ts=None
    )
    monkeypatch.setattr(tb, "load_config", lambda: _cfg())
    asyncio.run(tb._sweep_retakes_once(None, object()))
    assert state_mod.get_retake("@c", 7) is not None
