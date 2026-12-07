"""Bet-history aggregation and formatting for /bethistory.

History dates are interpreted in ``history_timezone`` (default UTC). The
AsianOdds platform's ``StartsOn`` display and the per-day history summaries were
verified to align with UTC, but the zone remains configurable for other
accounts.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.9+ ships zoneinfo
    ZoneInfo = None  # type: ignore

from .api import parse_history_statement
from .export import export_rows_to_excel

MAX_HISTORY_DAYS = 30
DEFAULT_HISTORY_TIMEZONE = "UTC"
CACHE_TTL_SECONDS = 60.0
TELEGRAM_CHUNK_LIMIT = 3500

SUMMARY_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_CACHE_LOCK = asyncio.Lock()

_STATUS_FILTERS = {"running", "pending", "rejected", "settled"}
# GetBets rows that are placed but not yet running/settled. Kept separate from
# the day summaries because those only report settled/rejected history.
_PENDING_STATUSES = {"pending", "sending", "processing", "queued"}

BET_EXPORT_COLUMNS = [
    "Date",
    "Status",
    "Home",
    "Away",
    "BetType",
    "Bookie",
    "Stake",
    "Odds",
    "Pnl",
    "WinLoss",
    "Message",
    "PlacementRef",
    "InternalRef",
    "DuplicateRef",
    "League",
    "Placed",
]

STATEMENT_EXPORT_COLUMNS = [
    "Date",
    "Remark",
    "Turnover",
    "WinLoss",
    "Commission",
    "Balance",
]


def history_timezone(cfg: Optional[Dict[str, Any]]) -> Any:
    name = str((cfg or {}).get("history_timezone") or DEFAULT_HISTORY_TIMEZONE).strip()
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_HISTORY_TIMEZONE)


def history_today(cfg: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> date:
    tz = history_timezone(cfg)
    current = now or datetime.now(tz) if tz is not None else (now or datetime.now())
    if tz is not None:
        current = current.astimezone(tz)
    return current.date()


def _parse_date_token(token: str) -> Optional[date]:
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(token).strip(), fmt).date()
        except ValueError:
            continue
    return None


def looks_like_date_or_days(token: str) -> bool:
    text = str(token or "").strip().lower()
    if text in ("today", "yesterday"):
        return True
    if re.fullmatch(r"\d{1,2}d?", text):
        return True
    return _parse_date_token(text) is not None


def parse_history_range(
    args: List[str],
    cfg: Optional[Dict[str, Any]],
    *,
    max_days: int = MAX_HISTORY_DAYS,
    default_days: int = 0,
    now: Optional[datetime] = None,
) -> Tuple[Optional[date], Optional[date], Optional[str]]:
    """Parse today/yesterday/Nd/date-date args into an inclusive date range."""
    today = history_today(cfg, now=now)
    tokens = [str(a).strip() for a in args if str(a).strip()]

    if not tokens:
        to_date = today
        from_date = today - timedelta(days=max(0, default_days))
    elif len(tokens) == 1:
        token = tokens[0].lower()
        if token == "today":
            from_date = to_date = today
        elif token == "yesterday":
            from_date = to_date = today - timedelta(days=1)
        elif re.fullmatch(r"\d{1,2}d", token):
            days = int(token[:-1])
            if days < 1 or days > max_days:
                return None, None, f"Days must be between 1 and {max_days}."
            to_date = today
            from_date = today - timedelta(days=days - 1)
        else:
            single = _parse_date_token(tokens[0])
            if single is None:
                return None, None, (
                    "Use today, yesterday, Nd, or two dates "
                    "(MM/DD/YYYY or YYYY-MM-DD)."
                )
            from_date = to_date = single
    elif len(tokens) == 2:
        from_date = _parse_date_token(tokens[0])
        to_date = _parse_date_token(tokens[1])
        if from_date is None or to_date is None:
            return None, None, "Dates must be MM/DD/YYYY or YYYY-MM-DD."
    else:
        return None, None, (
            "Use today, yesterday, Nd, or two dates "
            "(MM/DD/YYYY or YYYY-MM-DD)."
        )

    if from_date > to_date:
        return None, None, "From-date must be on or before to-date."
    if to_date > today:
        return None, None, "To-date cannot be in the future."
    if (to_date - from_date).days + 1 > max_days:
        return None, None, f"Date range cannot exceed {max_days} days."
    return from_date, to_date, None


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    text = str(value).strip().replace(",", "")
    text = re.sub(r"[^0-9eE+\-.]", "", text)
    if text in ("", "+", "-", ".", "+.", "-."):
        return default
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def _ticket_date(value: Any, tz: Any) -> str:
    try:
        ts = float(value)
        if ts > 1_000_000_000_000:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz) if tz is not None else datetime.fromtimestamp(ts)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _bet_type_label(value: Any) -> str:
    text = str(value or "").strip()
    if text == "X":
        return "Draw"
    if text == "1":
        return "Home"
    if text == "2":
        return "Away"
    return text or "?"


def _summary_kind(row: Dict[str, Any]) -> str:
    code = str(row.get("Status") or "").strip()
    if code == "2":
        return "settled"
    if code == "8":
        return "rejected"
    return "unknown"


def _status_label(kind: str, pnl: float, code: str) -> str:
    if kind == "settled":
        if pnl > 0:
            return "Won"
        if pnl < 0:
            return "Lost"
        return "Settled"
    if kind == "rejected":
        return "Rejected"
    return f"Unknown ({code or '?'})"


def _row_from_summary(row: Dict[str, Any], day: date, tz: Any) -> Dict[str, Any]:
    code = str(row.get("Status") or "").strip()
    kind = _summary_kind(row)
    pnl = _as_float(row.get("Pnl"))
    return {
        "Date": day,
        "Kind": kind,
        "Status": _status_label(kind, pnl, code),
        "Code": code,
        "Home": str(row.get("HomeName") or "?").strip(),
        "Away": str(row.get("AwayName") or "?").strip(),
        "BetType": _bet_type_label(row.get("BetType")),
        "Bookie": str(row.get("Bookie") or "?").strip(),
        "Stake": _as_float(row.get("Stake")),
        "Odds": _as_float(row.get("Odds")),
        "Pnl": pnl,
        "WinLoss": pnl,
        "Message": str(row.get("BetPlacementMessage") or "").strip(),
        "PlacementRef": str(row.get("BetPlacementReference") or "").strip(),
        "InternalRef": str(row.get("InternalReferenceNumber") or "").strip(),
        "League": str(row.get("LeagueName") or "").strip(),
        "Placed": _ticket_date(row.get("TicketDate"), tz),
    }


def _row_from_current(
    row: Dict[str, Any], tz: Any, *, kind: str, status: str
) -> Dict[str, Any]:
    return {
        "Date": None,
        "Kind": kind,
        "Status": status,
        "Code": "",
        "Home": str(row.get("HomeName") or "?").strip(),
        "Away": str(row.get("AwayName") or "?").strip(),
        "BetType": _bet_type_label(row.get("BetType")),
        "Bookie": str(row.get("Bookie") or "?").strip(),
        "Stake": _as_float(row.get("Stake")),
        "Odds": _as_float(row.get("Odds")),
        "Pnl": 0.0,
        "WinLoss": 0.0,
        "Message": str(row.get("BetPlacementMessage") or "").strip(),
        "PlacementRef": str(row.get("BetPlacementReference") or "").strip(),
        "InternalRef": str(row.get("InternalReferenceNumber") or "").strip(),
        "League": str(row.get("LeagueName") or "").strip(),
        "Placed": _ticket_date(row.get("TicketDate"), tz),
    }


def _row_from_running(row: Dict[str, Any], tz: Any) -> Dict[str, Any]:
    return _row_from_current(row, tz, kind="running", status="Running")


def _row_from_pending(row: Dict[str, Any], tz: Any) -> Dict[str, Any]:
    return _row_from_current(row, tz, kind="pending", status="Pending")


def normalize_bet_history(
    result: Dict[str, Any],
    cfg: Optional[Dict[str, Any]],
    *,
    status_filter: str = "all",
) -> List[Dict[str, Any]]:
    tz = history_timezone(cfg)
    rows: List[Dict[str, Any]] = []
    for row in result.get("running") or []:
        rows.append(_row_from_running(row, tz))
    for row in result.get("pending") or []:
        rows.append(_row_from_pending(row, tz))
    for day, summary_rows in (result.get("summaries") or {}).items():
        for row in summary_rows or []:
            rows.append(_row_from_summary(row, day, tz))

    ref_counts = Counter(r["PlacementRef"] for r in rows if r["PlacementRef"])
    for row in rows:
        row["DuplicateRef"] = bool(
            row["PlacementRef"] and ref_counts[row["PlacementRef"]] > 1
        )

    if status_filter in _STATUS_FILTERS:
        rows = [r for r in rows if r["Kind"] == status_filter]
    return rows


def history_totals(
    rows: List[Dict[str, Any]], result: Dict[str, Any]
) -> Dict[str, Any]:
    settled = [r for r in rows if r["Kind"] == "settled"]
    rejected = [r for r in rows if r["Kind"] == "rejected"]
    running = [r for r in rows if r["Kind"] == "running"]
    pending = [r for r in rows if r["Kind"] == "pending"]
    unknown = [r for r in rows if r["Kind"] == "unknown"]

    per_day: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {"pnl": 0.0, "settled": 0, "rejected": 0, "unknown": 0}
    )
    for row in rows:
        day = row.get("Date")
        if day is None:
            continue
        key = day.isoformat()
        per_day[key]["settled"] += 1 if row["Kind"] == "settled" else 0
        per_day[key]["rejected"] += 1 if row["Kind"] == "rejected" else 0
        per_day[key]["unknown"] += 1 if row["Kind"] == "unknown" else 0
        if row["Kind"] == "settled":
            per_day[key]["pnl"] += row["Pnl"]

    balance = result.get("balance") or {}
    return {
        "settled_pnl": sum(r["Pnl"] for r in settled),
        "running_exposure": sum(r["Stake"] for r in running),
        "pending_exposure": sum(r["Stake"] for r in pending),
        "settled_count": len(settled),
        "rejected_count": len(rejected),
        "running_count": len(running),
        "pending_count": len(pending),
        "unknown_count": len(unknown),
        "per_day": dict(per_day),
        "credit": balance.get("credit"),
        "outstanding": balance.get("outstanding"),
    }


def _date_label(day: date) -> str:
    return day.strftime("%d %b %Y")


def _range_label(from_date: date, to_date: date) -> str:
    if from_date == to_date:
        return _date_label(from_date)
    return f"{_date_label(from_date)} → {_date_label(to_date)}"


def _short_ref(row: Dict[str, Any]) -> str:
    internal = str(row.get("InternalRef") or "").strip()
    if internal:
        return internal
    ref = str(row.get("PlacementRef") or "").strip()
    return ref[-8:] if ref else ""


def _row_line(index: int, row: Dict[str, Any]) -> str:
    parts = [
        f"{index}. {row['Home']} vs {row['Away']} — "
        f"{row['Bookie']} {row['BetType']} €{row['Stake']:g} @ {row['Odds']:g} — {row['Status']}"
    ]
    if row["Kind"] == "settled" and row["Pnl"]:
        parts.append(f"€{row['Pnl']:+.2f}")
    if row["Kind"] == "rejected" and row["Message"]:
        message = row["Message"]
        if len(message) > 120:
            message = message[:117] + "…"
        parts.append(f"“{message}”")
    short = _short_ref(row)
    if short:
        parts.append(f"[Ticket {short}]")
    if row.get("DuplicateRef"):
        parts.append("[dup ref]")
    return " ".join(parts)


def _chunk_lines(lines: List[str], limit: int = TELEGRAM_CHUNK_LIMIT) -> List[str]:
    chunks: List[str] = []
    current: List[str] = []
    size = 0
    for line in lines:
        text = str(line)
        if len(text) > limit:
            text = text[: limit - 1] + "…"
        if current and size + len(text) + 1 > limit:
            chunks.append("\n".join(current))
            current = []
            size = 0
        current.append(text)
        size += len(text) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks or [""]


def format_bet_history(
    rows: List[Dict[str, Any]],
    result: Dict[str, Any],
    *,
    from_date: date,
    to_date: date,
    status_filter: str,
    cfg: Optional[Dict[str, Any]],
) -> List[str]:
    tz = history_timezone(cfg)
    tz_name = getattr(tz, "key", None) or str(tz or DEFAULT_HISTORY_TIMEZONE)
    totals = history_totals(rows, result)
    lines = [f"📒 Bet history — {_range_label(from_date, to_date)} ({tz_name})"]
    if totals.get("credit") is not None:
        lines.append(
            f"💰 Credit €{float(totals['credit']):.2f} | "
            f"Outstanding €{float(totals.get('outstanding') or 0):.2f} | "
            f"Settled P&L €{totals['settled_pnl']:+.2f}"
        )
    else:
        lines.append(f"📈 Settled P&L €{totals['settled_pnl']:+.2f}")
    if status_filter != "all":
        lines.append(f"🔎 Filter: {status_filter}")

    errors = result.get("errors") or {}
    if errors:
        lines.append("⚠️ Unavailable dates: " + ", ".join(sorted(errors.keys())))
    if result.get("running_error"):
        lines.append("⚠️ Could not read current bets; settled rows only.")

    running = [r for r in rows if r["Kind"] == "running"]
    if running:
        lines.append("\n🟢 Running (current)")
        for index, row in enumerate(running, 1):
            lines.append(_row_line(index, row))

    pending = [r for r in rows if r["Kind"] == "pending"]
    if pending:
        pending_total = sum(r["Stake"] for r in pending)
        lines.append(f"\n⏳ Pending (current) — €{pending_total:.2f}")
        for index, row in enumerate(pending, 1):
            lines.append(_row_line(index, row))

    days = sorted(
        {r["Date"] for r in rows if r["Date"] is not None},
        reverse=True,
    )
    if not days and not running and not pending:
        lines.append("\nNo bets found for this range.")
        return _chunk_lines(lines)

    for day in days:
        day_rows = [r for r in rows if r["Date"] == day]
        if not day_rows:
            continue
        lines.append(f"\n📅 {_date_label(day)}")
        for index, row in enumerate(day_rows, 1):
            lines.append(_row_line(index, row))
        day_pnl = sum(r["Pnl"] for r in day_rows if r["Kind"] == "settled")
        if day_rows and any(r["Kind"] == "settled" for r in day_rows):
            lines.append(f"   Daily settled P&L: €{day_pnl:+.2f}")

    return _chunk_lines(lines)


def bet_export_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "Date": row["Date"].isoformat() if row["Date"] else "current",
                "Status": row["Status"],
                "Home": row["Home"],
                "Away": row["Away"],
                "BetType": row["BetType"],
                "Bookie": row["Bookie"],
                "Stake": row["Stake"],
                "Odds": row["Odds"],
                "Pnl": row["Pnl"],
                "WinLoss": row["WinLoss"],
                "Message": row["Message"],
                "PlacementRef": row["PlacementRef"],
                "InternalRef": row["InternalRef"],
                "DuplicateRef": "yes" if row.get("DuplicateRef") else "",
                "League": row["League"],
                "Placed": row["Placed"],
            }
        )
    return out


def export_bet_history_excel(rows: List[Dict[str, Any]], path: str) -> str:
    return export_rows_to_excel(
        bet_export_rows(rows),
        path,
        columns=BET_EXPORT_COLUMNS,
        sheet_title="Bet History",
    )


def export_bet_history_json(
    rows: List[Dict[str, Any]],
    path: str,
    *,
    meta: Dict[str, Any],
) -> str:
    payload = {"meta": meta, "rows": bet_export_rows(rows)}
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    return path


async def fetch_day_summary(
    client_api: Any, day: date
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    key = day.isoformat()
    async with _CACHE_LOCK:
        cached = SUMMARY_CACHE.get(key)
        if cached and (time.monotonic() - cached[0]) < CACHE_TTL_SECONDS:
            return list(cached[1]), None
        try:
            payload = await asyncio.to_thread(
                client_api.get_bet_history_summary,
                date=day.strftime("%m/%d/%Y"),
            )
        except Exception as exc:
            return [], f"{type(exc).__name__}: {exc}"
        result = payload.get("Result") or {}
        rows = result.get("BetSummaries") or []
        if not isinstance(rows, list):
            rows = []
        SUMMARY_CACHE[key] = (time.monotonic(), list(rows))
        return list(rows), None


async def fetch_bet_history(
    client_api: Any,
    cfg: Optional[Dict[str, Any]],
    from_date: date,
    to_date: date,
    *,
    include_summaries: bool = True,
) -> Dict[str, Any]:
    running: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    running_error: Optional[str] = None
    try:
        payload = await asyncio.to_thread(client_api.get_bets)
        parsed = client_api.parse_running_bets(payload)
        for row in parsed:
            status = str(row.get("Status") or "").strip().lower()
            if status == "running":
                running.append(row)
            elif status in _PENDING_STATUSES:
                pending.append(row)
    except Exception as exc:
        running_error = f"{type(exc).__name__}: {exc}"

    summaries: Dict[date, List[Dict[str, Any]]] = {}
    errors: Dict[str, str] = {}
    if include_summaries:
        day = from_date
        while day <= to_date:
            rows, error = await fetch_day_summary(client_api, day)
            summaries[day] = rows
            if error:
                errors[day.isoformat()] = error
            day += timedelta(days=1)

    balance: Dict[str, float] = {}
    try:
        bal = await asyncio.to_thread(client_api.get_balance)
        data = bal.get("Result") or bal.get("Data") or bal
        balance = {
            "credit": _as_float(data.get("Credit")),
            "outstanding": _as_float(data.get("Outstanding")),
        }
    except Exception:
        balance = {}

    return {
        "running": running,
        "pending": pending,
        "summaries": summaries,
        "errors": errors,
        "running_error": running_error,
        "balance": balance,
    }


async def fetch_statement(
    client_api: Any,
    cfg: Optional[Dict[str, Any]],
    from_date: date,
    to_date: date,
    *,
    bookies: Optional[str] = None,
) -> Dict[str, Any]:
    data = await asyncio.to_thread(
        client_api.get_history_statement,
        from_date=from_date.strftime("%m/%d/%Y"),
        to_date=to_date.strftime("%m/%d/%Y"),
        bookies=bookies or "ALL",
    )
    return parse_history_statement(data)


def format_statement(
    parsed: Dict[str, Any],
    *,
    from_date: date,
    to_date: date,
    bookies: str,
    cfg: Optional[Dict[str, Any]],
) -> List[str]:
    tz = history_timezone(cfg)
    tz_name = getattr(tz, "key", None) or str(tz or DEFAULT_HISTORY_TIMEZONE)
    lines = [
        "📒 Account statement (transactions)",
        f"📅 {_range_label(from_date, to_date)} ({tz_name})",
        f"🏦 Bookies: {bookies}",
        "",
        f"💰 Statement turnover: {parsed.get('total_turnover', 0):.2f}",
        f"📈 Statement win/loss (includes transactions): {parsed.get('total_win_loss', 0):+.2f}",
        f"💵 Statement commission: {parsed.get('total_commission', 0):.2f}",
    ]
    items = parsed.get("items") or []
    if not items:
        lines.append("\nNo transaction rows returned for this range.")
        return _chunk_lines(lines)
    lines.append(f"\nTransaction rows ({len(items)}):")
    for index, row in enumerate(items, 1):
        day = row.get("date_day") or "?"
        dow = row.get("date_day_name") or ""
        remark = row.get("remark") or ""
        lines.append(
            f"{index}. {day}{f' ({dow})' if dow else ''} — {remark}\n"
            f"   Turnover {row.get('turnover', 0):.2f} | "
            f"W/L {row.get('win_loss', 0):+.2f} | "
            f"Commission {row.get('commission', 0):.2f} | "
            f"Balance {row.get('balance', 0):.2f}"
        )
    return _chunk_lines(lines)


def statement_export_rows(parsed: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for row in parsed.get("items") or []:
        rows.append(
            {
                "Date": row.get("date_day") or "",
                "Remark": row.get("remark") or "",
                "Turnover": row.get("turnover", 0),
                "WinLoss": row.get("win_loss", 0),
                "Commission": row.get("commission", 0),
                "Balance": row.get("balance", 0),
            }
        )
    return rows


def export_statement_excel(parsed: Dict[str, Any], path: str) -> str:
    return export_rows_to_excel(
        statement_export_rows(parsed),
        path,
        columns=STATEMENT_EXPORT_COLUMNS,
        sheet_title="Account Statement",
    )


def export_statement_json(
    parsed: Dict[str, Any],
    path: str,
    *,
    meta: Dict[str, Any],
) -> str:
    payload = {
        "meta": meta,
        "totals": {
            "turnover": parsed.get("total_turnover", 0),
            "win_loss": parsed.get("total_win_loss", 0),
            "commission": parsed.get("total_commission", 0),
        },
        "rows": statement_export_rows(parsed),
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    return path
