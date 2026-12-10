"""One-time, verified move from the ホムラ-only layout to the multi-store layout.

BOX価格比較: two price columns per new store are inserted right after the
ホムラ columns (Sheets shifts existing cells, formulas and conditional
formats); the new stores' provenance columns are appended on the right and
hidden.  設定・ログ: 件数急減警告 / エラー詳細 columns are inserted before 備考,
rows are inserted above the run log so every store has a row, and the run
log and 表示順 move intact.  Every step is planned from headings, refused on
any unexpected layout, and verified by reading back that no existing value
changed.  Running it again on a migrated workbook does nothing.
"""
from .sheet_schema import (COMPARISON_COLUMNS, COMPARISON_HEADERS, COMPARISON_SHEET,
                           LEGACY_SETTINGS_HEADERS, LOG_HEADERS, LOG_SHEET,
                           SETTINGS_HEADERS, VISIBLE_COMPARISON_COUNT, column_letter,
                           shop_key)
from .shops import GROUP_PREFIXES, SHOPS

LEGACY_COMPARISON_HEADERS = [label for key, label in COMPARISON_COLUMNS.items()
                             if not any(key.startswith(s.shop_id + "_")
                                        for s in SHOPS if s.shop_id != "homura")]
SPARE_STORE_ROWS = 8
DEFAULT_THRESHOLD = 0.3
STALE_COLOR = {"red": 1, "green": 0.94509804, "blue": 0.7019608}
ERROR_COLOR = {"red": 0.95686275, "green": 0.8, "blue": 0.8}


def _tabs(client) -> dict:
    meta = client.metadata()
    return {s["properties"]["title"]: s["properties"] for s in meta["sheets"]}


def _grid(client, tabs, name) -> list[list[object]]:
    props = tabs[name]["gridProperties"]
    return client.get_values(f"'{name}'!A1:{column_letter(props['columnCount'] - 1)}"
                             f"{props['rowCount']}")


def _by_heading(rows: list[list[object]]) -> list[dict[str, object]]:
    header = rows[0]
    return [{h: (row[i] if i < len(row) else "") for i, h in enumerate(header) if h}
            for row in rows[1:]]


def _log_row(rows: list[list[object]]) -> int:
    hits = [n for n, row in enumerate(rows, 1) if [str(v) for v in row[:6]] == LOG_HEADERS]
    if len(hits) != 1:
        raise ValueError("run log heading must appear exactly once")
    return hits[0]


def _filled(row: list[object]) -> bool:
    return any(value not in ("", None) for value in row[:len(SETTINGS_HEADERS)])


def plan(client) -> dict:
    """Describe what ``migrate`` would change; raises on an unknown layout."""
    tabs = _tabs(client)
    comparison = _grid(client, tabs, COMPARISON_SHEET)
    settings = _grid(client, tabs, LOG_SHEET)
    header = comparison[0] if comparison else []
    if header == COMPARISON_HEADERS:
        comparison_step = None
    elif header == LEGACY_COMPARISON_HEADERS:
        insert_at = header.index(COMPARISON_COLUMNS["homura_second_price"]) + 1
        new_visible = COMPARISON_HEADERS[insert_at:VISIBLE_COMPARISON_COUNT - 1]
        new_hidden = COMPARISON_HEADERS[len(header) + len(new_visible):]
        comparison_step = {"insert_at": insert_at, "visible": new_visible,
                           "hidden": new_hidden}
    else:
        raise ValueError("BOX価格比較 headings match neither the old nor the new layout")

    first = [str(v) for v in settings[0]] if settings else []
    if first[:len(SETTINGS_HEADERS)] == SETTINGS_HEADERS:
        settings_columns = None
    elif first[:len(LEGACY_SETTINGS_HEADERS)] == LEGACY_SETTINGS_HEADERS:
        settings_columns = {"insert_at": LEGACY_SETTINGS_HEADERS.index("備考"),
                            "headings": ["件数急減警告", "エラー詳細"]}
    else:
        raise ValueError("設定・ログ headings match neither the old nor the new layout")
    log_row = _log_row(settings)
    label_col = 0
    existing = [row[label_col] for row in settings[1:log_row - 1] if row and row[label_col]]
    missing = [s for s in SHOPS if s.label not in existing]
    needed_log_row = 2 + len(SHOPS) + SPARE_STORE_ROWS
    insert_rows = max(0, needed_log_row - log_row)
    # Checked before any change so a refusal never leaves a half-migrated sheet.
    occupied = sum(1 for row in settings[1:log_row - 1] if _filled(row))
    slots = (log_row + insert_rows) - 3  # rows 2 .. (log row - 2); one blank spacer
    if occupied + len(missing) > slots:
        raise ValueError("not enough free store rows above the run log")
    return {"comparison": comparison_step, "settings_columns": settings_columns,
            "log_row": log_row, "insert_rows": insert_rows,
            "new_store_rows": [s.label for s in missing],
            "products": len(comparison) - 1}


def _conditional_rules(sheet_id: int) -> list[dict]:
    """Yellow for stale and red for error on each new store's price cells."""
    requests = []
    for shop in SHOPS:
        if shop.shop_id == "homura":
            continue
        for prefix, _, _ in GROUP_PREFIXES:
            price_col = COMPARISON_HEADERS.index(COMPARISON_COLUMNS[shop_key(shop.shop_id, prefix, "price")])
            status_col = column_letter(COMPARISON_HEADERS.index(
                COMPARISON_COLUMNS[shop_key(shop.shop_id, prefix, "status")]))
            for value, color in (("stale", STALE_COLOR), ("error", ERROR_COLOR)):
                requests.append({"addConditionalFormatRule": {"index": 0, "rule": {
                    "ranges": [{"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 1000,
                                "startColumnIndex": price_col, "endColumnIndex": price_col + 1}],
                    "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [
                        {"userEnteredValue": f'=${status_col}2="{value}"'}]},
                        "format": {"backgroundColor": color}}}}})
    return requests


def migrate(client, *, enable_stores: tuple[str, ...] = ()) -> dict:
    """Apply ``plan`` and verify.  New store rows start OFF unless listed."""
    steps = plan(client)
    tabs = _tabs(client)
    before_comparison = _by_heading(_grid(client, tabs, COMPARISON_SHEET))
    before_settings = _grid(client, tabs, LOG_SHEET)
    before_logs = before_settings[steps["log_row"] - 1:]
    cid, lid = tabs[COMPARISON_SHEET]["sheetId"], tabs[LOG_SHEET]["sheetId"]

    step = steps["comparison"]
    if step:
        width = tabs[COMPARISON_SHEET]["gridProperties"]["columnCount"]
        used = len(LEGACY_COMPARISON_HEADERS)
        if width != used:
            raise ValueError(f"BOX価格比較 has {width} columns; expected {used}")
        requests = [
            {"insertDimension": {"range": {"sheetId": cid, "dimension": "COLUMNS",
                                           "startIndex": step["insert_at"],
                                           "endIndex": step["insert_at"] + len(step["visible"])},
                                 "inheritFromBefore": True}},
            {"appendDimension": {"sheetId": cid, "dimension": "COLUMNS",
                                 "length": len(step["hidden"])}},
        ]
        client.batch_update(requests)
        hidden_start = used + len(step["visible"])
        client.batch_update_values([
            {"range": f"'{COMPARISON_SHEET}'!{column_letter(step['insert_at'])}1:"
                      f"{column_letter(step['insert_at'] + len(step['visible']) - 1)}1",
             "values": [step["visible"]]},
            {"range": f"'{COMPARISON_SHEET}'!{column_letter(hidden_start)}1:"
                      f"{column_letter(hidden_start + len(step['hidden']) - 1)}1",
             "values": [step["hidden"]]},
        ])
        client.batch_update([
            {"updateDimensionProperties": {
                "range": {"sheetId": cid, "dimension": "COLUMNS",
                          "startIndex": hidden_start,
                          "endIndex": hidden_start + len(step["hidden"])},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
            *_conditional_rules(cid)])

    if steps["settings_columns"]:
        sc = steps["settings_columns"]
        client.batch_update([{"insertDimension": {"range": {
            "sheetId": lid, "dimension": "COLUMNS", "startIndex": sc["insert_at"],
            "endIndex": sc["insert_at"] + len(sc["headings"])}, "inheritFromBefore": True}}])
        client.batch_update_values([{
            "range": f"'{LOG_SHEET}'!{column_letter(sc['insert_at'])}1:"
                     f"{column_letter(sc['insert_at'] + 1)}1",
            "values": [sc["headings"]]}])
    if steps["insert_rows"]:
        start = steps["log_row"] - 1
        client.batch_update([{"insertDimension": {"range": {
            "sheetId": lid, "dimension": "ROWS", "startIndex": start,
            "endIndex": start + steps["insert_rows"]}, "inheritFromBefore": True}}])
    if steps["new_store_rows"]:
        settings = client.get_values(f"'{LOG_SHEET}'!A1:J1000")
        log_row = _log_row(settings)
        free = [n for n in range(2, log_row - 1)
                if n > len(settings) or not _filled(settings[n - 1])]
        if len(free) < len(steps["new_store_rows"]):
            raise ValueError("not enough free store rows above the run log")
        data = []
        for n, label in zip(free, steps["new_store_rows"]):
            shop = next(s for s in SHOPS if s.label == label)
            note = (f"保留: {shop.hold_reason}" if not shop.collector
                    else "手動実行のみ。ONで取得対象")
            row = [label, "ON" if shop.shop_id in enable_stores else "OFF", "", "", "",
                   "未取得", DEFAULT_THRESHOLD, "", "", note]
            data.append({"range": f"'{LOG_SHEET}'!A{n}:J{n}", "values": [row]})
        client.batch_update_values(data)

    # Verification: every pre-existing value is still under the same heading,
    # the run log is intact, and the new layout is recognised.
    tabs = _tabs(client)
    after_rows = _grid(client, tabs, COMPARISON_SHEET)
    if after_rows[0] != COMPARISON_HEADERS:
        raise RuntimeError("BOX価格比較 headings differ after migration")
    after = _by_heading(after_rows)
    if len(after) != len(before_comparison):
        raise RuntimeError("BOX価格比較 row count changed during migration")
    for old, new in zip(before_comparison, after):
        for heading, value in old.items():
            if new.get(heading, "") != value:
                raise RuntimeError(f"value moved or changed under {heading}")
    after_settings = client.get_values(f"'{LOG_SHEET}'!A1:J1000")
    if [str(v) for v in after_settings[0][:len(SETTINGS_HEADERS)]] != SETTINGS_HEADERS:
        raise RuntimeError("設定・ログ headings differ after migration")
    old_stores = _by_heading(before_settings[:steps["log_row"] - 1])
    new_stores = {r["店舗"]: r for r in _by_heading(
        after_settings[:_log_row(after_settings) - 1]) if r.get("店舗")}
    for old in old_stores:
        if old.get("店舗") and any(new_stores[old["店舗"]].get(h, "") != v
                                   for h, v in old.items()):
            raise RuntimeError(f"store settings changed: {old['店舗']}")
    if "表示順" not in [str(v) for v in client.get_values(f"'{LOG_SHEET}'!A1:Z1")[0]]:
        raise RuntimeError("表示順 setting lost")
    new_log = after_settings[_log_row(after_settings) - 1:]
    if [r[:6] for r in new_log] != [r[:6] for r in before_logs]:
        raise RuntimeError("run log changed during migration")
    return steps
