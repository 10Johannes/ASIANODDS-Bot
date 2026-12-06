"""Phase 6 §7.3 (F17) — numeric parsing must be total and finite.

``float()`` accepts ``'nan'``, ``'inf'`` and ``'1e400'`` (which overflows to
inf). Every one of those silently defeats the parser's downstream comparisons:
``nan < tip - tolerance`` is False, so the odds-tolerance guard passes and the
bet is placed. The unguarded conversions also raise ``ValueError`` on
locale-formatted or partially-matched input, and neither production call site
wraps ``_process_bet_text``, so a poison tip was dropped with only a stdout
traceback -- and could stall the catch-up cursor for its channel.

The fix extracts ``_safe_float``: finite or ``None``, never raises, negatives
allowed only where a handicap needs them.

Run: python -m pytest tests/test_numeric_parsing.py -q
"""
from __future__ import annotations
import copy

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.parser import parse_bet_message, _safe_float


def _cfg() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}
    return cfg


HUGE = "9" * 400  # overflows a double => inf


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1.85", 1.85),
        ("1,85", 1.85),        # locale comma decimal
        (" 1.85 ", 1.85),      # surrounding whitespace
        ("1e2", 100.0),        # scientific notation: accepted and pinned
        ("0", 0.0),            # zero passes here; stake clamping handles it
        ("abc", None),
        ("", None),
        (None, None),
        ("1.8.5", None),
        ("nan", None),
        ("-nan", None),
        ("inf", None),
        ("Infinity", None),
        ("-inf", None),
        ("1e400", None),       # overflow => inf => rejected
        (HUGE, None),          # very long digit string => inf => rejected
        ("-5", None),          # negative rejected by default (odds/stake)
        (float("nan"), None),
        (float("inf"), None),
        (True, None),          # bool is not a number the parser should consume
    ],
)
def test_safe_float_edge_table(raw, expected):
    """The §7.3 table, including every NaN/Inf case."""
    if expected is None:
        assert _safe_float(raw) is None, f"{raw!r} must be rejected"
    else:
        assert _safe_float(raw) == expected


def test_safe_float_allows_negative_when_asked():
    """A handicap is legitimately negative; the caller opts in."""
    assert _safe_float("-1.5", allow_negative=True) == -1.5
    assert _safe_float("-1,5", allow_negative=True) == -1.5
    assert _safe_float("nan", allow_negative=True) is None
    assert _safe_float("-inf", allow_negative=True) is None


# --- integration: the parser must refuse, never raise -----------------------

OVERFLOW_ODDS_TIP = f"""➡️ 🎯 New tip from OfficialPlay

🎾 Tennis • 📅 Pre-match
🆚 Shuai Zhang vs Kayla Day
🏆 WTA Cincinnati - R1
🕒 Sat, Aug 15, 02:00 PM

🎯 ML Match : Kayla Day @ {HUGE} (1 U)"""

OVERFLOW_STAKE_TIP = f"""🎾 Tennis • 📅 Pre-match
🆚 Daniil Medvedev vs Alex De Minaur
🏆 Tournoi : ATP Paris
— — 🎯 PARI:  Daniil Medvedev - ML — —
➡️ Prono: @1.3
💰Mise: {HUGE}u
📈 Min: 1.25"""


def test_valid_tip_still_parses():
    """Control: the guard must not disturb ordinary tips."""
    tip = """➡️ 🎯 New tip from OfficialPlay

🎾 Tennis • 📅 Pre-match
🆚 Shuai Zhang vs Kayla Day
🏆 WTA Cincinnati - R1
🕒 Sat, Aug 15, 02:00 PM

🎯 ML Match : Kayla Day @ 1.91 (1 U)"""
    parsed = parse_bet_message(tip, _cfg())
    assert parsed is not None
    assert parsed["odds"] == 1.91


def test_negative_handicap_still_parses():
    """Control: ``allow_negative`` keeps HDP tips (handicap -1.5) working."""
    tip = """🎾 Tennis • 📅 Pre-match
🆚 Emerson Jones vs Norov
🏆 ATP Challenger Brownsburg - QF
2025/11/13 20:30
Emerson Jones-1.5 sets
@ 1.505
Cote minimale recommandee: 1.45"""
    parsed = parse_bet_message(tip, _cfg())
    assert parsed is not None
    assert parsed["handicap"] == -1.5


def test_overflowing_odds_is_a_structured_refusal():
    """F17: an infinite odds value is a refusal with a reason, not a raise."""
    skip: dict = {}
    parsed = parse_bet_message(OVERFLOW_ODDS_TIP, _cfg(), skip_detail=skip)
    assert parsed is None
    assert skip.get("skip_reason") == "UNPARSEABLE_NUMBER"
    assert skip.get("site")


def test_overflowing_stake_is_a_structured_refusal():
    """F17: an infinite stake value is a refusal with a reason, not a raise."""
    skip: dict = {}
    parsed = parse_bet_message(OVERFLOW_STAKE_TIP, _cfg(), skip_detail=skip)
    assert parsed is None
    assert skip.get("skip_reason") == "UNPARSEABLE_NUMBER"
