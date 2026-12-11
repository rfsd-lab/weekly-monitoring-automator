"""Sync each run's results into a persistent master .xlsx spreadsheet.

Unlike every other step in this pipeline, this one is stateful across runs:
each newsletter issue adds to (or fills gaps in) a single growing workbook
rather than producing a fresh, isolated output. That statefulness is exactly
why it needs its own conflict-handling rules, spelled out here rather than
left implicit:

- A company not yet in the spreadsheet is appended as a new row.
- A company already in the spreadsheet has its blank fields filled in from
  the new run, but fields that already have a value are only touched when
  the new value actually adds information.
- For the four monetary columns, "the same deal reported slightly
  differently" (rounding, currency-conversion differences between sources)
  is expected -- a difference under 10% is treated as noise and the
  original value is kept. 10% or more is treated as a genuine conflict:
  the original value is kept (never silently overwritten) and the conflict
  is reported so a human can check the two sources and fix the spreadsheet
  by hand.
- The same 10%-equivalent tolerance is applied to text fields via string
  similarity (exact numeric percentages don't apply to text, but the same
  "minor variation vs. genuine conflict" idea does).
- Investors are additive by nature (a later source naming an extra investor
  isn't a conflict, it's enrichment), so that column is merged as a union
  rather than going through the conflict check.

Column positions are always read from the FILE's own header row, never
assumed to match this module's COLUMNS list -- the schema has already
changed shape more than once (columns added, reordered), and re-syncing
into an existing file written under an older column order must not
silently misalign data. Any column in COLUMNS that the existing file
doesn't have yet is appended as a new column rather than requiring the
file to be recreated.
"""

from __future__ import annotations

import dataclasses
import difflib
import logging
from pathlib import Path
from typing import Any, Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from merger import FinalRow
from table_printer import COLUMNS

logger = logging.getLogger(__name__)

NUMERIC_CONFLICT_THRESHOLD = 0.10
TEXT_SIMILARITY_THRESHOLD = 0.90

_MONETARY_COLUMNS = {
    "Deal Size - Equity Component (€M)",
    "Deal Size - Secondary Component (€M)",
    "Deal Size - Debt Component (€M)",
    "Deal Size - Total (€M)",
}
_INVESTOR_COLUMNS = [f"Investor {i}" for i in range(1, 11)]
_MERGE_COLUMNS = [c for c in COLUMNS if c not in _INVESTOR_COLUMNS and c != "Company"]

_SHEET_TITLE = "Funding Deals"
_HEADER_FONT = Font(bold=True)


@dataclasses.dataclass
class FieldConflict:
    company: str
    field: str
    existing_value: Any
    new_value: Any


@dataclasses.dataclass
class SyncReport:
    path: Path
    added: int
    updated: int
    conflicts: list[FieldConflict]


def _normalize_company(name: str) -> str:
    return (name or "").strip().lower()


def _normalize_text(value: Any) -> str:
    return str(value).strip().lower() if value not in (None, "") else ""


def _values_close_numeric(existing: float, new: float) -> bool:
    if existing == 0 or new == 0:
        return existing == new
    return abs(new - existing) / abs(existing) < NUMERIC_CONFLICT_THRESHOLD


def _values_close_text(existing: Any, new: Any) -> bool:
    a, b = _normalize_text(existing), _normalize_text(new)
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= TEXT_SIMILARITY_THRESHOLD


def _style_header(sheet: Worksheet) -> None:
    for cell in sheet[1]:
        cell.font = _HEADER_FONT
    sheet.freeze_panes = "A2"


def _autofit_columns(sheet: Worksheet, col_idx_by_name: dict[str, int]) -> None:
    for header, col_idx in col_idx_by_name.items():
        letter = sheet.cell(row=1, column=col_idx).column_letter
        longest = max(
            [len(header)] + [len(str(sheet.cell(row=r, column=col_idx).value or "")) for r in range(2, sheet.max_row + 1)]
        )
        sheet.column_dimensions[letter].width = min(60, max(10, longest + 2))


def _load_or_create_sheet(path: Path) -> tuple[Any, Worksheet, dict[str, int], dict[str, int]]:
    """Returns (workbook, sheet, company -> row index, column name -> column index).

    The column mapping always comes from the file's *actual* header row, not
    from this module's COLUMNS list/order -- see module docstring.
    """
    if path.exists():
        wb = load_workbook(path)
        sheet = wb.active

        col_idx_by_name: dict[str, int] = {}
        for col_idx, cell in enumerate(sheet[1], start=1):
            if cell.value:
                col_idx_by_name[cell.value] = col_idx

        missing = [c for c in COLUMNS if c not in col_idx_by_name]
        if missing:
            # Deliberately NOT sheet.max_column: if cell *values* were cleared
            # (e.g. selecting all and deleting in Excel) without deleting the
            # actual rows/columns, the sheet's tracked dimensions can still
            # reflect the old extent, pushing new headers far to the right of
            # where any real data is. Base the next position on what we
            # actually just found instead.
            next_idx = max(col_idx_by_name.values(), default=0) + 1
            for name in missing:
                sheet.cell(row=1, column=next_idx).value = name
                col_idx_by_name[name] = next_idx
                next_idx += 1
            logger.info("Existing spreadsheet was missing column(s) %s -- added at column %d.",
                        missing, next_idx - len(missing))

        existing_by_company: dict[str, int] = {}
        company_col = col_idx_by_name["Company"]
        for row_idx in range(2, sheet.max_row + 1):
            company = sheet.cell(row=row_idx, column=company_col).value
            if company:
                existing_by_company[_normalize_company(company)] = row_idx
        return wb, sheet, existing_by_company, col_idx_by_name

    wb = Workbook()
    sheet = wb.active
    sheet.title = _SHEET_TITLE
    sheet.append(COLUMNS)
    _style_header(sheet)
    col_idx_by_name = {name: i + 1 for i, name in enumerate(COLUMNS)}
    return wb, sheet, {}, col_idx_by_name


def _merge_investors(sheet: Worksheet, row_idx: int, new_investors: list[str], col_idx_by_name: dict[str, int]) -> None:
    existing = [
        sheet.cell(row=row_idx, column=col_idx_by_name[col]).value
        for col in _INVESTOR_COLUMNS
    ]
    existing = [v for v in existing if v]
    merged = list(existing)
    for name in new_investors:
        if not any(_values_close_text(name, e) for e in merged):
            merged.append(name)
    for i, col in enumerate(_INVESTOR_COLUMNS):
        sheet.cell(row=row_idx, column=col_idx_by_name[col]).value = merged[i] if i < len(merged) else None


def _merge_row(
    sheet: Worksheet, row_idx: int, new_row: dict[str, Any], company_name: str,
    conflicts: list[FieldConflict], col_idx_by_name: dict[str, int],
) -> bool:
    changed = False
    for col in _MERGE_COLUMNS:
        col_idx = col_idx_by_name[col]
        existing_value = sheet.cell(row=row_idx, column=col_idx).value
        new_value = new_row.get(col)

        if new_value in (None, ""):
            continue
        if existing_value in (None, ""):
            sheet.cell(row=row_idx, column=col_idx).value = new_value
            changed = True
            continue

        is_close = (
            _values_close_numeric(existing_value, new_value) if col in _MONETARY_COLUMNS
            else _values_close_text(existing_value, new_value)
        )
        if not is_close:
            conflicts.append(FieldConflict(company_name, col, existing_value, new_value))
        # Either genuinely close (keep original -- treat as noise) or a real
        # conflict (keep original -- never silently overwrite a vetted value).

    _merge_investors(sheet, row_idx, new_row.get("Investor list", []), col_idx_by_name)
    return changed


def sync_to_excel(rows: list[FinalRow], path: Path) -> SyncReport:
    wb, sheet, existing_by_company, col_idx_by_name = _load_or_create_sheet(path)

    added = 0
    updated = 0
    conflicts: list[FieldConflict] = []

    for row in rows:
        row_dict = row.to_row_dict()
        row_dict["Investor list"] = row.investors
        company_name = row.company or ""
        key = _normalize_company(company_name)

        if key in existing_by_company:
            row_idx = existing_by_company[key]
            if _merge_row(sheet, row_idx, row_dict, company_name, conflicts, col_idx_by_name):
                updated += 1
        else:
            new_row_idx = sheet.max_row + 1
            for col in COLUMNS:
                sheet.cell(row=new_row_idx, column=col_idx_by_name[col]).value = row_dict.get(col)
            existing_by_company[key] = new_row_idx
            added += 1

    _autofit_columns(sheet, col_idx_by_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    logger.info("Synced to %s: %d new, %d updated, %d conflicts", path, added, updated, len(conflicts))
    return SyncReport(path=path, added=added, updated=updated, conflicts=conflicts)
