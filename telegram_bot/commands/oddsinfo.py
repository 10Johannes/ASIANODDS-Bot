"""Odds/config info and bet-type command handlers.

These handlers own the argument forms for ``/bettype``, ``/minglobalodds``,
``/channeloddslist`` and ``/tipsteroddslist``. Earlier extractions only kept the
no-argument replies and left the real mutation logic unreachable in
``telegram_bot.py``; the commands silently did nothing when given arguments.
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..config import save_config


def _ensure_dict(cfg: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = cfg.get(key)
    if not isinstance(value, dict):
        value = {}
        cfg[key] = value
    return value


async def handle_bettype_command(event: Any, cfg: Dict[str, Any], parts: List[str]) -> None:
    """Global/per-sport bet-type preference."""
    usage = (
        "⚠️ Use:\n"
        "- /bettype prematch | live | both\n"
        "- /bettype <tennis|soccer|football|basketball|rugby|rugbyunion> "
        "prematch | live | both | clear\n"
        "- /bettype list"
    )
    if len(parts) <= 1:
        await event.reply(usage)
        return

    sub = parts[1].lower().strip()

    # Backwards compatibility with the legacy allow_pregame key.
    if "allow_pregame" in cfg and "allow_prematch" not in cfg:
        cfg["allow_prematch"] = cfg.pop("allow_pregame")
    if "allow_prematch" not in cfg:
        cfg["allow_prematch"] = True
    if "allow_live" not in cfg:
        cfg["allow_live"] = True
    bettypes = _ensure_dict(cfg, "bettype_by_sport")

    if sub == "list":
        lines = [
            f"🎯 Global bettype: Pre-match={cfg['allow_prematch']} Live={cfg['allow_live']}",
            "🎯 Per-sport overrides:",
        ]
        if bettypes:
            for key in sorted(bettypes):
                lines.append(f"- {key}: {bettypes.get(key)}")
        else:
            lines.append("- (none)")
        await event.reply("\n".join(lines))
        return

    if len(parts) == 2 and sub in {"prematch", "live", "both"}:
        if sub == "prematch":
            cfg["allow_prematch"], cfg["allow_live"] = True, False
        elif sub == "live":
            cfg["allow_prematch"], cfg["allow_live"] = False, True
        else:
            cfg["allow_prematch"], cfg["allow_live"] = True, True
        save_config(cfg)
        await event.reply(
            f"✅ Global bettype updated: Pre-match={cfg['allow_prematch']} "
            f"Live={cfg['allow_live']}"
        )
        return

    if len(parts) >= 3:
        sport_key = sub
        if sport_key == "football":
            sport_key = "soccer"
        if sport_key in {"rugby", "rugbyunion", "rugby_union"}:
            sport_key = "rugby_union"
        if sport_key not in {"tennis", "soccer", "basketball", "rugby_union"}:
            await event.reply(
                "⚠️ Unknown sport. Use: tennis | soccer | football | basketball | rugby | rugbyunion"
            )
            return

        choice = parts[2].lower().strip()
        if choice == "clear":
            bettypes.pop(sport_key, None)
            save_config(cfg)
            await event.reply(f"✅ Cleared per-sport bettype override for {sport_key}.")
            return
        if choice not in {"prematch", "live", "both"}:
            await event.reply("⚠️ Use: prematch | live | both | clear")
            return

        bettypes[sport_key] = choice
        save_config(cfg)
        await event.reply(f"✅ Per-sport bettype updated: {sport_key} = {choice}")
        return

    await event.reply(usage)


async def handle_minglobalodds_command(
    event: Any, cfg: Dict[str, Any], parts: List[str]
) -> None:
    """Show or set the global minimum odds floor."""
    if len(parts) == 1:
        current = float(cfg.get("global_min_odds", 1.15))
        await event.reply(
            f"📊 Global minimum odds: {current}\n"
            "(Tips below this are ignored; API price must be ≥ max(this, tipster text min). "
            "Send `/minglobalodds 1.20` to change, or `/minglobalodds 0` to disable.)"
        )
        return

    try:
        value = float(parts[1])
    except (TypeError, ValueError, OverflowError):
        await event.reply("⚠️ Invalid number. Example: /minglobalodds 1.15")
        return
    if value < 0:
        await event.reply("⚠️ Use a non-negative value, or 0 to disable the global floor.")
        return

    cfg["global_min_odds"] = value
    save_config(cfg)
    if value == 0:
        await event.reply("✅ Global minimum odds disabled (only tipster text mins apply).")
    else:
        await event.reply(f"✅ Global minimum odds set to {value}")


async def handle_channeloddslist_command(
    event: Any, cfg: Dict[str, Any], parts: List[str]
) -> None:
    """List per-channel odds tolerance overrides."""
    channel_settings = cfg.get("channel_settings") or {}
    if not isinstance(channel_settings, dict) or not channel_settings:
        await event.reply("ℹ️ No channel settings configured.")
        return

    rows: List[str] = []
    for key, settings in channel_settings.items():
        if isinstance(settings, dict) and "odds_tolerance" in settings:
            rows.append(f"🔹 *{key}* → {settings.get('odds_tolerance')}")

    if not rows:
        await event.reply("ℹ️ No per-channel odds tolerance overrides configured.")
        return

    await event.reply(
        "🎯 *Per-Channel Odds Tolerance Overrides:*\n\n" + "\n".join(rows),
        parse_mode="markdown",
    )


async def handle_tipsteroddslist_command(
    event: Any, cfg: Dict[str, Any], parts: List[str]
) -> None:
    """List tipster-specific odds tolerance overrides."""
    tipster_settings = cfg.get("tipster_settings") or {}
    if not isinstance(tipster_settings, dict) or not tipster_settings:
        await event.reply("ℹ️ No tipster settings configured.")
        return

    rows: List[str] = []
    for tipster, settings in tipster_settings.items():
        if isinstance(settings, dict) and "odds_tolerance" in settings:
            rows.append(f"🔹 *{tipster}* → {settings.get('odds_tolerance')}")

    if not rows:
        await event.reply("ℹ️ No tipster-specific odds tolerance overrides configured.")
        return

    await event.reply(
        "🎯 *Tipster Odds Tolerance Overrides:*\n\n" + "\n".join(rows),
        parse_mode="markdown",
    )


async def handle_odds_info_command(
    event: Any, cfg: Dict[str, Any], parts: List[str], cmd: str
) -> None:
    if cmd == "/bettype":
        await handle_bettype_command(event, cfg, parts)
    elif cmd == "/minglobalodds":
        await handle_minglobalodds_command(event, cfg, parts)
    elif cmd == "/channeloddslist":
        await handle_channeloddslist_command(event, cfg, parts)
    elif cmd == "/tipsteroddslist":
        await handle_tipsteroddslist_command(event, cfg, parts)


ODDS_INFO_COMMANDS = (
    "/bettype",
    "/minglobalodds",
    "/channeloddslist",
    "/tipsteroddslist",
)
