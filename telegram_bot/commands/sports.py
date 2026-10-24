"""``/sports`` command handler (F11 step 1: ``commands/`` by domain).

Extracted verbatim from ``telegram_bot.py``'s ``handler``. It used to close over
``event``, ``cfg`` and ``parts``; it now takes them as arguments. The toggles,
backwards-compatibility initialisation, replies and the single ``save_config``
call are unchanged.
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..config import save_config

SPORTS_COMMANDS = ("/sports",)


async def handle_sports_command(event: Any, cfg: Dict[str, Any], parts: List[str]) -> None:
    """Apply ``/sports <choice>``.

    The caller has already checked ``cmd == "/sports"`` and ``len(parts) > 1``,
    matching the inline guard; an unrecognised choice still replies with the
    usage line and changes nothing.
    """
    choice = parts[1].lower()
    # Initialize allow_soccer if not present (for backwards compatibility)
    if "allow_soccer" not in cfg:
        cfg["allow_soccer"] = cfg.get("allow_football", True)
    if "allow_rugby_union" not in cfg:
        cfg["allow_rugby_union"] = True
    
    if choice == "tennis":
        cfg["allow_tennis"] = True
        cfg["allow_soccer"] = False
        cfg["allow_football"] = False
        cfg["allow_basketball"] = False
        cfg["allow_rugby_union"] = False
    elif choice in ("soccer", "football"):
        cfg["allow_tennis"] = False
        cfg["allow_soccer"] = True
        cfg["allow_football"] = True  # keep in sync
        cfg["allow_basketball"] = False
        cfg["allow_rugby_union"] = False
    elif choice == "basketball":
        cfg["allow_tennis"] = False
        cfg["allow_soccer"] = False
        cfg["allow_football"] = False
        cfg["allow_basketball"] = True
        cfg["allow_rugby_union"] = False
    elif choice in ("rugby", "rugbyunion", "rugby_union"):
        cfg["allow_tennis"] = False
        cfg["allow_soccer"] = False
        cfg["allow_football"] = False
        cfg["allow_basketball"] = False
        cfg["allow_rugby_union"] = True
    elif choice == "both":
        # Backwards-compat: both = tennis + soccer/football
        cfg["allow_tennis"] = True
        cfg["allow_soccer"] = True
        cfg["allow_football"] = True
        cfg["allow_basketball"] = False
        cfg["allow_rugby_union"] = False
    elif choice == "all":
        cfg["allow_tennis"] = True
        cfg["allow_soccer"] = True
        cfg["allow_football"] = True
        cfg["allow_basketball"] = True
        cfg["allow_rugby_union"] = True
    else:
        await event.reply("âš ï¸ Use: /sports tennis | soccer | football | basketball | rugby | rugbyunion | both | all")
        return
    save_config(cfg)
    await event.reply(
        f"âœ… Sports updated: Tennis={cfg['allow_tennis']} Soccer={cfg['allow_soccer']} Football={cfg['allow_football']} Basketball={cfg['allow_basketball']} RugbyUnion={cfg.get('allow_rugby_union', True)}"
    )
    return
