"""Reaction markers and the /retake command."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from telegram_bot import reactions
from telegram_bot import telegram_bot as tb
from telegram_bot.commands import retake


class _FakeClient:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = []
        self.input_calls = 0
        self.last_chat = None

    async def get_input_entity(self, chat):
        self.input_calls += 1
        self.last_chat = chat
        return ("peer", chat)

    async def __call__(self, request):
        if self.fail:
            raise RuntimeError("reaction disabled")
        self.calls.append(request)
        return "ok"


def test_reaction_mapping() -> None:
    assert reactions.reaction_for_outcome("placed") == reactions.REACTION_PLACED
    assert (
        reactions.reaction_for_outcome("synthetic_dry_run")
        == reactions.REACTION_DRY_RUN
    )
    for value in (
        "rejected_all_levels",
        "skipped_odds_tolerance",
        "skipped_no_fresh_line",
        "skipped_insufficient_balance",
        "skipped_balance_unknown",
        "skipped_bookie_limits",
    ):
        assert reactions.reaction_for_outcome(value) == reactions.REACTION_RETAKE
    for value in (
        "failed_transient",
        "unknown_timeout",
        "skipped_guard_unknown",
        "future_unknown_outcome",
    ):
        assert reactions.reaction_for_outcome(value) == reactions.REACTION_SKIPPED


def test_skip_reason_mapping() -> None:
    assert (
        reactions.reaction_for_skip_reason("this bet is already recorded")
        == reactions.REACTION_PLACED
    )
    assert (
        reactions.reaction_for_skip_reason("match date 2026-12-05 is in the past")
        == reactions.REACTION_SKIPPED
    )
    assert (
        reactions.reaction_for_skip_reason("Match not listed on AsianOdds")
        == reactions.REACTION_RETAKE
    )
    assert (
        reactions.reaction_for_skip_reason("Ambiguous fixtures")
        == reactions.REACTION_SKIPPED
    )


def test_set_reaction_sends_exact_emoji_and_caches_peer() -> None:
    client = _FakeClient()
    ok = asyncio.run(
        reactions.set_bet_reaction(client, "-100123", 42, reactions.REACTION_PLACED)
    )
    assert ok is True
    assert client.input_calls == 1
    assert client.last_chat == -100123
    request = client.calls[0]
    assert request.msg_id == 42
    assert request.reaction[0].emoticon == reactions.REACTION_PLACED

    asyncio.run(
        reactions.set_bet_reaction(client, "-100123", 43, reactions.REACTION_RETAKE)
    )
    assert client.input_calls == 1  # cached


def test_set_reaction_keeps_username_as_string() -> None:
    client = _FakeClient()
    asyncio.run(
        reactions.set_bet_reaction(client, "@chan", 42, reactions.REACTION_PLACED)
    )
    assert client.last_chat == "@chan"


def test_set_reaction_is_noop_without_inputs() -> None:
    assert asyncio.run(reactions.set_bet_reaction(None, "@c", 1, "x")) is False
    assert asyncio.run(reactions.set_bet_reaction(_FakeClient(), None, 1, "x")) is False
    assert asyncio.run(reactions.set_bet_reaction(_FakeClient(), "@c", None, "x")) is False
    assert asyncio.run(reactions.set_bet_reaction(_FakeClient(), "@c", 1, None)) is False


def test_set_reaction_swallows_failures() -> None:
    assert (
        asyncio.run(
            reactions.set_bet_reaction(
                _FakeClient(fail=True), "@c", 1, reactions.REACTION_PLACED
            )
        )
        is False
    )


def _message_with_reaction(message_id: int, emoji: str, text: str = "A vs B"):
    return SimpleNamespace(
        id=message_id,
        message=text,
        reactions=SimpleNamespace(
            results=[
                SimpleNamespace(
                    chosen_order=1,
                    reaction=SimpleNamespace(emoticon=emoji),
                )
            ]
        ),
    )


def test_message_has_chosen_reaction_checks_chosen_order() -> None:
    marked = _message_with_reaction(1, reactions.REACTION_RETAKE)
    assert reactions.message_has_chosen_reaction(
        marked, reactions.REACTION_RETAKE
    ) is True
    assert reactions.message_has_chosen_reaction(
        marked, reactions.REACTION_PLACED
    ) is False

    not_chosen = SimpleNamespace(
        reactions=SimpleNamespace(
            results=[
                SimpleNamespace(
                    chosen_order=None,
                    reaction=SimpleNamespace(emoticon=reactions.REACTION_RETAKE),
                )
            ]
        )
    )
    assert reactions.message_has_chosen_reaction(
        not_chosen, reactions.REACTION_RETAKE
    ) is False


def test_schedule_reaction_respects_config(monkeypatch) -> None:
    spawned = []

    def fake_spawn(coro):
        spawned.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(tb, "_TELEGRAM_CLIENT", object())
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    monkeypatch.setattr(
        tb,
        "load_config",
        lambda: {
            "telegram_reactions_enabled": True,
            "telegram_reactions_catch_up": True,
        },
    )
    tb._schedule_reaction("@c", 1, reactions.REACTION_PLACED)
    assert len(spawned) == 1

    monkeypatch.setattr(
        tb,
        "load_config",
        lambda: {
            "telegram_reactions_enabled": False,
            "telegram_reactions_catch_up": True,
        },
    )
    tb._schedule_reaction("@c", 1, reactions.REACTION_PLACED)
    assert len(spawned) == 1

    monkeypatch.setattr(
        tb,
        "load_config",
        lambda: {
            "telegram_reactions_enabled": True,
            "telegram_reactions_catch_up": False,
        },
    )
    tb._schedule_reaction("@c", 1, reactions.REACTION_PLACED, catch_up=True)
    assert len(spawned) == 1
    tb._schedule_reaction("@c", 1, reactions.REACTION_PLACED, catch_up=False)
    assert len(spawned) == 2


class _RetakeClient:
    def __init__(self, messages):
        self.messages = messages
        self.by_id = {message.id: message for message in messages}

    async def get_input_entity(self, chat):
        return "peer"

    async def get_messages(self, peer, limit=None, ids=None):
        if ids is not None:
            return self.by_id.get(ids)
        return self.messages


class _Event:
    def __init__(self):
        self.chat_id = -100123
        self.replies = []

    async def reply(self, text, **_kwargs):
        self.replies.append(str(text))


def _run_retake(monkeypatch, messages, args, reprocess=None, claim=None):
    event = _Event()
    client = _RetakeClient(messages)
    spawned = []

    def spawn(coro):
        spawned.append(coro)

    async def _reprocess(message):
        if reprocess:
            await reprocess(message)

    asyncio.run(
        retake.handle_retake_command(
            event,
            {},
            ["/retake", *args],
            client=client,
            reprocess=_reprocess,
            spawn=spawn,
            claim=claim,
        )
    )
    return event, spawned


def test_retake_lists_marked_messages(monkeypatch) -> None:
    message = _message_with_reaction(10, reactions.REACTION_RETAKE, "Team A vs Team B")
    event, spawned = _run_retake(monkeypatch, [message], [])
    assert spawned == []
    assert "10" in event.replies[0]
    assert "Team A vs Team B" in event.replies[0]


def test_retake_requires_retake_reaction(monkeypatch) -> None:
    message = _message_with_reaction(10, reactions.REACTION_SKIPPED)
    event, spawned = _run_retake(monkeypatch, [message], ["10"])
    assert spawned == []
    assert "not marked" in event.replies[0]


def test_retake_one_spawns_reprocess(monkeypatch) -> None:
    message = _message_with_reaction(10, reactions.REACTION_RETAKE)
    seen = []

    async def _reprocess(msg):
        seen.append(msg.id)

    event, spawned = _run_retake(monkeypatch, [message], ["10"], _reprocess)
    assert len(spawned) == 1
    asyncio.run(spawned[0])
    assert seen == [10]
    assert "Retake started" in event.replies[0]


def test_retake_all_spawns_sequential_reprocess(monkeypatch) -> None:
    messages = [
        _message_with_reaction(10, reactions.REACTION_RETAKE),
        _message_with_reaction(11, reactions.REACTION_RETAKE),
    ]
    seen = []

    async def _reprocess(msg):
        seen.append(msg.id)

    async def _no_sleep(_delay):
        return None

    monkeypatch.setattr(retake.asyncio, "sleep", _no_sleep)
    event, spawned = _run_retake(monkeypatch, messages, ["all"], _reprocess)
    assert len(spawned) == 1
    asyncio.run(spawned[0])
    assert seen == [10, 11]
    assert "Retake started for 2" in event.replies[0]


def test_retake_invalid_id_prints_usage(monkeypatch) -> None:
    event, spawned = _run_retake(monkeypatch, [], ["not-a-number"])
    assert spawned == []
    assert "Usage:" in event.replies[0]


def test_retake_claim_denied_reports_reason(monkeypatch) -> None:
    message = _message_with_reaction(10, reactions.REACTION_RETAKE)

    async def _claim(_message):
        return False, "retake budget exhausted"

    event, spawned = _run_retake(monkeypatch, [message], ["10"], claim=_claim)
    assert spawned == []
    assert "budget exhausted" in event.replies[0]


def test_retake_all_filters_denied_messages(monkeypatch) -> None:
    messages = [
        _message_with_reaction(10, reactions.REACTION_RETAKE),
        _message_with_reaction(11, reactions.REACTION_RETAKE),
    ]

    async def _claim(message):
        if message.id == 10:
            return True, ""
        return False, "retake budget exhausted"

    async def _no_sleep(_delay):
        return None

    monkeypatch.setattr(retake.asyncio, "sleep", _no_sleep)
    event, spawned = _run_retake(monkeypatch, messages, ["all"], claim=_claim)
    assert len(spawned) == 1
    assert "skipped by budget" in event.replies[0]
    for coro in spawned:
        coro.close()
