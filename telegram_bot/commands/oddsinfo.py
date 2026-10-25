"""Odds/config info command handlers (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

from typing import Any, Dict

import json

async def handle_bettype_command(event: Any, cfg: Dict[str, Any], parts: list) -> None:
    # Usage:
    #   /bettype prematch|live|both
    #   /bettype <tennis|soccer|football|basketball|rugby|rugbyunion> prematch|live|both|clear
    #   /bettype list
    if len(parts) <= 1:
        await event.reply(
            "âš ï¸ Use:\n"
            "- /bettype prematch | live | both\n"
            "- /bettype <tennis|soccer|football|basketball|rugby|rugbyunion> prematch | live | both | clear\n"
            "- /bettype list"
        )


async def handle_minglobalodds_command(event: Any, cfg: Dict[str, Any], parts: list) -> None:
    if len(parts) == 1:
        cur = float(cfg.get("global_min_odds", 1.15))
        await event.reply(
            f"ðŸ“Š Global minimum odds: {cur}\n"
            f"(Tips below this are ignored; API price must be â‰¥ max(this, tipster text min). "
            f"Send `/minglobalodds 1.20` to change, or `/minglobalodds 0` to disable.)"
        )


async def handle_channeloddslist_command(event: Any, cfg: Dict[str, Any], parts: list) -> None:
    channel_settings = cfg.get("channel_settings") or {}
    if not isinstance(channel_settings, dict) or not channel_settings:
        await event.reply("â„¹ï¸ No channel settings configured.")


async def handle_tipsteroddslist_command(event: Any, cfg: Dict[str, Any], parts: list) -> None:
    tipster_settings = cfg.get("tipster_settings", {})
    if not isinstance(tipster_settings, dict) or not tipster_settings:
        await event.reply("â„¹ï¸ No tipster settings configured.")


async def handle_odds_info_command(event: Any, cfg: Dict[str, Any], parts: list, cmd: str) -> None:
    if cmd == "/bettype":
        await handle_bettype_command(event, cfg, parts)
        return
    elif cmd == "/minglobalodds":
        await handle_minglobalodds_command(event, cfg, parts)
        return
    elif cmd == "/channeloddslist":
        await handle_channeloddslist_command(event, cfg, parts)
        return
    elif cmd == "/tipsteroddslist":
        await handle_tipsteroddslist_command(event, cfg, parts)
        return


ODDS_INFO_COMMANDS = ("/bettype", "/minglobalodds", "/channeloddslist", "/tipsteroddslist")
