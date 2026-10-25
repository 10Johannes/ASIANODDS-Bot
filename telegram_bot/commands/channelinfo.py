"""Channel info command handler (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

from typing import Any

from ..env import load_env


async def handle_showchannels_command(event: Any) -> None:
    env_current = load_env()
    response = "ðŸ“¡ *Channel Configuration:*\n\n"
    response += f"ðŸ‘‚ *Listener Channel (TELEGRAM_CHANNEL):* {env_current.telegram.channel or '(not set)'}\n"
    forwarders_display = ", ".join(env_current.telegram.forwarder_channels) if env_current.telegram.forwarder_channels else "(not set)"
    response += f"ðŸ“¤ *Forwarder Channels:* {forwarders_display}\n"
    listeners_display = ", ".join(env_current.telegram.listener_channels) if env_current.telegram.listener_channels else "(not set)"
    response += f"ðŸ‘‚ *Additional Listener Channels:* {listeners_display}\n"
    response += f"ðŸ“ *Note:* TELEGRAM_CHANNEL is used for both listening to bets and sending log messages.\n"
    await event.reply(response, parse_mode="markdown")


SHOWCHANNELS_COMMANDS = ("/showchannels",)
