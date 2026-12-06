from telegram_bot.config import load_config
from telegram_bot.env import configure_utf8_stdio
from telegram_bot.logger import setup_logging
from telegram_bot.telegram_bot import run

if __name__ == "__main__":
    configure_utf8_stdio()
    # F25 (plan section 7.2): route the bot's output through the logging module
    # (levels + optional rotation) before anything else runs. ``log_to_file``
    # and ``log_file`` come from the operator config and default to off.
    _cfg = load_config()
    setup_logging(_cfg.get("log_to_file", False), _cfg.get("log_file") or None)
    run()
