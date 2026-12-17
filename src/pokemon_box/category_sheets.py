"""Add the comparison sheets of the added categories (5-sheet layout, plan B).

BOX価格比較, 商品マスタ and 設定・ログ are never touched here: only a missing
ポケカセット価格比較 / ワンピBOX価格比較 is created, with the same layout
rules as BOX価格比較 (layout v2: frozen heading row and name column, the
当店買取 heading(s) after 商品名 with rows 2.. left to the operator's formula,
visible columns up to the last store, 最高値 and internal columns hidden on
the right, store price columns 150px, the 最高値 highlight and yellow/red
cells for stale/error prices).  A sheet that already exists must have exactly
the expected headings (v2, or v1 until migrate-v2); it is left as it is.
"""
from .migration_v2 import OWN_WIDTH, comparison_rules
from .sheet_schema import CATEGORY_SPECS, COMPARISON_SHEET, column_letter, shop_key
from .shops import SHOPS

ROWS = 1000
PRICE_WIDTH = 150


def plan(client, specs=CATEGORY_SPECS) -> dict:
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    if COMPARISON_SHEET not in tabs:
        raise ValueError(f"required sheet is missing: {COMPARISON_SHEET}")
    create, present = [], []
    for spec in specs:
        if spec.sheet not in tabs:
            create.append(spec.sheet)
            continue
        width = tabs[spec.sheet]["gridProperties"]["columnCount"]
        header = client.get_values(f"'{spec.sheet}'!A1:{column_letter(width - 1)}1")
        if not header or spec.store_order_of(header[0]) is None:
            raise ValueError(f"{spec.sheet} exists with other headings; not changed")
        present.append(spec.sheet)
    return {"create": create, "present": present}


def add_category_sheets(client, specs=CATEGORY_SPECS) -> dict:
    """Create missing category sheets and verify them; returns what was done."""
    steps = plan(client, specs)
    box = next(s["properties"] for s in client.metadata()["sheets"]
               if s["properties"]["title"] == COMPARISON_SHEET)
    frozen_cols = box["gridProperties"].get("frozenColumnCount", 0)
    created = []
    for spec in specs:
        if spec.sheet not in steps["create"]:
            continue
        headers = spec.headers
        client.batch_update([{"addSheet": {"properties": {
            "title": spec.sheet, "gridProperties": {
                "rowCount": ROWS, "columnCount": len(headers),
                "frozenRowCount": 1, "frozenColumnCount": frozen_cols}}}}])
        sheet_id = next(s["properties"]["sheetId"] for s in client.metadata()["sheets"]
                        if s["properties"]["title"] == spec.sheet)
        client.batch_update_values([{
            "range": f"'{spec.sheet}'!A1:{column_letter(len(headers) - 1)}1",
            "values": [headers]}])
        # Same rule as BOX価格比較 (MIN_COLUMN_WIDTHS): stores after ホムラ at 150px.
        prices = [headers.index(spec.columns[shop_key(s.shop_id, p, "price")])
                  for s in SHOPS[1:] for p in spec.prefixes]
        client.batch_update([
            {"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                            "fields": "userEnteredFormat.textFormat.bold"}},
            {"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                          "startIndex": spec.visible_count, "endIndex": len(headers)},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
            *[{"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                          "startIndex": c, "endIndex": c + 1},
                "properties": {"pixelSize": PRICE_WIDTH}, "fields": "pixelSize"}}
              for c in prices],
            *[{"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                          "startIndex": c, "endIndex": c + 1},
                "properties": {"pixelSize": OWN_WIDTH}, "fields": "pixelSize"}}
              for c in range(1, 1 + len(spec.own_headings))],
            *comparison_rules(sheet_id, spec, headers)])
        client.format_number_columns(sheet_id, [headers.index(spec.columns[k])
                                                for k in spec.price_fields]
                                     + list(range(1, 1 + len(spec.own_headings))), ROWS,
                                     date_columns=(headers.index(spec.columns["release_date"]),))
        created.append(spec.sheet)
    after = plan(client, specs)
    if after["create"]:
        raise RuntimeError(f"category sheets not created: {after['create']}")
    return {"created": created, "already_present": steps["present"]}
