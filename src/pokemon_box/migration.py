"""One-time, verified move from the ホムラ-only layout to the multi-store layout.

Frozen (2026-12-17): this step builds layout v1 (with 中央値) exactly as it
did on 2026-12-11; ``migration_v2`` then converts v1 into the current layout.

BOX価格比較: the 28 existing columns are accepted in any order (they are found
by heading).  The 96 new columns are appended, then every column is moved
(``moveDimension`` carries values, formats and validation with it) into the
order of ``COMPARISON_HEADERS``: A 商品名, B·C 最高値, D..Q two price columns
per store, R·S 中央値, T 商品種別, U 発売日, V 更新日時, W.. hidden internal
columns.  The status colours (stale yellow, error red) and the 最高値 highlight
are recognised, removed and rebuilt for the new positions; any other
conditional format makes the plan refuse.  設定・ログ: 件数急減警告 / エラー詳細 columns are inserted before 備考,
rows are inserted above the run log so every store has a row, and the run
log and 表示順 move intact.  Every step is planned from headings, refused on
any unexpected layout, and verified by reading back that no existing value
changed.  Running it again on a migrated workbook does nothing.
"""
import re

from .sheet_schema import (LOG_PUBLIC_LAST_COLUMN, BOX_SPEC, COMPARISON_COLUMNS_V1 as COMPARISON_COLUMNS,
                           COMPARISON_HEADERS_V1 as COMPARISON_HEADERS, COMPARISON_SHEET,
                           LEGACY_SETTINGS_HEADERS, LOG_HEADERS, LOG_SHEET, MIN_COLUMN_WIDTHS,
                           SETTINGS_HEADERS, VISIBLE_COMPARISON_COUNT_V1 as VISIBLE_COMPARISON_COUNT,
                           column_letter, shop_key)
from .sheet_logging import LAST_ROW
from .shops import GROUP_PREFIXES, SHOPS

# The ホムラ-only layout as it is on the official sheet (2026-12-11).  Any order
# of these 28 headings is accepted.
LEGACY_COMPARISON_HEADERS = [
    "商品名", "最高値（有・未開封）", "最高値（無・カット）", "ホムラ（有・未開封）",
    "ホムラ（無・カット）", "中央値（有・未開封）", "中央値（無・カット）", "商品種別",
    "発売日", "更新日時", "商品ID", "正規化名", "ゲーム種別（内部）", "商品区分（内部）",
] + [h for h in COMPARISON_HEADERS if h.startswith("ホムラ・")]
SPARE_STORE_ROWS = 8
DEFAULT_THRESHOLD = 0.3
STALE_COLOR = {"red": 1, "green": 0.94509804, "blue": 0.7019608}
ERROR_COLOR = {"red": 0.95686275, "green": 0.8, "blue": 0.8}
HIGHLIGHT_FORMAT = {"backgroundColor": {"red": 1, "green": 0.95686275, "blue": 0.7764706},
                    "textFormat": {"bold": True}}
_STATUS_RULE = re.compile(r'^=\$[A-Z]+2="(stale|error)"$')


def _tabs(client) -> dict:
    meta = client.metadata()
    return {s["properties"]["title"]: s["properties"] for s in meta["sheets"]}


def _grid(client, tabs, name) -> list[list[object]]:
    props = tabs[name]["gridProperties"]
    # 設定・ログ: never past column U (the private 当店買取設定 area is V..).
    last = (LOG_PUBLIC_LAST_COLUMN if name == LOG_SHEET and props["columnCount"] > 21
            else column_letter(props["columnCount"] - 1))
    return client.get_values(f"'{name}'!A1:{last}{props['rowCount']}")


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


def _comparison_rules(client) -> list[dict]:
    """Current rules; refuses any rule this migration does not know how to rebuild."""
    sheet = client.get_structure([COMPARISON_SHEET])["sheets"][0]
    rules = sheet.get("conditionalFormats", [])
    for rule in rules:
        condition = rule.get("booleanRule", {}).get("condition", {})
        values = [v.get("userEnteredValue", "") for v in condition.get("values", [])]
        if condition.get("type") == "CUSTOM_FORMULA" and len(values) == 1 \
                and _STATUS_RULE.match(values[0]):
            continue
        if condition.get("type") == "NUMBER_GREATER" and values == ["0"]:
            continue
        raise ValueError(f"unknown conditional format on BOX価格比較: {condition}")
    return rules


def _moves(current: list[str], target: list[str]) -> list[tuple[int, int]]:
    """(from, to) single-column moves that turn ``current + appended`` into ``target``."""
    order = list(current) + [h for h in target if h not in current]
    moves = []
    for i, heading in enumerate(target):
        j = order.index(heading)
        if j != i:
            moves.append((j, i))
            order.insert(i, order.pop(j))
    return moves


def plan(client) -> dict:
    """Describe what ``migrate`` would change; raises on an unknown layout."""
    tabs = _tabs(client)
    comparison = _grid(client, tabs, COMPARISON_SHEET)
    # 設定・ログ is located first (settings_layout): in the new layout only
    # GitHub's blocks are read, and its rows/columns are never inserted.
    from .settings_layout import backup_settings
    # A1 decides (and for the old family A1:B1 plus the 当店買取設定 marker
    # when wider than U): the old grid is read only when it is really old.
    grid = tabs[LOG_SHEET]["gridProperties"]
    settings = backup_settings(client, grid["rowCount"], grid["columnCount"])  # new layout: its rows
    new_layout = settings is not None
    if not new_layout:
        settings = _grid(client, tabs, LOG_SHEET)
    header = comparison[0] if comparison else []
    if BOX_SPEC.store_order_of(header) is not None:
        # Current layout; the store blocks may be in the operator's 店舗表示順.
        comparison_step = None
    elif len(header) == len(LEGACY_COMPARISON_HEADERS) == len(set(header)) \
            and set(header) == set(LEGACY_COMPARISON_HEADERS):
        width = tabs[COMPARISON_SHEET]["gridProperties"]["columnCount"]
        if width != len(header):
            raise ValueError(f"BOX価格比較 has {width} columns; expected {len(header)}")
        rules = _comparison_rules(client)
        comparison_step = {"append": [h for h in COMPARISON_HEADERS if h not in header],
                           "moves": _moves(header, COMPARISON_HEADERS),
                           "rules_replaced": len(rules)}
    else:
        raise ValueError("BOX価格比較 headings match neither the old nor the new layout")

    if new_layout:
        from .sheet_logging import read_layout
        existing = read_layout(client, settings)["stores"]
        missing = [s.label for s in SHOPS if s.label not in existing]
        if missing:
            # New store rows would go into the operator's area (F2:L12 only,
            # row 13 is the separator); never automatic in this layout.
            raise ValueError(f"設定・ログ (new layout) lacks store rows {missing}: "
                             "add them by hand in the store table; not changed")
        return {"comparison": comparison_step, "settings_columns": None,
                "log_row": settings.located.log_row, "insert_rows": 0,
                "new_store_rows": [], "products": len(comparison) - 1,
                "settings_layout": "new"}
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
    if (settings_columns or insert_rows) and \
            tabs[LOG_SHEET]["gridProperties"]["columnCount"] > 21:
        # Inserting rows or columns would shift the private area right of U.
        raise ValueError("設定・ログ has columns right of U (private area): rows/columns "
                         "are not inserted automatically; not changed")
    return {"comparison": comparison_step, "settings_columns": settings_columns,
            "log_row": log_row, "insert_rows": insert_rows,
            "new_store_rows": [s.label for s in missing],
            "products": len(comparison) - 1, "settings_layout": "old"}


def _conditional_rules(sheet_id: int, highlight: dict | None = None) -> list[dict]:
    """最高値 highlight, then yellow (stale) / red (error) for every store price cell."""
    def rule(columns, condition, fmt):
        return {"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [{"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 1000,
                        "startColumnIndex": columns[0], "endColumnIndex": columns[-1] + 1}],
            "booleanRule": {"condition": condition, "format": fmt}}}}

    highest = [COMPARISON_HEADERS.index(COMPARISON_COLUMNS[k])
               for k in ("first_highest", "second_highest")]
    requests = [rule(highest, {"type": "NUMBER_GREATER", "values": [{"userEnteredValue": "0"}]},
                     highlight or HIGHLIGHT_FORMAT)]
    for shop in SHOPS:
        for prefix, _, _ in GROUP_PREFIXES:
            price_col = COMPARISON_HEADERS.index(COMPARISON_COLUMNS[shop_key(shop.shop_id, prefix, "price")])
            status_col = column_letter(COMPARISON_HEADERS.index(
                COMPARISON_COLUMNS[shop_key(shop.shop_id, prefix, "status")]))
            for value, color in (("stale", STALE_COLOR), ("error", ERROR_COLOR)):
                requests.append(rule([price_col], {"type": "CUSTOM_FORMULA", "values": [
                    {"userEnteredValue": f'=${status_col}2="{value}"'}]},
                    {"backgroundColor": color}))
    return requests


def migrate(client, *, enable_stores: tuple[str, ...] = ()) -> dict:
    """Apply ``plan`` and verify.  New store rows start OFF unless listed."""
    steps = plan(client)
    tabs = _tabs(client)
    before_comparison = _by_heading(_grid(client, tabs, COMPARISON_SHEET))
    new_layout = steps.get("settings_layout") == "new"
    if new_layout:
        from .sheet_logging import read_layout
        before_new = read_layout(client)
        before_settings = before_logs = None
    else:
        before_settings = _grid(client, tabs, LOG_SHEET)
        before_logs = before_settings[steps["log_row"] - 1:]
    cid, lid = tabs[COMPARISON_SHEET]["sheetId"], tabs[LOG_SHEET]["sheetId"]

    step = steps["comparison"]
    if step:
        old_rules = _comparison_rules(client)
        highlight = next((r["booleanRule"]["format"] for r in old_rules
                          if r["booleanRule"]["condition"]["type"] == "NUMBER_GREATER"), None)
        used = len(LEGACY_COMPARISON_HEADERS)
        requests = [{"deleteConditionalFormatRule": {"sheetId": cid, "index": i}}
                    for i in reversed(range(len(old_rules)))]
        requests.append({"appendDimension": {"sheetId": cid, "dimension": "COLUMNS",
                                             "length": len(step["append"])}})
        client.batch_update(requests)
        client.batch_update_values([{
            "range": f"'{COMPARISON_SHEET}'!{column_letter(used)}1:"
                     f"{column_letter(used + len(step['append']) - 1)}1",
            "values": [step["append"]]}])
        client.batch_update([{"moveDimension": {
            "source": {"sheetId": cid, "dimension": "COLUMNS", "startIndex": j, "endIndex": j + 1},
            "destinationIndex": i}} for j, i in step["moves"]])
        visible = VISIBLE_COMPARISON_COUNT
        client.batch_update([
            {"updateDimensionProperties": {
                "range": {"sheetId": cid, "dimension": "COLUMNS", "startIndex": 0, "endIndex": visible},
                "properties": {"hiddenByUser": False}, "fields": "hiddenByUser"}},
            {"updateDimensionProperties": {
                "range": {"sheetId": cid, "dimension": "COLUMNS",
                          "startIndex": visible, "endIndex": len(COMPARISON_HEADERS)},
                "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
            *[{"updateDimensionProperties": {
                "range": {"sheetId": cid, "dimension": "COLUMNS",
                          "startIndex": COMPARISON_HEADERS.index(heading),
                          "endIndex": COMPARISON_HEADERS.index(heading) + 1},
                "properties": {"pixelSize": width}, "fields": "pixelSize"}}
              for heading, width in MIN_COLUMN_WIDTHS.items()],
            *_conditional_rules(cid, highlight)])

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
        settings = client.get_values(f"'{LOG_SHEET}'!A1:J{LAST_ROW}")
        log_row = _log_row(settings)
        free = [n for n in range(2, log_row - 1)
                if n > len(settings) or not _filled(settings[n - 1])]
        if len(free) < len(steps["new_store_rows"]):
            raise ValueError("not enough free store rows above the run log")
        data = []
        for n, label in zip(free, steps["new_store_rows"]):
            shop = next(s for s in SHOPS if s.label == label)
            note = shop.settings_note
            row = [label, "ON" if shop.shop_id in enable_stores else "OFF", "", "", "",
                   "未取得", DEFAULT_THRESHOLD, "", "", note]
            data.append({"range": f"'{LOG_SHEET}'!A{n}:J{n}", "values": [row]})
        client.batch_update_values(data)

    # Verification: every pre-existing value is still under the same heading,
    # the run log is intact, and the new layout is recognised.
    tabs = _tabs(client)
    after_rows = _grid(client, tabs, COMPARISON_SHEET)
    if BOX_SPEC.store_order_of(after_rows[0]) is None:
        raise RuntimeError("BOX価格比較 headings differ after migration")
    after = _by_heading(after_rows)
    if len(after) != len(before_comparison):
        raise RuntimeError("BOX価格比較 row count changed during migration")
    for old, new in zip(before_comparison, after):
        for heading, value in old.items():
            if new.get(heading, "") != value:
                raise RuntimeError(f"value moved or changed under {heading}")
    if new_layout:
        # Nothing of 設定・ログ was changed: the store rows and the run log
        # (GitHub's blocks only) must read back exactly as before.
        after_new = read_layout(client)
        if (after_new["stores"] != before_new["stores"]
                or after_new["rows"][after_new["log_row"] - 1:]
                != before_new["rows"][before_new["log_row"] - 1:]):
            raise RuntimeError("設定・ログ changed during migration")
        return steps
    after_settings = client.get_values(f"'{LOG_SHEET}'!A1:J{LAST_ROW}")
    if [str(v) for v in after_settings[0][:len(SETTINGS_HEADERS)]] != SETTINGS_HEADERS:
        raise RuntimeError("設定・ログ headings differ after migration")
    old_stores = _by_heading(before_settings[:steps["log_row"] - 1])
    new_stores = {r["店舗"]: r for r in _by_heading(
        after_settings[:_log_row(after_settings) - 1]) if r.get("店舗")}
    for old in old_stores:
        if old.get("店舗") and any(new_stores[old["店舗"]].get(h, "") != v
                                   for h, v in old.items() if h in SETTINGS_HEADERS):
            raise RuntimeError(f"store settings changed: {old['店舗']}")
    if "表示順" not in [str(v) for v in client.get_values(f"'{LOG_SHEET}'!A1:{LOG_PUBLIC_LAST_COLUMN}1")[0]]:
        raise RuntimeError("表示順 setting lost")
    new_log = after_settings[_log_row(after_settings) - 1:]
    if [r[:6] for r in new_log] != [r[:6] for r in before_logs]:
        raise RuntimeError("run log changed during migration")
    return steps
