"""F11 step 1 -- the extracted config-list commands.
 
Pins ``/channelstakelist``, ``/channelforwardlist`` and ``/tipsterlist``
as they were inline in ``telegram_bot.py`` (verbatim move).
 
Run: python -m pytest tests/test_commands_configlists.py -q
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.commands import configlists  # noqa: E402


class FakeEvent:
    def __init__(self):
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append((text, kwargs))


def _run(event, cfg, cmd):
    asyncio.run(configlists.handle_config_list_command(event, cfg, cmd))


def test_command_tuple():
    assert configlists.CONFIG_LIST_COMMANDS == (
        "/channelstakelist",
        "/channelforwardlist",
        "/tipsterlist",
    )


def test_channelstakelist_empty():
    event = FakeEvent()
    _run(event, {}, "/channelstakelist")
    assert event.replies == [("ℹ️ No channel stake overrides configured.", {})]


def test_channelstakelist_lists_overrides():
    event = FakeEvent()
    cfg = {
        "channel_settings": {
            "-100123": {"base_stake": 10.0, "min_stake": 5.0, "max_unit": 2}
        }
    }
    _run(event, cfg, "/channelstakelist")
    assert len(event.replies) == 1
    text, kwargs = event.replies[0]
    assert kwargs == {"parse_mode": "markdown"}
    assert "*Channel Stake Overrides:*" in text
    assert "*-100123*" in text
    assert "base=€10.0" in text
    assert "min=€5.0" in text
    assert "maxunit=2" in text


def test_channelforwardlist_empty():
    event = FakeEvent()
    _run(event, {}, "/channelforwardlist")
    assert event.replies == [
        ("ℹ️ No per-channel forwarding modes configured (default is bet-only).", {})
    ]


def test_channelforwardlist_normalizes_modes():
    event = FakeEvent()
    cfg = {"channel_forwarding": {"@chan": "ALL", "-1001": {"mode": "BetOnly"}}}
    _run(event, cfg, "/channelforwardlist")
    assert len(event.replies) == 1
    text, kwargs = event.replies[0]
    assert kwargs == {"parse_mode": "markdown"}
    assert "*Per-Channel Forwarding Modes:*" in text
    assert "*@chan*" in text
    assert "`all`" in text
    assert "*-1001*" in text
    assert "`bet`" in text


def test_tipsterlist_empty():
    event = FakeEvent()
    _run(event, {}, "/tipsterlist")
    assert event.replies == [("📋 No tipster-specific settings configured.", {})]


def test_tipsterlist_lists_tipsters():
    event = FakeEvent()
    cfg = {
        "tipster_settings": {
            "TipsterA": {
                "base_stake": 20.0,
                "min_stake": 10.0,
                "max_stake": 50.0,
                "min_unit": 1,
                "max_unit": 4,
                "raise_to_bookie_minimum": True,
            }
        }
    }
    _run(event, cfg, "/tipsterlist")
    assert len(event.replies) == 1
    text, kwargs = event.replies[0]
    assert kwargs == {"parse_mode": "markdown"}
    assert "*Configured Tipsters:*" in text
    assert "*TipsterA*" in text
    assert "Base Stake: €20.0" in text
    assert "Min Unit: 1" in text
    assert "Max Unit: 4" in text
    assert "Raise to Bookie Min: True" in text
