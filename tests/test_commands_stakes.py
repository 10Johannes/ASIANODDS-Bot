"""F11 step 1 -- the extracted stake/unit command domain.

``handle_stake_commands`` is the first command domain moved out of the
4,600-line ``telegram_bot.py``. These tests drive it directly and pin the guards,
replies and ``save_config`` calls that used to live inline in ``handler``, so the
extraction is covered by behaviour, not just by "the module still imports".

Run: python -m pytest tests/test_commands_stakes.py -q
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.commands import stakes  # noqa: E402


class FakeEvent:
    def __init__(self):
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append(text)


@pytest.fixture()
def world(monkeypatch):
    saved = []
    monkeypatch.setattr(stakes, "save_config", lambda cfg: saved.append(dict(cfg)))
    cfg = {
        "base_stake": 5.0,
        "min_stake": 2.0,
        "max_stake": 50.0,
        "min_unit": 0.5,
        "max_unit": 10.0,
    }
    return FakeEvent(), cfg, saved


def _run(event, cfg, parts, cmd):
    asyncio.run(stakes.handle_stake_commands(event, cfg, parts, cmd))


def test_command_tuple_is_the_five_extracted_commands():
    assert stakes.STAKE_COMMANDS == ("/stake", "/minstake", "/maxstake", "/minunit", "/maxunit")


def test_stake_within_limits_updates_and_saves(world):
    event, cfg, saved = world
    _run(event, cfg, ["/stake", "10"], "/stake")
    assert cfg["base_stake"] == 10.0
    assert saved == [cfg] or saved[0]["base_stake"] == 10.0
    assert "Base stake updated" in event.replies[0]


def test_stake_below_minimum_is_refused(world):
    event, cfg, saved = world
    _run(event, cfg, ["/stake", "1"], "/stake")
    assert cfg["base_stake"] == 5.0
    assert saved == []
    assert "Minimum stake is 2.0" in event.replies[0]


def test_stake_above_maximum_is_refused(world):
    event, cfg, saved = world
    _run(event, cfg, ["/stake", "99"], "/stake")
    assert cfg["base_stake"] == 5.0
    assert saved == []
    assert "Maximum stake is 50.0" in event.replies[0]


def test_non_numeric_stake_is_refused(world):
    event, cfg, saved = world
    _run(event, cfg, ["/stake", "abc"], "/stake")
    assert cfg["base_stake"] == 5.0
    assert saved == []
    assert len(event.replies) == 1
    assert event.replies[0].endswith("Invalid stake amount.")


def test_minstake_updates_and_cross_checks_max(world):
    event, cfg, saved = world
    _run(event, cfg, ["/minstake", "3"], "/minstake")
    assert cfg["min_stake"] == 3.0
    assert saved and saved[0]["min_stake"] == 3.0
    event.replies.clear()
    _run(event, cfg, ["/minstake", "99"], "/minstake")
    assert cfg["min_stake"] == 3.0
    assert "cannot be higher than maximum stake" in event.replies[0]


def test_maxstake_updates_and_cross_checks_min(world):
    event, cfg, saved = world
    _run(event, cfg, ["/maxstake", "40"], "/maxstake")
    assert cfg["max_stake"] == 40.0
    assert saved and saved[0]["max_stake"] == 40.0
    event.replies.clear()
    _run(event, cfg, ["/maxstake", "1"], "/maxstake")
    assert cfg["max_stake"] == 40.0
    assert "cannot be lower than minimum stake" in event.replies[0]


def test_minunit_updates_and_cross_checks_max(world):
    event, cfg, saved = world
    _run(event, cfg, ["/minunit", "1"], "/minunit")
    assert cfg["min_unit"] == 1.0
    assert saved and saved[0]["min_unit"] == 1.0
    event.replies.clear()
    _run(event, cfg, ["/minunit", "99"], "/minunit")
    assert cfg["min_unit"] == 1.0
    assert "cannot be higher than maximum unit" in event.replies[0]


def test_maxunit_updates_and_cross_checks_min(world):
    event, cfg, saved = world
    _run(event, cfg, ["/maxunit", "5"], "/maxunit")
    assert cfg["max_unit"] == 5.0
    assert saved and saved[0]["max_unit"] == 5.0
    event.replies.clear()
    _run(event, cfg, ["/maxunit", "0.1"], "/maxunit")
    assert cfg["max_unit"] == 5.0
    assert "cannot be lower than minimum unit" in event.replies[0]


def test_other_command_is_ignored(world):
    event, cfg, saved = world
    _run(event, cfg, ["/help"], "/help")
    assert event.replies == []
    assert saved == []
    assert cfg == {
        "base_stake": 5.0,
        "min_stake": 2.0,
        "max_stake": 50.0,
        "min_unit": 0.5,
        "max_unit": 10.0,
    }
