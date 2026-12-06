"""Phase 6 §7.2 (F18 / F52) — the parser must never narrate to stdout.

F18 and F52 are the same defect: on every successful parse, ``parser.py``
``print()``-ed the full bet dict (eighteen fields, including the stake) straight
to stdout. Under a service manager that merges stdout into a bounded/rotating
log this both grows unbounded and loses the one record of the parse decision
needed to reconstruct an incident.

The fix routes that dump through the module logger at DEBUG, and routes the
three "ignored bet" prints through the same logger at WARNING. These tests pin
the contract:

  * nothing reaches stdout on the success path,
  * exactly one DEBUG record carries the parsed bet,
  * the stake never appears at INFO or above,
  * ``parser.py`` contains no ``print()`` call at all (durable AST guard).

Run: python -m pytest tests/test_no_stdout.py -q
or:  python tests/test_no_stdout.py
"""
from __future__ import annotations
import copy

import ast
import contextlib
import io
import logging
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.parser import parse_bet_message

# Exact Bet2Invest / OfficialPlay forward format (a known-good success path).
SUCCESS_TIP = """➡️ 🎯 New tip from OfficialPlay

🎾 Tennis • 📅 Pre-match
🆚 Shuai Zhang vs Kayla Day
🏆 WTA Cincinnati - R1
🕒 Sat, Aug 15, 02:00 PM

🎯 ML Match : Kayla Day @ 1.91 (1 U)"""


def _cfg() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}
    return cfg


def _parse_capturing_stdout():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        parsed = parse_bet_message(SUCCESS_TIP, _cfg())
    return parsed, buf.getvalue()


class TestParserWritesNothingToStdout(unittest.TestCase):
    def test_parser_writes_nothing_to_stdout(self):
        """F18, F52: a successful parse must not write to stdout."""
        parsed, out = _parse_capturing_stdout()
        self.assertIsNotNone(parsed, "the fixture tip must parse")
        self.assertEqual(
            out, "", "the parser narrated to stdout on the success path"
        )

    def test_parser_emits_debug_log(self):
        """F18/F52: the parsed bet is preserved as exactly one DEBUG record."""
        with self.assertLogs("telegram_bot.parser", level="DEBUG") as cm:
            parsed = parse_bet_message(SUCCESS_TIP, _cfg())
        self.assertIsNotNone(parsed)
        debugs = [r for r in cm.records if r.levelno == logging.DEBUG]
        self.assertEqual(
            len(debugs), 1, "expected exactly one DEBUG record for one parse"
        )
        message = debugs[0].getMessage()
        self.assertIn(parsed["uuid"], message)
        self.assertIn(parsed["selection"], message)

    def test_stake_not_logged_at_info(self):
        """F52: the stake amount must never be logged at INFO or above."""
        with self.assertLogs("telegram_bot.parser", level="DEBUG") as cm:
            parsed = parse_bet_message(SUCCESS_TIP, _cfg())
        self.assertIsNotNone(parsed)
        stake = str(parsed["stake"])
        loud = [
            r.getMessage()
            for r in cm.records
            if r.levelno >= logging.INFO and stake in r.getMessage()
        ]
        self.assertEqual(loud, [], "the stake leaked above DEBUG level")

    def test_parser_module_has_no_print_calls(self):
        """Durable AST guard: no ``print()`` call may reappear in parser.py."""
        path = os.path.join(
            os.path.dirname(__file__), os.pardir, "telegram_bot", "parser.py"
        )
        with open(path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        prints = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        ]
        self.assertEqual(
            prints, [], "parser.py must not call print() (F18/F52)"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
