"""Phase 6 §7.2 (F8) — restart-only commands must say so.

The Telethon client's ``chats=`` list is fixed when it is registered and ``.env``
is read only at startup, so ``/setchannel``, ``/setforwarder``, ``/setlistener``,
``/catchup`` and ``/catchuplimit`` cannot take effect until the bot restarts.
The plan documents that (rather than hot-reloading): every success reply must
carry an explicit "requires restart" line, and ``/help`` must repeat it, so the
operator is never surprised that a change has not applied.

The reply text is produced deep inside one giant command handler, so the
assertion is structural: the shared notice constant must be referenced inside
each command's handler branch, and the help text must name the requirement.

Run: python -m pytest tests/test_commands.py -q
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.telegram_bot import (  # noqa: E402
    RESTART_REQUIRED_COMMANDS,
    RESTART_REQUIRED_NOTICE,
    get_help_text,
)

BOT_PATH = (
    Path(__file__).resolve().parent.parent / "telegram_bot" / "telegram_bot.py"
)


def _command_branches(tree: ast.Module, command: str) -> list[ast.If]:
    """Every ``if``/``elif`` branch whose condition tests ``cmd == command``.

    The condition may be wrapped in a ``BoolOp`` (``cmd == "/catchup" and ...``),
    so the comparisons are collected from the whole test expression.
    """
    found: list[ast.If] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        stack = [node.test]
        compares: list[ast.Compare] = []
        while stack:
            current = stack.pop()
            if isinstance(current, ast.BoolOp):
                stack.extend(current.values)
            elif isinstance(current, ast.Compare):
                compares.append(current)
        for compare in compares:
            if not (isinstance(compare.left, ast.Name) and compare.left.id == "cmd"):
                continue
            if len(compare.ops) != 1 or not isinstance(compare.ops[0], ast.Eq):
                continue
            right = compare.comparators[0]
            if isinstance(right, ast.Constant) and right.value == command:
                found.append(node)
    return found


def test_notice_is_explicit():
    lowered = RESTART_REQUIRED_NOTICE.lower()
    assert "restart" in lowered
    assert RESTART_REQUIRED_NOTICE.strip().endswith("Restart bot to apply changes.")
    assert RESTART_REQUIRED_COMMANDS, "the restart-required command set is empty"


def test_every_restart_command_appends_the_shared_notice():
    """The literal notice must not be re-typed per command (it already drifted:
    the emoji was corrupted in every copy)."""
    tree = ast.parse(BOT_PATH.read_text(encoding="utf-8"))
    for command in RESTART_REQUIRED_COMMANDS:
        branches = _command_branches(tree, command)
        assert branches, f"{command} has no handler branch in telegram_bot.py"
        uses_notice = any(
            isinstance(node, ast.Name) and node.id == "RESTART_REQUIRED_NOTICE"
            for branch in branches
            for node in ast.walk(branch)
        )
        assert uses_notice, (
            f"{command} does not append RESTART_REQUIRED_NOTICE to its reply; a "
            "restart-only command must tell the operator it needs a restart"
        )


def test_no_command_retypes_the_notice_literal():
    src = BOT_PATH.read_text(encoding="utf-8")
    # Exactly one occurrence of the text: the constant's own initialiser.
    assert src.count("Restart bot to apply changes.") == 1, (
        "the restart notice is duplicated in telegram_bot.py; use "
        "RESTART_REQUIRED_NOTICE so the copies cannot drift"
    )


def test_help_text_states_the_restart_requirement():
    help_text = get_help_text()
    assert "require a bot restart" in help_text.lower(), (
        "/help must tell the operator which commands need a restart"
    )
    for command in RESTART_REQUIRED_COMMANDS:
        assert command in help_text, f"{command} is missing from /help"
