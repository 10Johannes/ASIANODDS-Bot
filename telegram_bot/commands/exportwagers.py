from __future__ import annotations

import os
from typing import Any, Dict, List

from .. import history
from .history_common import send_export_file, temp_path

EXPORTWAGERS_COMMANDS = ("/exportwagers",)
_FILTERS = ("running", "settled", "all", "rejected")
_OUTPUT_FORMATS = ("excel", "json")


def _timezone_name(cfg: Dict[str, Any]) -> str:
    tz = history.history_timezone(cfg)
    return getattr(tz, "key", None) or "UTC"


async def handle_exportwagers_command(
    event: Any,
    cfg: Dict[str, Any],
    client_api: Any,
    client: Any,
    args: List[str],
) -> None:
    args = [str(a) for a in args]
    output_format = "excel"
    if args and args[-1].lower() in _OUTPUT_FORMATS:
        output_format = args.pop().lower()

    status_filter = "all"
    if args and args[-1].lower() in _FILTERS:
        status_filter = args.pop().lower()

    range_args: List[str]
    if not args:
        range_args = []
    elif len(args) == 1 and args[0].isdigit():
        range_args = [f"{args[0]}d"]
    else:
        range_args = args

    from_date, to_date, error = history.parse_history_range(
        range_args,
        cfg,
        max_days=history.MAX_HISTORY_DAYS,
        default_days=6,
    )
    if error:
        await event.reply(
            "⚠️ " + error + "\nUsage: /exportwagers [days|date date] "
            "[running|settled|all|rejected] [excel|json]"
        )
        return

    range_label = history._range_label(from_date, to_date)
    status_msg = await event.reply(
        f"⏳ Fetching {status_filter} wager history {range_label} "
        f"({output_format})…"
    )
    try:
        result = await history.fetch_bet_history(
            client_api,
            cfg,
            from_date,
            to_date,
            include_summaries=(status_filter != "running"),
        )
        rows = history.normalize_bet_history(
            result, cfg, status_filter=status_filter
        )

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
                "📊 Wager History Export\n"
                f"Range: {range_label} ({_timezone_name(cfg)})\n"
                f"Type: {status_filter}\n"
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
                    "✅ Wager history ready."
                    if sent
                    else "⚠️ Wager export was not sent."
                )
            except Exception:
                pass
    except Exception as exc:
        if status_msg:
            try:
                await status_msg.edit(f"⚠️ Failed to export wagers: {exc}")
            except Exception:
                pass
        else:
            await event.reply(f"⚠️ Failed to export wagers: {exc}")
