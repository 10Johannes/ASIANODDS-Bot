"""Regression tests for retired commands, aliases, and the help layout."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from telegram_bot.commands.bethistory import BETHISTORY_ALIASES
from telegram_bot.commands.removed import REMOVED_COMMANDS, handle_removed_command
from telegram_bot.telegram_bot import (
    _HELP_LAYOUT,
    _TELEGRAM_HELP_CHUNK_SIZE,
    get_help_messages,
    get_help_text,
)

ROOT = Path(__file__).resolve().parent.parent


class FakeEvent:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, text: str, **_kwargs) -> None:
        self.replies.append(str(text))


@pytest.mark.parametrize("command", sorted(REMOVED_COMMANDS))
def test_removed_commands_reply_with_pointer(command: str) -> None:
    event = FakeEvent()
    handled = asyncio.run(handle_removed_command(event, command))

    assert handled is True
    assert event.replies == [REMOVED_COMMANDS[command]]
    assert "Removed" in event.replies[0]


def test_unknown_command_is_not_handled() -> None:
    event = FakeEvent()
    assert asyncio.run(handle_removed_command(event, "/bethistory")) is False
    assert event.replies == []


def test_settledbets_alias_targets_30d_settled() -> None:
    assert BETHISTORY_ALIASES["/settledbets"] == ["30d", "settled"]


def test_help_lists_canonical_commands_only() -> None:
    text = get_help_text()

    for command in (
        "/help",
        "/balance",
        "/bets",
        "/bethistory",
        "/accountstatement",
        "/metrics",
        "/queuestatus",
        "/showconfig",
        "/stake",
        "/leagues",
        "/bettype",
        "/setchannel",
        "/channelstake",
        "/tipsterstake",
        "/forceoutgoing",
        "/catchup",
        "/retry",
        "/restart",
    ):
        assert command in text, f"{command} missing from /help"

    for command in REMOVED_COMMANDS:
        assert command not in text, f"removed command {command} is still advertised"

    assert "/settledbets" in text
    assert "alias for `/bethistory 30d settled`" in text
    assert "Pending (current)" in text
    assert "history_timezone" in text


def test_help_command_entries_are_unique() -> None:
    seen: dict[str, int] = {}
    for section in _HELP_LAYOUT:
        for command, _description in section.get("rows") or []:
            for name in re.findall(r"/([a-z]+)", command):
                seen[name] = seen.get(name, 0) + 1
    duplicates = {name: count for name, count in seen.items() if count > 1}
    assert not duplicates, f"duplicate help entries: {duplicates}"


def test_help_chunks_fit_telegram_limit() -> None:
    chunks = get_help_messages()
    assert chunks
    for chunk in chunks:
        assert len(chunk) <= _TELEGRAM_HELP_CHUNK_SIZE


def test_dispatch_uses_tombstones_and_history_alias() -> None:
    source = (ROOT / "telegram_bot" / "telegram_bot.py").read_text(encoding="utf-8")
    assert "if cmd in REMOVED_COMMANDS:" in source
    assert "cmd in BETHISTORY_ALIASES" in source
    for stale in (
        "handle_nonrunningbets_command",
        "handle_settledbets_command",
        "handle_exportwagers_command",
        "EXPORTWAGERS_COMMANDS",
    ):
        assert stale not in source
