"""In-memory stand-in for SheetsClient used by dry runs and tests.

It applies value writes and the structural requests the migration uses
(insert/append rows and columns) so a full run can be rehearsed against a
copy of the live workbook without writing to it.  Formatting requests are
recorded, not rendered.
"""
import copy
import re

from .sheet_schema import COMPARISON_SHEET, LOG_SHEET, MASTER_SHEET

_CELL = re.compile(r"([A-Z]+)(\d+)?")


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _parse_range(range_a1: str) -> tuple[str, int, int, int | None, int | None]:
    sheet, address = range_a1.rsplit("!", 1)
    sheet = sheet.strip("'")
    start, _, end = address.partition(":")
    c1, r1 = _CELL.fullmatch(start).groups()
    if end:
        c2, r2 = _CELL.fullmatch(end).groups()
    else:
        c2, r2 = c1, r1
    return (sheet, int(r1 or 1) - 1, _col(c1),
            int(r2) - 1 if r2 else None, _col(c2))


class MemorySheets:
    def __init__(self, sheets: dict[str, list[list[object]]],
                 *, row_count: int = 1000, column_counts: dict[str, int] | None = None):
        self.grids = {name: [list(r) for r in rows] for name, rows in sheets.items()}
        self.ids = {name: n for n, name in enumerate(self.grids, 1)}
        self.row_counts = {name: max(row_count, len(rows)) for name, rows in self.grids.items()}
        widths = column_counts or {}
        self.column_counts = {name: widths.get(name, max((len(r) for r in rows), default=1))
                              for name, rows in self.grids.items()}
        self.writes: list[str] = []
        self.requests: list[dict] = []

    @classmethod
    def from_client(cls, client) -> "MemorySheets":
        """Copy the three operational sheets (values only)."""
        meta = client.metadata()
        tabs = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]}
        sheets, widths = {}, {}
        for name in (COMPARISON_SHEET, MASTER_SHEET, LOG_SHEET):
            grid = tabs[name]["gridProperties"]
            widths[name] = grid["columnCount"]
            last = _letters(grid["columnCount"] - 1)
            sheets[name] = client.get_values(f"'{name}'!A1:{last}{grid['rowCount']}")
        return cls(sheets, row_count=max(t["gridProperties"]["rowCount"] for t in tabs.values()),
                   column_counts=widths)

    def snapshot(self) -> dict[str, list[list[object]]]:
        return copy.deepcopy(self.grids)

    # --- SheetsClient interface -------------------------------------------
    def metadata(self) -> dict:
        return {"properties": {"title": "dry-run"},
                "sheets": [{"properties": {"title": name, "sheetId": self.ids[name],
                                           "gridProperties": {
                                               "rowCount": self.row_counts[name],
                                               "columnCount": self.column_counts[name]}}}
                           for name in self.grids]}

    def get_values(self, range_a1: str) -> list[list[object]]:
        sheet, r1, c1, r2, c2 = _parse_range(range_a1)
        grid = self.grids[sheet]
        r2 = len(grid) - 1 if r2 is None else r2
        out = []
        for row in grid[r1:r2 + 1]:
            part = row[c1:c2 + 1]
            while part and part[-1] in ("", None):
                part = part[:-1]
            out.append(part)
        while out and not out[-1]:
            out.pop()
        return out

    def _write(self, range_a1: str, values: list[list[object]]) -> None:
        sheet, r1, c1, _, _ = _parse_range(range_a1)
        grid = self.grids[sheet]
        for i, vals in enumerate(values):
            while len(grid) <= r1 + i:
                grid.append([])
            row = grid[r1 + i]
            row += [""] * (c1 + len(vals) - len(row))
            row[c1:c1 + len(vals)] = vals
        self.writes.append(range_a1)

    def batch_update_values(self, data: list[dict]) -> dict:
        if not data:
            raise ValueError("non-empty update data is required")
        for item in data:
            self._write(item["range"], item["values"])
        return {}

    def update_values(self, range_a1: str, values: list[list[object]]) -> dict:
        self._write(range_a1, values)
        return {}

    def format_number_columns(self, sheet_id: int, columns: list[int], row_count: int) -> dict:
        self.requests.append({"numberFormat": columns})
        return {}

    def batch_update(self, requests: list[dict]) -> dict:
        names = {v: k for k, v in self.ids.items()}
        for request in requests:
            self.requests.append(request)
            if "insertDimension" in request:
                rng = request["insertDimension"]["range"]
                self._insert(names[rng["sheetId"]], rng["dimension"],
                             rng["startIndex"], rng["endIndex"] - rng["startIndex"])
            elif "appendDimension" in request:
                spec = request["appendDimension"]
                name = names[spec["sheetId"]]
                if spec["dimension"] == "COLUMNS":
                    self.column_counts[name] += spec["length"]
                else:
                    self.row_counts[name] += spec["length"]
        return {}

    def _insert(self, name: str, dimension: str, start: int, count: int) -> None:
        grid = self.grids[name]
        if dimension == "ROWS":
            grid[start:start] = [[] for _ in range(count)]
            self.row_counts[name] += count
        else:
            for row in grid:
                if len(row) > start:
                    row[start:start] = [""] * count
            self.column_counts[name] += count


def _letters(index: int) -> str:
    from .sheet_schema import column_letter
    return column_letter(index)
