"""Phase 6 §7.2 (F27) — the parser must tolerate a partial or unsafe config.

``parse_bet_message`` is a pure function taking ``config: Dict[str, Any]`` and
formerly read five *bare subscripts* (``config["base_stake"]`` ...). Safe in
production only because ``load_config`` merges ``DEFAULT_CONFIG``; any test or
new caller passing a hand-built dict crashed with ``KeyError``.

Missing keys now fall back to ``DEFAULT_CONFIG``; a value that is not a finite
number, or that describes a nonsensical stake (non-positive base, ``min_stake >
max_stake``, ``max_unit < min_unit``, base above ``max_stake``), is a refusal
with a clear reason rather than a silent ``0`` that would place a €0 bet.

Run: python -m pytest tests/test_config.py -q
"""
from __future__ import annotations

import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.parser import parse_bet_message

TIP = """➡️ 🎯 New tip from OfficialPlay

🎾 Tennis • 📅 Pre-match
🆚 Shuai Zhang vs Kayla Day
🏆 WTA Cincinnati - R1
🕒 Sat, Aug 15, 02:00 PM

🎯 ML Match : Kayla Day @ 1.91 (1 U)"""


def test_empty_config_uses_defaults():
    """`{}` must behave exactly like a fully-populated default config."""
    parsed = parse_bet_message(TIP, {})
    assert parsed is not None, "an empty config must not KeyError"
    assert parsed["stake"] == 5.0  # DEFAULT_CONFIG base_stake * 1 U


def test_partial_config_defaults_the_rest():
    parsed = parse_bet_message(TIP, {"base_stake": 10})
    assert parsed is not None
    assert parsed["stake"] == 10.0


def test_missing_base_stake_does_not_keyerror():
    parsed = parse_bet_message(
        TIP,
        {"min_stake": 5, "max_stake": 20, "min_unit": 1, "max_unit": 2},
    )
    assert parsed is not None
    assert parsed["stake"] == 5.0


@pytest.mark.parametrize(
    "overrides",
    [
        {"base_stake": "abc"},   # not a number: must not silently become 0
        {"base_stake": 0},       # €0 bets
        {"base_stake": -5},      # negative stake
        {"base_stake": 1e9},     # above max_stake
        {"min_stake": 30},       # min_stake > max_stake (20)
        {"max_unit": 0},         # max_unit < min_unit (1)
    ],
)
def test_unsafe_stake_config_is_refused(overrides, caplog):
    skip: dict = {}
    with caplog.at_level(logging.ERROR, logger="telegram_bot.parser"):
        parsed = parse_bet_message(TIP, overrides, skip_detail=skip)
    assert parsed is None, f"unsafe config {overrides!r} must be refused"
    assert skip.get("skip_reason") == "INVALID_STAKE_CONFIG"
    assert any(r.levelno >= logging.ERROR for r in caplog.records), (
        "a refused stake config must be logged with a clear message"
    )
