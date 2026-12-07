from __future__ import annotations

import os
from typing import Any, Dict, List

from .. import history
from .history_common import reply_chunks, send_export_file, temp_path

BETHISTORY_COMMANDS = ("/bethistory",)
BETHISTORY_ALIASES = {"/settledbets": ["30d", "settled"]}
_STATUS_FILTERS = ("running", "pending", "rejected", "settled")
_OUTPUT_FORMATS = ("excel", "json")


def _timezone_name(cfg: Dict[str, Any]) -> str:
    tz = history.history_timezone(cfg)
    return getattr(tz, "key", None) or "UTC"


async def handle_bethistory_command(
    event: Any,
    cfg: Dict[str, Any],
    client_api: Any,
    client: Any,
    args: List[str],
) -> None:
    args = [str(a) for a in args]
    output_format = None
    if args and args[0].lower() == "export":
        args.pop(0)
        if args and args[0].lower() in _OUTPUT_FORMATS:
            output_format = args.pop(0).lower()
        else:
            output_format = "excel"

    status_filter = "all"
    for index, token in enumerate(list(args)):
        if token.lower() in _STATUS_FILTERS:
            status_filter = args.pop(index).lower()
            break

    from_date, to_date, error = history.parse_history_range(
        args,
        cfg,
        max_days=history.MAX_HISTORY_DAYS,
        default_days=0,
    )
    if error:
        await event.reply(f"⚠️ {error}")
        return

    range_label = history._range_label(from_date, to_date)
    status_msg = await event.reply(f"⏳ Fetching bet history {range_label}…")
    try:
        result = await history.fetch_bet_history(
            client_api,
            cfg,
            from_date,
            to_date,
            include_summaries=(status_filter not in ("running", "pending")),
        )
        rows = history.normalize_bet_history(
            result, cfg, status_filter=status_filter
        )

        if output_format:
            suffix = ".xlsx" if output_format == "excel" else ".json"
            path = temp_path(suffix)
            try:
                if output_format == "excel":
                    history.export_bet_history_excel(rows, path)
                else:
                    history.export_bet_history_json(
                        rows,
                        path,
                        meta={
                            "from": from_date.isoformat(),
                            "to": to_date.isoformat(),
                            "filter": status_filter,
                            "timezone": _timezone_name(cfg),
                        },
                    )
                caption = (
                    "📊 Bet history export\n"
                    f"Range: {range_label} ({_timezone_name(cfg)})\n"
                    f"Filter: {status_filter}\n"
                    f"Rows: {len(rows)}"
                )
                sent = await send_export_file(event, client, path, caption)
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            if status_msg:
                try:
                    await status_msg.edit(
                        "✅ Bet history export ready." if sent else "⚠️ Export was not sent."
                    )
                except Exception:
                    pass
            return

        chunks = history.format_bet_history(
            rows,
            result,
            from_date=from_date,
            to_date=to_date,
            status_filter=status_filter,
            cfg=cfg,
        )
        await reply_chunks(event, chunks, status_msg)
    except Exception as exc:
        if status_msg:
            try:
                await status_msg.edit(f"⚠️ Failed to get bet history: {exc}")
            except Exception:
                pass
        else:
            await event.reply(f"⚠️ Failed to get bet history: {exc}")
