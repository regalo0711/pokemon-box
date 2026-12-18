"""One-time, verified move of the comparison sheets from layout v1 to v2.

v1: A 商品名, 最高値 ×groups, store price blocks, 中央値 ×groups, 商品種別,
発売日, 更新日時, hidden internal columns.
v2: A 商品名, 当店買取 ×groups (sheet-owned formula columns), store price
blocks, 最高値 ×groups (hidden), 商品種別 … (hidden from 最高値 on).

Per sheet, in one batchUpdate: the known conditional formats are removed,
the 中央値 columns are deleted, the 最高値 block is moved (moveDimension, its
values go with it) to the right of the store blocks, and empty columns are
inserted after 商品名.  Then only row 1 of the new columns gets its 当店買取
heading text (rows 2.. are left empty for the operator's array formula), and
the hidden columns, widths, number format and conditional formats (status
colours and the 最高値 highlight on the store cells) are rebuilt.

The store order (店舗表示順) is kept.  The internal columns keep their
positions (v1 and v2 have the same width).  設定・ログ, 商品マスタ and
the price history are never touched.  A v2 sheet is left as it is, so running
it again changes nothing; any other layout or an unknown conditional format
makes the plan refuse before any change.  Afterwards every value of every
GitHub column is compared by heading with the values before.
"""
from __future__ import annotations

import re

from .sheet_schema import SPECS, ComparisonSpec, column_letter, is_sheet_owned, shop_key
from .shops import SHOPS

ROWS = 1000
OWN_WIDTH = 120
STALE_COLOR = {"red": 1, "green": 0.94509804, "blue": 0.7019608}
ERROR_COLOR = {"red": 0.95686275, "green": 0.8, "blue": 0.8}
# 最高値 highlight on the store price cells (bold, light green: distinct from
# the stale yellow, which is on the same cells).
MAX_HIGHLIGHT_FORMAT = {"backgroundColor": {"red": 0.8509804, "green": 0.91764706,
                                            "blue": 0.827451},
                        "textFormat": {"bold": True}}
_STATUS_RULE = re.compile(r'^=\$[A-Z]+2="(stale|error)"$')
_MAX_RULE = re.compile(r'^=AND\(ISNUMBER\([A-Z]+2\), [A-Z]+2=\$[A-Z]+2, '
                       r'\$[A-Z]+2="success", \$[A-Z]+2=""\)$')
# The operator's 最高値 highlight (2026-12-18, temporary copy first): the
# highest price comes from a named block and the store must be ON.  Column
# letters change when columns move, so only the shape is fixed.
_OWN_MAX_RULE = re.compile(
    r'^=AND\(ISNUMBER\((?P<price>[A-Z]+)2\), (?P=price)2=INDEX\(INDIRECT\("当店_内訳_(?:BOX1|BOX2|OP1|OP2|SET)"\),'
    r'ROW\(\)-1,2\), \$[A-Z]+2="success", \$[A-Z]+2="", COUNTIFS\(INDIRECT\("当店_店舗名"\),'
    r'"[^"]+",INDIRECT\("当店_店舗ONOFF"\),"ON"\)>0\)$')


def max_rule_formula(price: str, highest: str, status: str, issue: str) -> str:
    """Spec §1: a valid price equal to the row's 最高値 (all ties)."""
    return f'=AND(ISNUMBER({price}2), {price}2=${highest}2, ${status}2="success", ${issue}2="")'


def comparison_rules(sheet_id: int, spec: ComparisonSpec, header: list[str]) -> list[dict]:
    """Conditional formats of a v2 sheet, from the actual row 1 (any store
    order): per store price column, yellow (stale), red (error) and the 最高値
    highlight, each reading that store's own 状態 / 異常理由 columns.  The
    当店買取 columns get no rule."""
    def rule(column, formula, fmt):
        return {"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [{"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": ROWS,
                        "startColumnIndex": column, "endColumnIndex": column + 1}],
            "booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                          "values": [{"userEnteredValue": formula}]},
                            "format": fmt}}}}

    def col(key):
        return header.index(spec.columns[key])
    requests = []
    for shop in SHOPS:
        for prefix in spec.prefixes:
            price = col(shop_key(shop.shop_id, prefix, "price"))
            status = column_letter(col(shop_key(shop.shop_id, prefix, "status")))
            issue = column_letter(col(shop_key(shop.shop_id, prefix, "issue")))
            highest = column_letter(col(f"{prefix}_highest"))
            requests.append(rule(price, max_rule_formula(column_letter(price), highest,
                                                         status, issue), MAX_HIGHLIGHT_FORMAT))
            for value, color in (("stale", STALE_COLOR), ("error", ERROR_COLOR)):
                requests.append(rule(price, f'=${status}2="{value}"', {"backgroundColor": color}))
    return requests


def _known_rules(structure: dict, sheet: str) -> list[dict]:
    rules = structure.get("conditionalFormats", [])
    for rule in rules:
        condition = rule.get("booleanRule", {}).get("condition", {})
        values = [v.get("userEnteredValue", "") for v in condition.get("values", [])]
        if condition.get("type") == "CUSTOM_FORMULA" and len(values) == 1 \
                and (_STATUS_RULE.match(values[0]) or _MAX_RULE.match(values[0])
                     or _OWN_MAX_RULE.match(values[0])):
            continue
        if condition.get("type") == "NUMBER_GREATER" and values == ["0"]:
            continue  # the v1 最高値 column highlight
        raise ValueError(f"unknown conditional format on {sheet}: {condition}")
    return rules


def plan(client, specs=SPECS) -> dict:
    """Per existing comparison sheet: what ``migrate`` would do.  Read-only;
    raises on a layout that is neither v1 nor v2."""
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    present = [spec for spec in specs if spec.sheet in tabs]
    structures = {s["properties"]["title"]: s for s in
                  client.get_structure([spec.sheet for spec in present])["sheets"]} \
        if present else {}
    sheets = {}
    for spec in present:
        width = tabs[spec.sheet]["gridProperties"]["columnCount"]
        rows = client.get_values(f"'{spec.sheet}'!A1:{column_letter(width - 1)}1")
        header = [str(h) for h in (rows[0] if rows else [])]
        found = spec.layout_of(header)
        if found is None:
            raise ValueError(f"{spec.sheet}: headings are neither layout v1 nor v2; not changed")
        layout, order = found
        if layout == "v2":
            sheets[spec.sheet] = {"layout": "v2", "change": False}
            continue
        if width != len(header):
            raise ValueError(f"{spec.sheet} has {width} columns; expected {len(header)}")
        rules = _known_rules(structures[spec.sheet], spec.sheet)
        groups = len(spec.prefixes)
        medians = sorted(header.index(h) for h in spec.legacy_headings)
        highest = [header.index(spec.columns[f"{p}_highest"]) for p in spec.prefixes]
        first, block = spec.store_block_of("v1")
        stores_end = first + block * len(SHOPS)
        if highest != list(range(1, 1 + groups)) or medians != list(range(stores_end,
                                                                          stores_end + groups)):
            raise ValueError(f"{spec.sheet}: 最高値/中央値 are not where layout v1 has them")
        sheets[spec.sheet] = {
            "layout": "v1", "change": True, "store_order": list(order),
            "delete_median_columns": [column_letter(c) for c in medians],
            "move_highest": {"from": [column_letter(c) for c in highest],
                             "to_after": column_letter(stores_end - 1)},
            "insert_own_columns": spec.own_headings,
            "rules_replaced": len(rules),
            "headers_after": spec.headers_for(order, "v2"),
        }
    return {"sheets": sheets, "changes": [s for s, step in sheets.items() if step["change"]]}


def _by_heading(rows: list[list], spec: ComparisonSpec) -> list[dict]:
    """GitHub-column values of every data row, keyed by heading."""
    header = [str(h) for h in rows[0]]
    keep = set(spec.columns.values())
    return [{h: (row[c] if c < len(row) else "") for c, h in enumerate(header) if h in keep}
            for row in rows[1:]]


def _grid(client, tabs: dict, name: str) -> list[list]:
    grid = tabs[name]["gridProperties"]
    return client.get_values(f"'{name}'!A1:{column_letter(grid['columnCount'] - 1)}"
                             f"{grid['rowCount']}")


def migrate(client, specs=SPECS) -> dict:
    """Apply ``plan`` and verify.  Returns the plan (nothing done if no sheet
    is v1)."""
    steps = plan(client, specs)
    if not steps["changes"]:
        return steps
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    todo = [spec for spec in specs if spec.sheet in steps["changes"]]
    before = {spec.sheet: _grid(client, tabs, spec.sheet) for spec in todo}
    structures = {s["properties"]["title"]: s for s in
                  client.get_structure([spec.sheet for spec in todo])["sheets"]}
    structural = []
    for spec in todo:
        sid = tabs[spec.sheet]["sheetId"]
        header = [str(h) for h in before[spec.sheet][0]]
        groups = len(spec.prefixes)
        first, block = spec.store_block_of("v1")
        stores_end = first + block * len(SHOPS)
        rules = structures[spec.sheet].get("conditionalFormats", [])
        structural += [{"deleteConditionalFormatRule": {"sheetId": sid, "index": i}}
                       for i in reversed(range(len(rules)))]
        # 中央値: deleted (no value is kept; they are no longer used).
        structural.append({"deleteDimension": {"range": {
            "sheetId": sid, "dimension": "COLUMNS",
            "startIndex": stores_end, "endIndex": stores_end + groups}}})
        # 最高値 (B..) to the right of the store blocks, values with it.
        structural.append({"moveDimension": {
            "source": {"sheetId": sid, "dimension": "COLUMNS",
                       "startIndex": 1, "endIndex": 1 + groups},
            "destinationIndex": stores_end}})
        # Empty 当店買取 columns after 商品名.
        structural.append({"insertDimension": {"range": {
            "sheetId": sid, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 1 + groups},
            "inheritFromBefore": False}})
        if not all(is_sheet_owned(h) for h in spec.own_headings) or len(header) != len(
                spec.headers_v1):
            raise AssertionError("v2 layout definition")
        # Row 1 only: the new columns were inserted empty, so there is no
        # operator formula to keep yet.
        structural.append({"updateCells": {
            "start": {"sheetId": sid, "rowIndex": 0, "columnIndex": 1},
            "rows": [{"values": [{"userEnteredValue": {"stringValue": h}}
                                 for h in spec.own_headings]}],
            "fields": "userEnteredValue"}})
    formats = []
    for spec in todo:
        sid = tabs[spec.sheet]["sheetId"]
        order = steps["sheets"][spec.sheet]["store_order"]
        header = spec.headers_for(order, "v2")
        visible, width = spec.visible_count, len(header)
        own = range(1, 1 + len(spec.prefixes))
        formats += [
            {"updateDimensionProperties": {
                "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": 0,
                          "endIndex": visible},
                "properties": {"hiddenByUser": False}, "fields": "hiddenByUser"}},
            {"updateDimensionProperties": {
                "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": visible,
                          "endIndex": width},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
            *[{"updateDimensionProperties": {
                "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": c,
                          "endIndex": c + 1},
                "properties": {"pixelSize": OWN_WIDTH}, "fields": "pixelSize"}} for c in own],
            # Number format only (no value): the formula's prices show as 1,234.
            {"repeatCell": {
                "range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": ROWS,
                          "startColumnIndex": own[0], "endColumnIndex": own[-1] + 1},
                "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER",
                                                                "pattern": "#,##0"}}},
                "fields": "userEnteredFormat.numberFormat"}},
            *comparison_rules(sid, spec, header)]
    # One batchUpdate: Sheets applies it all or nothing, so a failure can
    # never leave a sheet half migrated (review finding 2).
    client.batch_update(structural + formats)

    # Verification: v2 headings in the same store order, same rows, every
    # GitHub value unchanged under its heading, 当店買取 rows 2.. empty.
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    for spec in todo:
        after = _grid(client, tabs, spec.sheet)
        found = spec.layout_of(after[0])
        if found is None or found != ("v2", tuple(steps["sheets"][spec.sheet]["store_order"])):
            raise RuntimeError(f"{spec.sheet}: headings differ after migration")
        old, new = _by_heading(before[spec.sheet], spec), _by_heading(after, spec)
        if len(new) < len(old) or any(any(v not in ("", None) for v in row.values())
                                      for row in new[len(old):]):
            raise RuntimeError(f"{spec.sheet}: row count changed during migration")
        for o, n in zip(old, new):
            for heading, value in o.items():
                if n.get(heading, "") != value:
                    raise RuntimeError(f"{spec.sheet}: value moved or changed under {heading}")
        own = range(1, 1 + len(spec.prefixes))
        if any(c < len(row) and row[c] not in ("", None) for row in after[1:] for c in own):
            raise RuntimeError(f"{spec.sheet}: 当店買取 columns are not empty after migration")
    return steps


def rehearse(live, specs=SPECS) -> dict:
    """migrate-v2-dry-run: read the workbook once (a backup) and run the
    migration on an in-memory copy only.  The live sheet is only read."""
    from .backup import create_backup
    from .memory_sheets import MemorySheets

    document = create_backup(live)
    memory = MemorySheets.from_backup(document["backup"])
    steps = plan(memory, specs)
    result = {"plan": {s: {k: v for k, v in step.items() if k != "headers_after"}
                       for s, step in steps["sheets"].items()},
              "changes": steps["changes"], "official_sheet_writes": 0}
    if steps["changes"]:
        migrate(memory, specs)
        result["after"] = {s: {"columns": memory.column_counts[s],
                               "layout": next(sp for sp in specs if sp.sheet == s)
                               .layout_of(memory.grids[s][0])[0],
                               "hidden_from": column_letter(min(memory.meta[s]["hidden_columns"])),
                               "conditional_rules": len(memory.meta[s]["rules"])}
                           for s in steps["changes"]}
        result["second_run_changes"] = plan(memory, specs)["changes"]
    return result
