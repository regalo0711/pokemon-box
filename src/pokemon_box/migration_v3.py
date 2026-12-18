"""Verified move of the comparison sheets from layout v2 to v3.

v3 = v2 + one hidden 「店舗・第k・7日前価格」 column per store and price group
(``ComparisonSpec.seven_day_columns``), APPENDED at the right edge after the
last internal column: no existing column moves, so the 当店買取 formulas,
the conditional formats, the input rules and every value stay where they are.

Per sheet, in one batchUpdate (all or nothing): appendDimension, the row-1
headings of the new columns (updateCells), hidden, and any input rule Google
Sheets copies from the last column into appended columns removed.  Rows 2..
of the new columns are left empty; the next publish fills them.

A v3 sheet is left as it is, so a second run changes nothing.  A v1 sheet
(run migrate-v2 first), an unknown layout, or a grid wider than its headings
makes the plan refuse before any change.  Afterwards every value of every
GitHub column is compared by heading with the values before, the new columns
must be empty and hidden, and the store order must be the same.
設定・ログ, 商品マスタ and the price history are never touched.

Restore: a backup taken before migrate-v3 (layout v2) restored onto a v3
sheet deletes the 7日前価格 columns again (``restore.SEVEN_DAY_HEADINGS``);
it refuses while they hold values unless discard_changes is given.  A v2
sheet publishes exactly as before (no 7-day values), so migrate-v3 can then
be run again.
"""
from __future__ import annotations

from .migration_v2 import _grid
from .sheet_schema import SPECS, ComparisonSpec, column_letter


def plan(client, specs=SPECS) -> dict:
    """Per existing comparison sheet: what ``migrate`` would do (read-only)."""
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    sheets = {}
    for spec in specs:
        if spec.sheet not in tabs:
            continue
        width = tabs[spec.sheet]["gridProperties"]["columnCount"]
        rows = client.get_values(f"'{spec.sheet}'!A1:{column_letter(width - 1)}1")
        header = [str(h) for h in (rows[0] if rows else [])]
        found = spec.layout_of(header)
        if found is None:
            raise ValueError(f"{spec.sheet}: headings are not layout v2 or v3; not changed")
        layout, order = found
        if layout == "v3":
            sheets[spec.sheet] = {"layout": "v3", "change": False, "store_order": list(order)}
            continue
        if layout == "v1":
            raise ValueError(f"{spec.sheet}: layout v1; run migrate-v2 first; not changed")
        if width != len(header):
            raise ValueError(f"{spec.sheet} has {width} columns but {len(header)} headings "
                             "(columns right of the last heading); not changed")
        new = list(spec.seven_day_columns.values())
        sheets[spec.sheet] = {
            "layout": "v2", "change": True, "store_order": list(order),
            "append_columns": len(new),
            "new_columns": f"{column_letter(width)}..{column_letter(width + len(new) - 1)}",
            "new_headings": new,
            "columns_after": width + len(new),
        }
    return {"sheets": sheets, "changes": [s for s, step in sheets.items() if step["change"]]}


def _by_heading(rows: list[list], spec: ComparisonSpec) -> list[dict]:
    header = [str(h) for h in rows[0]]
    keep = set(spec.columns.values())
    return [{h: (row[c] if c < len(row) else "") for c, h in enumerate(header) if h in keep}
            for row in rows[1:]]


def migrate(client, specs=SPECS) -> dict:
    """Apply ``plan`` and verify.  Returns the plan (nothing done when every
    sheet is already v3)."""
    steps = plan(client, specs)
    if not steps["changes"]:
        return steps
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    todo = [spec for spec in specs if spec.sheet in steps["changes"]]
    before = {spec.sheet: _grid(client, tabs, spec.sheet) for spec in todo}
    requests = []
    for spec in todo:
        props = tabs[spec.sheet]
        sid, width = props["sheetId"], props["gridProperties"]["columnCount"]
        rows = props["gridProperties"]["rowCount"]
        new = list(spec.seven_day_columns.values())
        end = width + len(new)
        requests += [
            {"appendDimension": {"sheetId": sid, "dimension": "COLUMNS", "length": len(new)}},
            # Google Sheets copies the last column's input rule into appended
            # columns (production run #61): none is wanted here.
            {"setDataValidation": {"range": {
                "sheetId": sid, "startRowIndex": 0, "endRowIndex": rows,
                "startColumnIndex": width, "endColumnIndex": end}}},
            {"updateCells": {
                "start": {"sheetId": sid, "rowIndex": 0, "columnIndex": width},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": h}} for h in new]}],
                "fields": "userEnteredValue"}},
            {"updateDimensionProperties": {
                "range": {"sheetId": sid, "dimension": "COLUMNS",
                          "startIndex": width, "endIndex": end},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
            # Same number display as the prices (format only, no value).
            {"repeatCell": {
                "range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": rows,
                          "startColumnIndex": width, "endColumnIndex": end},
                "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER",
                                                                "pattern": "#,##0"}}},
                "fields": "userEnteredFormat.numberFormat"}},
        ]
    client.batch_update(requests)

    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    structures = {s["properties"]["title"]: s for s in
                  client.get_structure([spec.sheet for spec in todo])["sheets"]}
    for spec in todo:
        after = _grid(client, tabs, spec.sheet)
        step = steps["sheets"][spec.sheet]
        if spec.layout_of(after[0]) != ("v3", tuple(step["store_order"])):
            raise RuntimeError(f"{spec.sheet}: headings differ after migration")
        old, new = _by_heading(before[spec.sheet], spec), _by_heading(after, spec)
        if len(new) < len(old) or any(any(v not in ("", None) for v in row.values())
                                      for row in new[len(old):]):
            raise RuntimeError(f"{spec.sheet}: row count changed during migration")
        for o, n in zip(old, new):
            for heading, value in o.items():
                if n.get(heading, "") != value:
                    raise RuntimeError(f"{spec.sheet}: value moved or changed under {heading}")
        first = len(spec.headers)
        added = range(first, first + len(spec.seven_day_columns))
        if any(c < len(row) and row[c] not in ("", None) for row in after[1:] for c in added):
            raise RuntimeError(f"{spec.sheet}: 7日前価格 columns are not empty after migration")
        meta = (structures[spec.sheet].get("data") or [{}])[0].get("columnMetadata", [])
        if any(c >= len(meta) or not meta[c].get("hiddenByUser") for c in added):
            raise RuntimeError(f"{spec.sheet}: 7日前価格 columns are not hidden")
        for r, row in enumerate((structures[spec.sheet].get("data") or [{}])[0]
                                .get("rowData", [])):
            cells = row.get("values", [])
            if any(c < len(cells) and cells[c].get("dataValidation") for c in added):
                raise RuntimeError(f"{spec.sheet}: input rule copied into 7日前価格 (row {r + 1})")
    return steps


def rehearse(live, specs=SPECS) -> dict:
    """migrate-v3-dry-run: read the workbook once (a backup) and run the
    migration on an in-memory copy only.  The live sheet is only read."""
    from .backup import create_backup
    from .memory_sheets import MemorySheets

    document = create_backup(live)
    memory = MemorySheets.from_backup(document["backup"])
    steps = plan(memory, specs)
    result = {"plan": {s: {k: v for k, v in step.items() if k != "new_headings"}
                       for s, step in steps["sheets"].items()},
              "new_headings": {s: step["new_headings"] for s, step in steps["sheets"].items()
                               if step.get("new_headings")},
              "changes": steps["changes"], "official_sheet_writes": 0}
    if steps["changes"]:
        migrate(memory, specs)
        result["after"] = {s: {"columns": memory.column_counts[s],
                               "layout": next(sp for sp in specs if sp.sheet == s)
                               .layout_of(memory.grids[s][0])[0],
                               "hidden_columns": len(memory.meta[s]["hidden_columns"]),
                               "conditional_rules": len(memory.meta[s]["rules"])}
                           for s in steps["changes"]}
        result["second_run_changes"] = plan(memory, specs)["changes"]
    return result
