"""In-memory stand-in for SheetsClient used by dry runs and tests.

It applies value writes and the structural requests used by migration and
restore (insert/append/delete rows and columns, hidden columns, frozen
panes, conditional formats, data validation) so a whole run can be
rehearsed against a copy of the live workbook without writing to it.
Formulas are stored as strings starting with "=" and are not evaluated,
except the sheet-owned array formulas a test installs with
``add_array_formula``: like a Google Sheets array formula in row 1, its
values fill rows 2.. of its column, and any value written into that spill
range breaks it (#REF!) and is recorded in ``spill_collisions``.
"""
import copy
import re

from .sheet_schema import COMPARISON_SHEET, LOG_SHEET, MASTER_SHEET, column_letter

_CELL = re.compile(r"([A-Z]+)(\d+)?")
SHEETS = (COMPARISON_SHEET, MASTER_SHEET, LOG_SHEET)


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


def _shift(index: int, start: int, count: int) -> int | None:
    """Position of ``index`` after inserting (count>0) or deleting (count<0)."""
    if count > 0:
        return index + count if index >= start else index
    if start <= index < start - count:
        return None
    return index + count if index >= start - count else index


DEFAULT_WIDTH = 100  # Google Sheets' default column width (px)


class MemorySheets:
    def __init__(self, sheets: dict[str, list[list[object]]],
                 *, row_count: int = 1000, column_counts: dict[str, int] | None = None,
                 fail_after_batches: int | None = None):
        self.grids = {name: [list(r) for r in rows] for name, rows in sheets.items()}
        self.ids = {name: n for n, name in enumerate(self.grids, 1)}
        self.row_counts = {name: max(row_count, len(rows)) for name, rows in self.grids.items()}
        widths = column_counts or {}
        self.column_counts = {name: widths.get(name, max((len(r) for r in rows), default=1))
                              for name, rows in self.grids.items()}
        self.meta = {name: {"hidden_columns": set(), "hidden_rows": set(), "frozen": (1, 0), "rules": [],
                            "validation": {}, "protected": [], "merges": [], "widths": {}}
                     for name in self.grids}
        self.writes: list[str] = []
        self.requests: list[dict] = []
        self.fail_after_batches = fail_after_batches  # simulate a mid-run outage
        self.title = "dry-run"
        # {sheet: {heading: compute(header, row) -> value}} (see add_array_formula)
        self.array_formulas: dict[str, dict[str, object]] = {}
        self.spill_collisions: list[str] = []
        # True: like Google Sheets, a value write past the grid's last row
        # fails ("exceeds grid limits"); off by default (older tests grow
        # the grid freely).
        self.strict_rows = False

    @classmethod
    def from_backup(cls, body: dict) -> "MemorySheets":
        """A full in-memory copy (values, formulas, layout, formats) of a backup."""
        sheets = body["sheets"]
        names = list(sheets)  # the three sheets and any backed-up category sheet
        client = cls({name: copy.deepcopy(sheets[name]["values"]) for name in names},
                     column_counts={name: sheets[name]["column_count"] for name in names})
        client.title = body.get("title", "dry-run")
        for name in names:
            sheet = sheets[name]
            client.ids[name] = sheet["sheet_id"]
            client.row_counts[name] = sheet["row_count"]
            for key, formula in sheet["formulas"].items():
                r, c = map(int, key.split(","))
                row = client.grids[name][r]
                row += [""] * (c + 1 - len(row))
                row[c] = formula
            client.meta[name] = {
                "hidden_columns": set(sheet["hidden_columns"]),
                "hidden_rows": set(sheet["hidden_rows"]),
                "frozen": (sheet["frozen_rows"], sheet["frozen_columns"]),
                "rules": copy.deepcopy(sheet["conditional_formats"]),
                "validation": {tuple(map(int, k.split(","))): copy.deepcopy(v)
                               for k, v in sheet["data_validation"].items()},
                "protected": copy.deepcopy(sheet["protected_ranges"]),
                "merges": copy.deepcopy(sheet["merges"]),
                "widths": {c: w for c, w in enumerate(sheet.get("column_widths") or [])
                           if w is not None and w != DEFAULT_WIDTH}}
        return client

    # --- sheet-owned array formulas (tests) ----------------------------------
    def add_array_formula(self, name: str, heading: str, compute) -> None:
        """Install a row-1 array formula whose header value is ``heading``
        (found by heading, so it follows inserted/moved columns) and whose
        value in each row >= 2 is ``compute(header, row)``."""
        if heading not in [str(h) for h in self.grids[name][0]]:
            raise ValueError(f"no column {heading} in {name}")
        self.array_formulas.setdefault(name, {})[heading] = compute
        self.recalc()

    def _spill_columns(self, name: str) -> dict[int, str]:
        header = [str(h) for h in self.grids[name][0]] if self.grids.get(name) else []
        return {c: h for c, h in enumerate(header) if h in self.array_formulas.get(name, {})}

    def recalc(self) -> None:
        """Recompute every intact array formula (rows 2.. up to the last
        non-blank row of the other columns); a broken one shows #REF!."""
        for name in list(self.array_formulas):
            grid = self.grids[name]
            spill = self._spill_columns(name)
            if not spill:
                continue
            header = [str(h) for h in grid[0]]
            last = max((r for r, row in enumerate(grid) if any(
                v not in ("", None) for c, v in enumerate(row) if c not in spill)), default=0)
            for r in range(1, len(grid)):
                row = grid[r]
                row += [""] * (len(header) - len(row))
                for c, heading in spill.items():
                    row[c] = self.array_formulas[name][heading](header, row) if r <= last else ""

    def _collides(self, sheet: str, r1: int, c1: int, values: list[list[object]]) -> bool:
        spill = self._spill_columns(sheet)
        return any(r1 + i >= 1 and c1 + j in spill
                   for i, vals in enumerate(values) for j in range(len(vals)))

    def column_width(self, name: str, column: int) -> int:
        return self.meta[name]["widths"].get(column, DEFAULT_WIDTH)

    @classmethod
    def from_client(cls, client) -> "MemorySheets":
        """Copy the three operational sheets (values only)."""
        meta = client.metadata()
        tabs = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]}
        sheets, widths = {}, {}
        from .sheet_schema import CATEGORY_SPECS
        extra = tuple(spec.sheet for spec in CATEGORY_SPECS if spec.sheet in tabs)
        for name in SHEETS + extra:
            grid = tabs[name]["gridProperties"]
            widths[name] = grid["columnCount"]
            last = column_letter(grid["columnCount"] - 1)
            sheets[name] = client.get_values(f"'{name}'!A1:{last}{grid['rowCount']}")
        return cls(sheets, row_count=max(t["gridProperties"]["rowCount"] for t in tabs.values()),
                   column_counts=widths)

    def snapshot(self) -> dict:
        return copy.deepcopy({"grids": self.grids, "meta": self.meta,
                              "columns": self.column_counts, "rows": self.row_counts})

    def _tick(self) -> None:
        if self.fail_after_batches is not None:
            if self.fail_after_batches <= 0:
                raise RuntimeError("simulated Sheets API outage")
            self.fail_after_batches -= 1

    # --- SheetsClient interface -------------------------------------------
    def metadata(self) -> dict:
        return {"properties": {"title": self.title},
                "sheets": [{"properties": self._properties(name)} for name in self.grids]}

    def _properties(self, name: str) -> dict:
        frozen_rows, frozen_cols = self.meta[name]["frozen"]
        return {"title": name, "sheetId": self.ids[name], "index": self.ids[name] - 1,
                "gridProperties": {"rowCount": self.row_counts[name],
                                   "columnCount": self.column_counts[name],
                                   "frozenRowCount": frozen_rows,
                                   "frozenColumnCount": frozen_cols}}

    def get_values(self, range_a1: str, render: str = "UNFORMATTED_VALUE") -> list[list[object]]:
        self.recalc()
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

    def batch_get_values(self, ranges: list[str],
                         render: str = "UNFORMATTED_VALUE") -> list[list[list[object]]]:
        if not ranges:
            raise ValueError("non-empty ranges are required")
        return [self.get_values(r, render) for r in ranges]

    def get_structure(self, titles: list[str]) -> dict:
        sheets = []
        for name in titles:
            m = self.meta[name]
            sid = self.ids[name]
            rows = {}
            for (r, c), rule in m["validation"].items():
                rows.setdefault(r, {})[c] = rule
            row_data = []
            for r in range(max(rows, default=-1) + 1):
                cells = rows.get(r, {})
                row_data.append({"values": [({"dataValidation": cells[c]} if c in cells else {})
                                            for c in range(max(cells, default=-1) + 1)]})
            sheets.append({
                "properties": self._properties(name),
                "conditionalFormats": copy.deepcopy(m["rules"]),
                "protectedRanges": copy.deepcopy(m["protected"]),
                "merges": copy.deepcopy(m["merges"]),
                "data": [{"columnMetadata": [
                    ({"hiddenByUser": True} if c in m["hidden_columns"] else {})
                    | {"pixelSize": m["widths"].get(c, DEFAULT_WIDTH)}
                    for c in range(self.column_counts[name])],
                          "rowMetadata": [({"hiddenByUser": True} if r in m["hidden_rows"] else {})
                                          for r in range(max(m["hidden_rows"], default=-1) + 1)],
                          "rowData": row_data}]})
        return {"properties": {"title": self.title}, "sheets": sheets}

    def _write(self, range_a1: str, values: list[list[object]]) -> None:
        sheet, r1, c1, _, _ = _parse_range(range_a1)
        grid = self.grids[sheet]
        if self.strict_rows and r1 + len(values) > self.row_counts[sheet]:
            raise RuntimeError(f"Sheets API HTTP 400: Range ({range_a1}) exceeds grid limits")
        if self._collides(sheet, r1, c1, values):
            # Like Sheets: a value in the spill range breaks the array formula.
            self.spill_collisions.append(range_a1)
            for c, heading in self._spill_columns(sheet).items():
                if any(r1 + i >= 1 and c1 <= c < c1 + len(v) for i, v in enumerate(values)):
                    self.array_formulas[sheet][heading] = lambda header, row: "#REF!"
        for i, vals in enumerate(values):
            while len(grid) <= r1 + i:
                grid.append([])
            row = grid[r1 + i]
            row += [""] * (c1 + len(vals) - len(row))
            row[c1:c1 + len(vals)] = vals
        self.writes.append(range_a1)

    def batch_update_values(self, data: list[dict], input_option: str = "RAW") -> dict:
        if not data:
            raise ValueError("non-empty update data is required")
        self._tick()
        if self.strict_rows:  # all or nothing, like values:batchUpdate
            for item in data:
                sheet, r1, _, _, _ = _parse_range(item["range"])
                if r1 + len(item["values"]) > self.row_counts[sheet]:
                    raise RuntimeError(f"Sheets API HTTP 400: Range ({item['range']}) "
                                       "exceeds grid limits")
        for item in data:
            self._write(item["range"], item["values"])
        return {}

    def update_values(self, range_a1: str, values: list[list[object]]) -> dict:
        self._tick()
        self._write(range_a1, values)
        return {}

    def append_values(self, range_a1: str, values: list[list[object]],
                      insert: str = "INSERT_ROWS") -> dict:
        """values.append: rows go right after the table that starts at the
        range's first row (its first run of non-blank rows).  INSERT_ROWS
        inserts new rows; OVERWRITE writes into the rows after the table (and
        grows the grid only past its end, as Sheets does)."""
        if not values or not all(isinstance(row, list) for row in values):
            raise ValueError("non-empty rows are required")
        self._tick()
        sheet, r1, c1, _, _ = _parse_range(range_a1)
        grid = self.grids[sheet]
        end = r1
        while end < len(grid) and any(v not in ("", None) for v in grid[end]):
            end += 1
        if insert == "INSERT_ROWS":
            self._resize(sheet, "ROWS", end, len(values))
        else:
            while len(grid) < end + len(values):
                grid.append([])
            self.row_counts[sheet] = max(self.row_counts[sheet], end + len(values))
        for i, vals in enumerate(values):
            grid[end + i] = [""] * c1 + list(vals)
        self.writes.append(f"'{sheet}'!append{end + 1}")
        first, last = end + 1, end + len(values)
        return {"updates": {"updatedRange": f"'{sheet}'!A{first}:A{last}"}}

    def format_number_columns(self, sheet_id: int, columns: list[int], row_count: int,
                              date_columns: tuple[int, ...] = ()) -> dict:
        self.requests.append({"numberFormat": columns, "dates": list(date_columns)})
        return {}

    def batch_update(self, requests: list[dict]) -> dict:
        self._tick()
        names = {v: k for k, v in self.ids.items()}
        for request in requests:
            self.requests.append(request)
            (kind, body), = request.items()
            if kind in ("insertDimension", "deleteDimension"):
                rng = body["range"]
                count = rng["endIndex"] - rng["startIndex"]
                self._resize(names[rng["sheetId"]], rng["dimension"], rng["startIndex"],
                             count if kind == "insertDimension" else -count)
            elif kind == "moveDimension":
                src = body["source"]
                self._move(names[src["sheetId"]], src["dimension"], src["startIndex"],
                           src["endIndex"], body["destinationIndex"])
            elif kind == "appendDimension":
                name = names[body["sheetId"]]
                key = "column_counts" if body["dimension"] == "COLUMNS" else "row_counts"
                old = getattr(self, key)[name]
                getattr(self, key)[name] += body["length"]
                if body["dimension"] == "COLUMNS":
                    # Like Google Sheets: appended columns take the input rules
                    # of the last column (seen in production run #61).
                    validation = self.meta[name]["validation"]
                    for (r, c), rule in list(validation.items()):
                        if c == old - 1:
                            for n in range(old, old + body["length"]):
                                validation[(r, n)] = copy.deepcopy(rule)
            elif kind == "updateDimensionProperties":
                rng = body["range"]
                if "pixelSize" in body["fields"] and rng["dimension"] == "COLUMNS":
                    widths = self.meta[names[rng["sheetId"]]]["widths"]
                    for c in range(rng["startIndex"], rng["endIndex"]):
                        widths[c] = body["properties"]["pixelSize"]
                if "hiddenByUser" not in body["fields"]:
                    continue
                hidden = self.meta[names[rng["sheetId"]]][
                    "hidden_rows" if rng["dimension"] == "ROWS" else "hidden_columns"]
                for c in range(rng["startIndex"], rng["endIndex"]):
                    (hidden.add if body["properties"].get("hiddenByUser") else hidden.discard)(c)
            elif kind == "addConditionalFormatRule":
                rule = body["rule"]
                sheet = names[rule["ranges"][0]["sheetId"]]
                self.meta[sheet]["rules"].insert(body.get("index", 0), copy.deepcopy(rule))
            elif kind == "deleteConditionalFormatRule":
                del self.meta[names[body["sheetId"]]]["rules"][body["index"]]
            elif kind == "updateSheetProperties":
                props = body["properties"]
                grid = props.get("gridProperties", {})
                name = names[props["sheetId"]]
                rows, cols = self.meta[name]["frozen"]
                self.meta[name]["frozen"] = (grid.get("frozenRowCount", rows),
                                             grid.get("frozenColumnCount", cols))
                if "columnCount" in grid:
                    self.column_counts[name] = grid["columnCount"]
            elif kind == "addSheet":
                props = body["properties"]
                name, grid = props["title"], props.get("gridProperties", {})
                if name in self.grids:
                    raise ValueError(f"sheet already exists: {name}")
                self.grids[name] = []
                self.ids[name] = max(self.ids.values(), default=0) + 1
                self.row_counts[name] = grid.get("rowCount", 1000)
                self.column_counts[name] = grid.get("columnCount", 26)
                self.meta[name] = {"hidden_columns": set(), "hidden_rows": set(),
                                   "frozen": (grid.get("frozenRowCount", 0),
                                              grid.get("frozenColumnCount", 0)),
                                   "rules": [], "validation": {}, "protected": [],
                                   "merges": [], "widths": {}}
            elif kind == "repeatCell":
                continue  # cell formats are not modelled
            elif kind == "updateCells":
                # String values only (used for headings); formats ignored.
                start = body["start"]
                grid = self.grids[names[start["sheetId"]]]
                for dr, row in enumerate(body["rows"]):
                    r = start.get("rowIndex", 0) + dr
                    while len(grid) <= r:
                        grid.append([])
                    for dc, cell in enumerate(row.get("values", [])):
                        c = start.get("columnIndex", 0) + dc
                        line = grid[r]
                        while len(line) <= c:
                            line.append("")
                        line[c] = cell.get("userEnteredValue", {}).get("stringValue", "")
            elif kind == "setDataValidation":
                rng = body["range"]
                validation = self.meta[names[rng["sheetId"]]]["validation"]
                for r in range(rng["startRowIndex"], rng["endRowIndex"]):
                    for c in range(rng["startColumnIndex"], rng["endColumnIndex"]):
                        if body.get("rule"):
                            validation[(r, c)] = copy.deepcopy(body["rule"])
                        else:
                            validation.pop((r, c), None)
            else:
                raise ValueError(f"unsupported request: {kind}")
        return {}

    def _move(self, name: str, dimension: str, start: int, end: int, dest: int) -> None:
        """Sheets semantics: ``dest`` is counted before the source is removed."""
        if dimension != "COLUMNS":
            raise ValueError("only column moves are used")
        width = self.column_counts[name]
        order = list(range(width))
        block = order[start:end]
        del order[start:end]
        at = dest if dest <= start else dest - (end - start)
        order[at:at] = block
        new_index = {old: new for new, old in enumerate(order)}
        for row in self.grids[name]:
            row += [""] * (width - len(row))
            row[:] = [row[old] for old in order]
        m = self.meta[name]
        m["hidden_columns"] = {new_index[c] for c in m["hidden_columns"]}
        m["widths"] = {new_index[c]: w for c, w in m["widths"].items()}
        m["validation"] = {(r, new_index[c]): rule for (r, c), rule in m["validation"].items()}
        for item in m["rules"] + m["protected"] + m["merges"]:
            ranges = item["ranges"] if "ranges" in item else [item.get("range", item)]
            for rng in ranges:
                if "startColumnIndex" in rng:
                    span = rng["endColumnIndex"] - rng["startColumnIndex"]
                    rng["startColumnIndex"] = new_index[rng["startColumnIndex"]]
                    rng["endColumnIndex"] = rng["startColumnIndex"] + span

    def _resize(self, name: str, dimension: str, start: int, count: int) -> None:
        """Insert (count>0) or delete (count<0) rows/columns and shift metadata."""
        grid, m = self.grids[name], self.meta[name]
        axis = 0 if dimension == "ROWS" else 1
        if axis == 0:
            if count > 0:
                grid[start:start] = [[] for _ in range(count)]
            else:
                del grid[start:start - count]
            self.row_counts[name] += count
            m["hidden_rows"] = {n for n in (_shift(r, start, count) for r in m["hidden_rows"])
                                if n is not None}
        else:
            for row in grid:
                if count > 0 and len(row) > start:
                    row[start:start] = [""] * count
                elif count < 0:
                    del row[start:start - count]
            self.column_counts[name] += count
            m["hidden_columns"] = {n for n in (_shift(c, start, count) for c in m["hidden_columns"])
                                   if n is not None}
            m["widths"] = {n: w for n, w in ((_shift(c, start, count), w)
                                             for c, w in m["widths"].items()) if n is not None}
        moved = {}
        for (r, c), rule in m["validation"].items():
            r2 = _shift(r, start, count) if axis == 0 else r
            c2 = _shift(c, start, count) if axis == 1 else c
            if r2 is not None and c2 is not None:
                moved[(r2, c2)] = rule
        m["validation"] = moved
        lo, hi = ("startRowIndex", "endRowIndex") if axis == 0 else ("startColumnIndex", "endColumnIndex")
        for item in m["rules"] + m["protected"] + m["merges"]:
            ranges = item["ranges"] if "ranges" in item else [item.get("range", item)]
            for rng in ranges:
                if lo not in rng:
                    continue
                a, b = rng[lo], rng[hi]
                if count > 0:
                    rng[lo] = a + count if a >= start else a
                    rng[hi] = b + count if b > start else b
                else:
                    gone_lo, gone_hi = start, start - count
                    rng[lo] = a - max(0, min(a, gone_hi) - gone_lo) if a > gone_lo else a
                    rng[hi] = b - max(0, min(b, gone_hi) - gone_lo)
        m["rules"] = [r for r in m["rules"] if any(
            rng.get(hi, 1) > rng.get(lo, 0) for rng in r["ranges"])]
