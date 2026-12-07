from __future__ import annotations

import os
import re
from typing import Any, Dict, List

from .. import history
from .history_common import reply_chunks, send_export_file, temp_path

ACCOUNTSTATEMENT_COMMANDS = (
    "/accountstatement",
    "/historystatement",
    "/statement",
)
_OUTPUT_FORMATS = ("excel", "json")


def _timezone_name(cfg: Dict[str, Any]) -> str:
    tz = history.history_timezone(cfg)
    return getattr(tz, "key", None) or "UTC"


async def handle_accountstatement_command(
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

    bookies = None
    if args:
        candidate = args[-1]
        if (
            not history.looks_like_date_or_days(candidate)
            and re.fullmatch(r"[A-Za-z0-9_,]+", candidate)
            and candidate.lower() not in ("today", "yesterday")
        ):
            bookies = args.pop()

    from_date, to_date, error = history.parse_history_range(
        args,
        cfg,
        max_days=90,
        default_days=6,
    )
    if error:
        await event.reply(f"⚠️ {error}")
        return

    bookies = (bookies or client_api.default_bookies or "ALL").strip()
    range_label = history._range_label(from_date, to_date)
    status_msg = await event.reply(
        f"⏳ Fetching account statement {range_label}…"
    )
    try:
        parsed = await history.fetch_statement(
            client_api,
            cfg,
            from_date,
            to_date,
            bookies=bookies,
        )
        if output_format:
            suffix = ".xlsx" if output_format == "excel" else ".json"
            path = temp_path(suffix)
            try:
                if output_format == "excel":
                    history.export_statement_excel(parsed, path)
                else:
                    history.export_statement_json(
                        parsed,
                        path,
                        meta={
                            "from": from_date.isoformat(),
                            "to": to_date.isoformat(),
                            "bookies": bookies,
                            "timezone": _timezone_name(cfg),
                        },
                    )
                caption = (
                    "📊 Account statement export (transactions)\n"
                    f"Range: {range_label} ({_timezone_name(cfg)})\n"
                    f"Bookies: {bookies}\n"
                    f"Rows: {len(parsed.get('items') or [])}"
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
                        "✅ Account statement export ready."
                        if sent
                        else "⚠️ Export was not sent."
                    )
                except Exception:
                    pass
            return

        chunks = history.format_statement(
            parsed,
            from_date=from_date,
            to_date=to_date,
            bookies=bookies,
            cfg=cfg,
        )
        await reply_chunks(event, chunks, status_msg)
    except Exception as exc:
        if status_msg:
            try:
                await status_msg.edit(f"⚠️ Failed to fetch account statement: {exc}")
            except Exception:
                pass
        else:
            await event.reply(f"⚠️ Failed to fetch account statement: {exc}")
