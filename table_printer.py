"""Print the final list of company rows as a terminal table."""

from __future__ import annotations

from tabulate import tabulate

from merger import FinalRow

COLUMNS = [
    "Company", "Foundation", "Location", "Brief Description", "Round Date",
    "Round Year", "Round Month", "Round Quarter", "Round Type",
    "Deal Size - Equity Component (€M)", "Deal Size - Secondary Component (€M)",
    "Deal Size - Debt Component (€M)", "Deal Size - Total (€M)",
    "Vertical 1", "Sector 1",
] + [f"Investor {i}" for i in range(1, 11)]

_MAX_TEXT_COL_WIDTH = 40


def _truncate(value, width: int = _MAX_TEXT_COL_WIDTH):
    if value is None:
        return ""
    text = str(value)
    if len(text) > width:
        return text[: width - 1] + "…"
    return text


def print_table(rows: list[FinalRow]) -> None:
    if not rows:
        print("No funding deals found.")
        return

    table_rows = []
    for row in rows:
        row_dict = row.to_row_dict()
        table_rows.append([_truncate(row_dict[col]) for col in COLUMNS])

    print(tabulate(table_rows, headers=COLUMNS, tablefmt="grid"))
