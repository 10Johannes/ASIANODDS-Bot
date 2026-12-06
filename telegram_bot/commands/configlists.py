"""Config-list command handlers (F11 step 1: ``commands/``).

``/channelstakelist``, ``/channelforwardlist`` and ``/tipsterlist`` were
extracted verbatim from ``telegram_bot.py``'s ``handler``. They read only
from ``cfg`` and reply; the move is behaviour-preserving.
"""
from __future__ import annotations

from typing import Any, Dict


async def handle_channelstakelist(event: Any, cfg: Dict[str, Any]) -> None:
    channel_settings = cfg.get("channel_settings") or {}
    if not isinstance(channel_settings, dict) or not channel_settings:
        await event.reply("ℹ️ No channel stake overrides configured.")
        return

    response = "🏷️ *Channel Stake Overrides:*\n\n"
    for ch_key, settings in channel_settings.items():
        if not isinstance(settings, dict):
            continue
        parts_out: list[str] = []
        if "base_stake" in settings:
            parts_out.append(f"base=€{settings.get('base_stake')}")
        if "min_stake" in settings:
            parts_out.append(f"min=€{settings.get('min_stake')}")
        if "max_stake" in settings:
            parts_out.append(f"max=€{settings.get('max_stake')}")
        if "min_unit" in settings:
            parts_out.append(f"minunit={settings.get('min_unit')}")
        if "max_unit" in settings:
            parts_out.append(f"maxunit={settings.get('max_unit')}")
        summary = ", ".join(parts_out) if parts_out else "(no stake fields set)"
        response += f"🔹 *{ch_key}*\n  {summary}\n\n"

    await event.reply(response, parse_mode="markdown")
    return


async def handle_channelforwardlist(event: Any, cfg: Dict[str, Any]) -> None:
    channel_forwarding = cfg.get("channel_forwarding") or {}
    if not isinstance(channel_forwarding, dict) or not channel_forwarding:
        await event.reply("ℹ️ No per-channel forwarding modes configured (default is bet-only).")
        return

    response = "📤 *Per-Channel Forwarding Modes:*\n\n"
    for ch_key, mode_val in channel_forwarding.items():
        from ..telegram_bot import _normalize_forward_mode

        mode = _normalize_forward_mode(mode_val if not isinstance(mode_val, dict) else mode_val.get("mode"))
        response += f"🔹 *{ch_key}* → `{mode}`\n"
    await event.reply(response, parse_mode="markdown")
    return


async def handle_tipsterlist(event: Any, cfg: Dict[str, Any]) -> None:
    tipster_settings = cfg.get("tipster_settings", {})
    if not tipster_settings:
        await event.reply("📋 No tipster-specific settings configured.")
        return

    response = "📋 *Configured Tipsters:*\n\n"
    for tipster, settings in tipster_settings.items():
        response += f"🔹 *{tipster}*\n"
        response += f"  Base Stake: €{settings.get('base_stake', 'N/A')}\n"
        response += f"  Min Stake: €{settings.get('min_stake', 'N/A')}\n"
        response += f"  Max Stake: €{settings.get('max_stake', 'N/A')}\n"
        response += f"  Min Unit: {settings.get('min_unit', 'N/A')}\n"
        response += f"  Max Unit: {settings.get('max_unit', 'N/A')}\n"
        response += (
            "  Raise to Bookie Min: "
            f"{settings.get('raise_to_bookie_minimum', False)}\n\n"
        )

    await event.reply(response, parse_mode="markdown")
    return


async def handle_config_list_command(event: Any, cfg: Dict[str, Any], cmd: str) -> None:
    if cmd == "/channelstakelist":
        await handle_channelstakelist(event, cfg)
        return
    elif cmd == "/channelforwardlist":
        await handle_channelforwardlist(event, cfg)
        return
    elif cmd == "/tipsterlist":
        await handle_tipsterlist(event, cfg)
        return


CONFIG_LIST_COMMANDS = ("/channelstakelist", "/channelforwardlist", "/tipsterlist")
