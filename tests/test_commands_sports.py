"""F11 step 1 -- the extracted ``/sports`` command domain.

Pins the toggle matrix, the backwards-compatibility initialisation and the
single ``save_config`` call that used to live inline in ``telegram_bot.py``.

Run: python -m pytest tests/test_commands_sports.py -q
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.commands import sports  # noqa: E402


class FakeEvent:
    def __init__(self):
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append(text)


@pytest.fixture()
def world(monkeypatch):
    saved = []
    monkeypatch.setattr(sports, "save_config", lambda cfg: saved.append(dict(cfg)))
    return FakeEvent(), {}, saved


def _run(event, cfg, choice):
    asyncio.run(sports.handle_sports_command(event, cfg, ["/sports", choice]))


def _flags(cfg):
    return (
        cfg["allow_tennis"],
        cfg["allow_soccer"],
        cfg["allow_football"],
        cfg["allow_basketball"],
        cfg["allow_rugby_union"],
    )


def test_command_tuple_is_the_sports_command():
    assert sports.SPORTS_COMMANDS == ("/sports",)


def test_tennis_selects_only_tennis(world):
    event, cfg, saved = world
    _run(event, cfg, "tennis")
    assert _flags(cfg) == (True, False, False, False, False)
    assert saved and saved[0]["allow_tennis"] is True
    assert len(saved) == 1
    assert "Sports updated" in event.replies[0]


@pytest.mark.parametrize("choice", ["soccer", "football"])
def test_soccer_and_football_select_only_soccer(world, choice):
    event, cfg, saved = world
    _run(event, cfg, choice)
    assert _flags(cfg) == (False, True, True, False, False)
    assert len(saved) == 1


def test_basketball_selects_only_basketball(world):
    event, cfg, saved = world
    _run(event, cfg, "basketball")
    assert _flags(cfg) == (False, False, False, True, False)


@pytest.mark.parametrize("choice", ["rugby", "rugbyunion", "rugby_union"])
def test_rugby_aliases_select_only_rugby_union(world, choice):
    event, cfg, saved = world
    _run(event, cfg, choice)
    assert _flags(cfg) == (False, False, False, False, True)


def test_both_is_tennis_plus_soccer(world):
    event, cfg, saved = world
    _run(event, cfg, "both")
    assert _flags(cfg) == (True, True, True, False, False)


def test_all_enables_every_sport(world):
    event, cfg, saved = world
    _run(event, cfg, "all")
    assert _flags(cfg) == (True, True, True, True, True)


def test_missing_keys_are_initialised_before_toggling(world):
    event, cfg, saved = world
    cfg["allow_football"] = False  # no allow_soccer / allow_rugby_union yet
    _run(event, cfg, "tennis")
    assert _flags(cfg) == (True, False, False, False, False)
    assert "allow_soccer" in cfg and "allow_rugby_union" in cfg


def test_unknown_choice_is_refused_without_saving(world):
    event, cfg, saved = world
    _run(event, cfg, "cricket")
    assert saved == []
    # The backwards-compat initialisation runs before the choice check (as it did
    # inline), but no sport is *selected* and the usage line is sent.
    assert "allow_tennis" not in cfg
    assert len(event.replies) == 1
    assert "Use: /sports tennis" in event.replies[0]
