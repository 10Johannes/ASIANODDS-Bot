from __future__ import annotations

import asyncio
import atexit
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from typing import Any, Optional

# Operational messages go through the logging module. A dedicated handler that
# resolves ``sys.stdout`` at emit time keeps the historical console copy (tests
# and service managers capture stdout) without a bare ``print`` call or a stale
# stream reference captured before pytest's capsys replaced it.
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.propagate = False  # setup_logging's root handler must not duplicate lines


class _StdoutHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = sys.stdout
            stream.write(self.format(record) + "\n")
            stream.flush()
        except Exception:
            self.handleError(record)


if not any(getattr(h, "_logger_stdout_handler", False) for h in logger.handlers):
    _handler = _StdoutHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    setattr(_handler, "_logger_stdout_handler", True)
    logger.addHandler(_handler)

# This will be set by the bot at runtime to avoid circular deps
async_log_sink = None

# F25 (plan section 7.2): how long identical messages coalesce before being
# delivered once with a repeat count. Module-level so a test can zero it.
_COALESCE_DELAY = 3.0

# A failed Telegram delivery must not silently erase the message. Retry a small
# number of times, then log the full text at ERROR so the loss is operator-visible.
_MAX_SEND_ATTEMPTS = 3

# Tasks spawned here are registered with the bot's task registry when it is
# importable (F5), and kept locally otherwise so shutdown can cancel them.
_FLUSH_TASKS: set[asyncio.Task] = set()

# Marks the handlers ``setup_logging`` installs, so re-configuring replaces them
# instead of stacking duplicates, and a test can remove exactly ours.
_F25_HANDLER_FLAG = "_f25_installed"

# Log rotation: 5 MB per file, three backups (bot2bet.log.1 ... .3).
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
DEFAULT_LOG_FILE = "bot2bet.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _clear_installed_handlers() -> None:
    """Remove and close every handler ``setup_logging`` installed.

    The rotating handler is attached to *both* the root logger (so other
    modules' records reach the file) and this module's ``logger`` (see
    ``setup_logging``). A single shared instance means it must be detached from
    both before closing, or a reload would leave a closed handler wired to a
    live logger.
    """
    closed: set[int] = set()
    for target in (logging.getLogger(), logger):
        for handler in list(target.handlers):
            if getattr(handler, _F25_HANDLER_FLAG, False):
                target.removeHandler(handler)
                if id(handler) not in closed:
                    closed.add(id(handler))
                    handler.close()


def setup_logging(
    log_to_file: bool = False, log_file: Optional[str] = None
) -> logging.Logger:
    """Configure the root logger for the bot (F25, plan section 7.2).

    Always installs one stream handler -- the console is already the collector
    the many ``print()`` calls this replaces wrote to. When ``log_to_file`` is
    on, a size-rotating file handler is added as well. Idempotent: re-calling
    replaces the handlers this function installed, so a config reload cannot
    stack duplicates.

    The rotating handler is attached to this module's ``logger`` too, not only
    to the root logger. ``logger`` sets ``propagate = False`` to keep its own
    console handler from double-printing through the root stream handler; that
    also means a file handler on the root alone never sees ``log_message``
    output. Without this second attachment enabling ``log_to_file`` produced an
    empty file while the channel/console kept working.
    """
    root = logging.getLogger()
    _clear_installed_handlers()

    formatter = logging.Formatter(LOG_FORMAT)

    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    setattr(stream, _F25_HANDLER_FLAG, True)
    root.addHandler(stream)

    if log_to_file:
        rotating = RotatingFileHandler(
            log_file or DEFAULT_LOG_FILE,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        rotating.setFormatter(formatter)
        setattr(rotating, _F25_HANDLER_FLAG, True)
        root.addHandler(rotating)
        # ``logger.propagate`` is False, so records logged through it (every
        # ``log_message`` line) never reach the root handler above. Attach the
        # same handler here so the file mirrors the operational log.
        logger.addHandler(rotating)

    # The pre-F25 ``print()`` chronicle was unconditionally visible; keep the
    # startup/balance/feed-mirror lines visible by defaulting the root logger to
    # INFO rather than the stdlib's WARNING.
    if root.level in (logging.NOTSET, logging.WARNING):
        root.setLevel(logging.INFO)
    return root

# In-memory coalescing buffer for identical messages to avoid flooding
# Keyed by the message text; entries hold count and first-seen time.
_pending: dict[str, dict[str, Any]] = {}


def format_bet_context(bet_info: Optional[dict[str, Any]]) -> str:
    """
    Best-effort context string to identify which bet a log line refers to.
    Example: "[ATP Sydney | Player A vs Player B]"
    """
    if not bet_info:
        return ""

    league = (bet_info.get("title") or bet_info.get("league") or bet_info.get("league_name") or "").strip()
    home = (bet_info.get("home") or "").strip()
    away = (bet_info.get("away") or "").strip()

    parts: list[str] = []
    if league:
        parts.append(league)
    if home or away:
        match = f"{home} vs {away}".strip()
        parts.append(match)

    if not parts:
        return ""

    return f"[{' | '.join(parts)}]"


def _render(entry: dict[str, Any]) -> str:
    message = str(entry.get("message", ""))
    count = int(entry.get("count", 1))
    if count <= 1:
        return message
    return f"{message}\n\n(Repeated {count} times)"


def _on_flush_done(task: asyncio.Task) -> None:
    _FLUSH_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception:  # pragma: no cover - defensive
        return
    if exc is not None:
        logger.error("Coalesced log flush task failed: %s", exc)


def _spawn_flush(coro: Any) -> Any:
    """Register a flush task with the bot registry when one is available.

    ``telegram_bot.py`` owns the F5 task registry but imports this module, so the
    import has to be late or it would be circular.
    """
    try:
        from . import telegram_bot as bot_mod

        spawn = getattr(bot_mod, "spawn_background", None)
        if callable(spawn):
            return spawn(coro)
    except Exception as exc:
        logger.debug("task registry unavailable for log flush: %s", exc)

    task = asyncio.create_task(coro)
    _FLUSH_TASKS.add(task)
    task.add_done_callback(_on_flush_done)
    return task


async def _deliver(entry: dict[str, Any], key: str, delay: float) -> None:
    await asyncio.sleep(delay)
    ent = _pending.pop(key, None)
    if not ent:
        return
    text = _render(ent)
    sink = async_log_sink
    if sink is None:
        logger.warning("No Telegram log sink; console copy only: %s", text)
        return
    try:
        await sink(text)
    except Exception as exc:
        attempts = int(ent.get("attempts", 0)) + 1
        logger.warning(
            "Failed to send coalesced log to Telegram (attempt %d): %s", attempts, exc
        )
        if attempts <= _MAX_SEND_ATTEMPTS:
            ent["attempts"] = attempts
            _pending[key] = ent
            # Keep the retry short; an operator waiting on an alert should not
            # wait the full coalescing window again.
            _spawn_flush(_deliver(key, key, min(delay, 0.5)))
        else:
            # Explicit at ERROR: never drop a pending operational message quietly.
            logger.error("Dropping unsent log message after %d attempts: %s", attempts, text)


def _send_now(entry: dict[str, Any]) -> bool:
    """Best-effort synchronous delivery (used when no event loop is running)."""
    text = _render(entry)
    if async_log_sink is None:
        logger.warning("No Telegram log sink; console copy only: %s", text)
        return True

    async def _send() -> None:
        await async_log_sink(text)

    try:
        asyncio.run(_send())
        return True
    except RuntimeError:
        # A loop is already running (or was closed underneath us); do not block
        # shutdown on it, but leave an unmistakable record of the unsent text.
        logger.error("Unsent log message (event loop unavailable): %s", text)
        return False
    except Exception as exc:
        logger.error("Failed to flush log message at shutdown: %s: %s", text, exc)
        return False


def flush_pending_logs() -> None:
    """Deliver any coalesced messages still pending, e.g. during shutdown."""
    for task in list(_FLUSH_TASKS):
        task.cancel()
    _FLUSH_TASKS.clear()
    if not _pending:
        return
    entries = list(_pending.items())
    _pending.clear()
    for _key, entry in entries:
        _send_now(entry)


atexit.register(flush_pending_logs)


async def log_message(message: str) -> None:
    """Log *message* and send it via the configured async sink.

    Identical messages sent repeatedly within a short window are coalesced
    and delivered once with a repeat count to avoid flooding the chat.
    Every operational line goes through the module logger first, so the console
    and log file see it even if Telegram is unavailable.
    """
    text = str(message)
    logger.info(text)
    if async_log_sink is None:
        return

    key = text.strip()
    if not key:
        try:
            await async_log_sink(text)
        except Exception as exc:
            logger.warning("Failed to send log to Telegram: %s", exc)
            _send_now({"message": text, "count": 1})
        return

    entry = _pending.get(key)
    if entry is None:
        _pending[key] = {
            "count": 1,
            "first_ts": time.time(),
            "message": text,
            "attempts": 0,
        }
        try:
            _spawn_flush(_deliver(key, key, _COALESCE_DELAY))
        except RuntimeError:
            # No running loop: send immediately rather than leaving the entry
            # queued forever.
            ent = _pending.pop(key, None)
            if ent is not None:
                _send_now(ent)
    else:
        # Increment count; the registered flush task will pick up the update.
        try:
            entry["count"] += 1
        except Exception:
            _pending[key] = {
                "count": 1,
                "first_ts": time.time(),
                "message": text,
                "attempts": 0,
            }
