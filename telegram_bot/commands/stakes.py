"""Stake and unit command handlers (F11 step 1: ``commands/`` by domain).

These five handlers were extracted verbatim from ``telegram_bot.py``'s
``handler``. They closed over ``event``, ``cfg`` and ``parts``; they now take
them as arguments. Guards, replies and ``save_config`` calls are unchanged, so
the move is behaviour-preserving. Pulling this no-money-path domain out of the
4,600-line module is the first, lowest-risk step of F11.
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..config import save_config

STAKE_COMMANDS = ("/stake", "/minstake", "/maxstake", "/minunit", "/maxunit")


async def handle_stake_commands(
    event: Any,
    cfg: Dict[str, Any],
    parts: List[str],
    cmd: str,
) -> None:
    """Apply one stake/unit command.

    The caller has already checked that ``cmd`` is in :data:`STAKE_COMMANDS` and
    that ``len(parts) > 1`` -- exactly the guards the inline ``elif`` branches
    carried. A bare ``/stake`` with no argument is therefore still not handled
    here; it falls through to the bet path, as before.
    """
    if cmd == "/stake":
        try:
            stake = float(parts[1])
            if stake < cfg["min_stake"]:
                await event.reply(f"⚠️ Minimum stake is {cfg['min_stake']} EUR.")
            elif "max_stake" in cfg and stake > cfg["max_stake"]:
                await event.reply(f"⚠️ Maximum stake is {cfg['max_stake']} EUR.")
            else:
                cfg["base_stake"] = stake
                save_config(cfg)
                await event.reply(f"✅ Base stake updated to €{stake}")
        except ValueError:
            await event.reply("⚠️ Invalid stake amount.")
        return

    elif cmd == "/minstake":
        try:
            min_stake = float(parts[1])
            if "max_stake" in cfg and min_stake > cfg["max_stake"]:
                await event.reply("⚠️ Minimum stake cannot be higher than maximum stake.")
            else:
                cfg["min_stake"] = min_stake
                save_config(cfg)
                await event.reply(f"✅ Minimum stake updated to €{min_stake}")
        except ValueError:
            await event.reply("⚠️ Invalid number.")
        return

    elif cmd == "/maxstake":
        try:
            max_stake = float(parts[1])
            if "min_stake" in cfg and max_stake < cfg["min_stake"]:
                await event.reply("⚠️ Maximum stake cannot be lower than minimum stake.")
            else:
                cfg["max_stake"] = max_stake
                save_config(cfg)
                await event.reply(f"✅ Maximum stake updated to €{max_stake}")
        except ValueError:
            await event.reply("⚠️ Invalid number.")
        return

    elif cmd == "/minunit":
        try:
            min_unit = float(parts[1])
            if "max_unit" in cfg and min_unit > cfg["max_unit"]:
                await event.reply("⚠️ Minimum unit cannot be higher than maximum unit.")
            else:
                cfg["min_unit"] = min_unit
                save_config(cfg)
                await event.reply(f"✅ Minimum unit updated to {min_unit}")
        except ValueError:
            await event.reply("⚠️ Invalid number.")
        return

    elif cmd == "/maxunit":
        try:
            max_unit = float(parts[1])
            if "min_unit" in cfg and max_unit < cfg["min_unit"]:
                await event.reply("⚠️ Maximum unit cannot be lower than minimum unit.")
            else:
                cfg["max_unit"] = max_unit
                save_config(cfg)
                await event.reply(f"✅ Maximum unit updated to {max_unit}")
        except ValueError:
            await event.reply("⚠️ Invalid number.")
        return
