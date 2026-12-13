"""Phase 6 §7.2 (F25) — structured logging, no stray prints, rotation.

After §7.2 the bot routes operational output through the standard ``logging``
module (levels, optional rotation) instead of bare ``print()``. These tests pin
the contract:

  * ``test_no_print_calls_remain``  -- durable AST guard over telegram_bot/*
  * ``test_exception_text_is_logged_not_printed`` -- betting raise paths log, not print
  * ``test_logs_go_to_telegram_sink_and_stdout``  -- log_message still reaches the sink
  * ``test_log_rotation_configured`` -- root logger gets a RotatingFileHandler

Run: python -m pytest tests/test_logging.py -q
"""
from __future__ import annotations

import asyncio
import ast
import logging
import os
from logging.handlers import RotatingFileHandler

import pytest

import telegram_bot.betting as betting_mod
import telegram_bot.logger as logger_mod

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
_SOURCE_DIR = os.path.join(_PROJECT_ROOT, "telegram_bot")


@pytest.fixture(autouse=True)
def _restore_logging():
    """Detach ``setup_logging`` handlers from root and the module logger.

    The rotating handler is shared between both, so a test that enables file
    logging must not leak a closed handler into the next test.
    """
    root = logging.getLogger()
    original_level = root.level
    yield
    for target in (root, logger_mod.logger):
        for handler in list(target.handlers):
            if getattr(handler, logger_mod._F25_HANDLER_FLAG, False):
                target.removeHandler(handler)
                handler.close()
    root.setLevel(original_level)


# F25: the AST scan whitelists exactly these files, each with a justification.
# A guard that cannot be enabled without being immediately weakened will not be
# run, so the whitelist is explicit and tiny.
_WHITELISTED_PRINT_FILES = {
    "env.py": (
        "CLI tool: printing to the terminal is its intended behaviour "
        "(env loader/validator under ``if __name__ == \"__main__\"``)."
    ),
    "logger.py": (
        "log_message deliberately mirrors every message to stdout (the console "
        "is a log destination in its own right, alongside the Telegram channel) "
        "and prints its own delivery failures."
    ),
    "config.py": (
        "documented supervisor-alert stdout: the [config] ALERT:/RECOVERED: "
        "lines are the operator channel for config-load failures that happen "
        "before logging is configured, and M23 counts them."
    ),
}


def _print_calls_in(source_path: str):
    with open(source_path, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=source_path)
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
    ]


def test_no_print_calls_remain():
    """F25: no ``print()`` may remain anywhere in telegram_bot/, except the
    three explicitly-justified files above."""
    offenders = {}
    for name in sorted(os.listdir(_SOURCE_DIR)):
        if not name.endswith(".py"):
            continue
        if name in _WHITELISTED_PRINT_FILES:
            continue
        calls = _print_calls_in(os.path.join(_SOURCE_DIR, name))
        if calls:
            offenders[name] = calls
    assert not offenders, (
        "print() must be removed from: "
        + ", ".join(f"{name} ({len(calls)} calls)" for name, calls in offenders.items())
    )


def test_exception_text_is_logged_not_printed(capsys, caplog):
    """F18/F25: an UnresolvedMarketError raise path logs the exception text via
    the logger (ERROR, so a traceback is available) instead of printing it."""
    bad_tip = {
        "market_type": "No Such Market",
        "sportId": 1,
        "home": "A",
        "away": "B",
        "selection": "A",
        "odds": 2.0,
        "stake": 5,
    }
    with caplog.at_level(logging.ERROR, logger="telegram_bot.betting"):
        with pytest.raises(betting_mod.UnresolvedMarketError):
            betting_mod.build_place_bet_payload(bad_tip)
    assert any(
        "market_type" in record.getMessage() for record in caplog.records
    ), "the raise path must log the exception text"
    assert capsys.readouterr().out == ""


def test_logs_go_to_telegram_sink_and_stdout(capsys):
    """F25: log_message still echoes to the console AND delivers to the
    configured Telegram sink."""
    received: list[str] = []

    async def sink(message: str) -> None:
        received.append(message)

    old_sink = logger_mod.async_log_sink
    old_delay = getattr(logger_mod, "_COALESCE_DELAY", None)

    async def _run() -> None:
        await logger_mod.log_message("hello log channel")
        await asyncio.sleep(0.2)

    try:
        logger_mod.async_log_sink = sink
        logger_mod._COALESCE_DELAY = 0.0
        asyncio.run(_run())
    finally:
        logger_mod.async_log_sink = old_sink
        if old_delay is not None:
            logger_mod._COALESCE_DELAY = old_delay

    assert "hello log channel" in capsys.readouterr().out
    assert "hello log channel" in received


def test_log_rotation_configured(tmp_path):
    """F25: setup_logging installs a RotatingFileHandler when log_to_file is
    enabled, and only a stream handler otherwise."""
    logfile = tmp_path / "bot2bet.log"
    root = logging.getLogger()
    original_level = root.level
    try:
        logger_mod.setup_logging(log_to_file=True, log_file=str(logfile))
        rotating = [
            h
            for h in root.handlers
            if isinstance(h, RotatingFileHandler) and h.baseFilename == str(logfile)
        ]
        assert len(rotating) == 1, "expected one rotating file handler"
        assert rotating[0].maxBytes > 0
        assert rotating[0].backupCount > 0

        logger_mod.setup_logging(log_to_file=False)
        rotating = [
            h
            for h in root.handlers
            if isinstance(h, RotatingFileHandler) and h.baseFilename == str(logfile)
        ]
        assert rotating == [], "file handler must be gone when log_to_file is off"
    finally:
        for h in list(root.handlers):
            if getattr(h, logger_mod._F25_HANDLER_FLAG, False):
                root.removeHandler(h)
                h.close()
        root.setLevel(original_level)


def test_log_message_reaches_rotating_file(tmp_path):
    """Enabling log_to_file must capture operational ``log_message`` output.

    Regression: ``telegram_bot.logger.logger`` sets ``propagate = False`` so its
    own console handler does not double-print through the root stream handler.
    A rotating file handler attached only to the root therefore never received
    ``log_message`` lines -- the file was created but stayed empty.
    """
    logfile = tmp_path / "bot2bet.log"
    logger_mod.setup_logging(log_to_file=True, log_file=str(logfile))

    asyncio.run(logger_mod.log_message("file-marker-12345"))

    for target in (logging.getLogger(), logger_mod.logger):
        for handler in target.handlers:
            handler.flush()

    assert logfile.exists(), "log_to_file must create the file"
    assert "file-marker-12345" in logfile.read_text(encoding="utf-8")
