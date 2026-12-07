from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from openpyxl import Workbook

# Preferred column order; any extra fields returned by the API will be appended alphabetically.
DEFAULT_COLUMNS: List[str] = [
    "betId",
    "betStatus",
    "betType",
    "sportId",
    "sportName",
    "leagueId",
    "leagueName",
    "eventId",
    "eventStartTime",
    "team",
    "team1",
    "team2",
    "handicap",
    "price",
    "risk",
    "win",
    "placedDate",
    "updatedDate",
    "uniqueRequestId",
    "channel",
]

# The API has shipped the profit field under all three spellings. Totals that
# only look at ``winLoss`` silently dropped every row when a payload used the raw
# or normalized variant, so all three are equivalent inputs here.
_WINLOSS_KEYS = ("WinLoss", "win_loss", "winLoss")


def _extract_winloss(bet: Dict[str, Any]) -> Optional[float]:
    """Return the first present profit value as a float, or ``None`` if absent."""
    for key in _WINLOSS_KEYS:
        if key in bet:
            try:
                return float(bet[key])
            except (TypeError, ValueError, OverflowError):
                return 0.0
    return None


def _atomic_save_workbook(wb: Workbook, path: Path) -> None:
    """Save via a unique sibling temp file and ``os.replace``.

    ``wb.save(path)`` truncates the destination in place, so an interrupted
    export left a torn .xlsx where a previous good report used to be. Staging in
    the same directory keeps the replace atomic on both Windows and POSIX.
    """
    fd, tmp = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".xlsx", dir=str(path.parent)
    )
    os.close(fd)
    try:
        wb.save(tmp)
        with open(tmp, "r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _resolve_columns(bets: Iterable[Dict[str, Any]]) -> List[str]:
    """Build a stable list of columns covering both defaults and any dynamic fields."""
    columns = list(DEFAULT_COLUMNS)
    extras: List[str] = []
    for bet in bets:
        for key in bet.keys():
            if key not in columns and key not in extras:
                extras.append(key)
    extras.sort()
    columns.extend(extras)
    return columns


def _normalize_cell(value: Any) -> Any:
    """Flatten nested structures for spreadsheet display."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return value


def export_bets_to_excel(bets: List[Dict[str, Any]], file_path: str) -> str:
    """Create an Excel workbook from AsianOdds bet data and return the written path."""
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Wager History"

    if not bets:
        ws.append(["No bets returned for the requested period."])
    else:
        columns = _resolve_columns(bets)
        ws.append(columns)
        winloss_values: List[float] = []
        for bet in bets:
            row = []
            for column in columns:
                row.append(_normalize_cell(bet.get(column, "")))
            ws.append(row)
            value = _extract_winloss(bet)
            if value is not None:
                winloss_values.append(value)

        # Prefer the column that actually exists in the payload so the summary
        # sits next to the values it describes; ``winLoss`` remains the fallback
        # for the legacy/default shape.
        winloss_column = next((key for key in _WINLOSS_KEYS if key in columns), None)
        if winloss_column is not None and winloss_values:
            winloss_idx = columns.index(winloss_column)
            total_loss = sum(v for v in winloss_values if v < 0)
            total_win = sum(v for v in winloss_values if v > 0)
            total_sum = sum(winloss_values)

            ws.append([])
            for label, value in (
                ("Total Loss", total_loss),
                ("Total Win", total_win),
                ("Total Sum", total_sum),
            ):
                summary_row = [""] * len(columns)
                summary_row[0] = label
                summary_row[winloss_idx] = round(value, 2)
                ws.append(summary_row)

    _atomic_save_workbook(wb, path)
    return str(path)


def export_rows_to_excel(
    rows: List[Dict[str, Any]],
    file_path: str,
    *,
    columns: Optional[List[str]] = None,
    sheet_title: str = "History",
) -> str:
    """Export already-normalized rows (history/statement) with explicit columns."""
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = (sheet_title or "History")[:31]

    if not rows:
        ws.append(["No rows returned for the requested period."])
        _atomic_save_workbook(wb, path)
        return str(path)

    if columns is None:
        columns = []
        for row in rows:
            for key in row.keys():
                if key not in columns:
                    columns.append(key)

    ws.append(list(columns))
    winloss_values: List[float] = []
    for row in rows:
        ws.append([_normalize_cell(row.get(column, "")) for column in columns])
        if "WinLoss" in columns:
            value = _extract_winloss(row)
            if value is not None:
                winloss_values.append(value)

    if "WinLoss" in columns and winloss_values:
        idx = list(columns).index("WinLoss")
        ws.append([])
        for label, value in (
            ("Total Loss", sum(v for v in winloss_values if v < 0)),
            ("Total Win", sum(v for v in winloss_values if v > 0)),
            ("Total Sum", sum(winloss_values)),
        ):
            summary_row = [""] * len(columns)
            summary_row[0] = label
            summary_row[idx] = round(value, 2)
            ws.append(summary_row)

    _atomic_save_workbook(wb, path)
    return str(path)

