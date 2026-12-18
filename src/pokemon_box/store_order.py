"""Store display order (店舗表示順) shared by the three comparison sheets.

The operator sets an integer per store in the 店舗表示順 column of 設定・ログ,
right of the store table (old layout: K, right of 備考; new layout: L, right
of 取得状態 — ``settings_layout``; the product order setting 表示順 in row 1
is a different setting and is not touched).  ON/OFF and the display order are
independent: a store that is OFF keeps its columns.

Applying an order moves only the visible store price columns of BOX価格比較,
ポケカセット価格比較 and ワンピBOX価格比較.  A store's price groups move as one
block (有・未開封 / 無・カット, or テープ未カット / テープカット stay next to
each other).  Internal columns (取得日時, 取得元URL, 状態, エラー …) are
hidden on the right and never move, and every program reads columns by their
heading, so prices and their internal information cannot drift apart.

Columns are moved whole (moveDimension): no value is rewritten.  Before and
after, every column is compared by heading; the conditional formats are
checked so that each store price cell is still coloured by its own store's
状態 column.

An invalid setting (blank, not a whole number ≥ 1, duplicated, missing store
row) is reported as a warning and the sheets keep their current order, which
is the last valid order applied.
"""
from __future__ import annotations

import re

from .settings_layout import NEW, NEW_SEPARATOR_ROW, check_writes
from .sheet_logging import read_layout
from .sheet_schema import LOG_SHEET, SPECS, ComparisonSpec, column_letter, is_sheet_owned, shop_key
from .shops import SHOPS

STORE_ORDER_HEADER = "店舗表示順"
STORE_ORDER_COLUMN = 10  # old layout: K, the first free column after 備考 (J)
# The order the sheets have today (SHOPS order).  Used as the initial values
# so that adding the setting changes nothing on screen.
CURRENT_ORDER = tuple(shop.shop_id for shop in SHOPS)
# The order the operator asked for; one edit of the numbers applies it.
REQUESTED_ORDER = ("homura", "hokusai", "masai", "lounge", "maison", "bancho", "daruma_nagano")


class StoreOrderError(RuntimeError):
    """The sheet cannot be reordered safely; nothing was moved."""


def _setting_column(row1: list) -> int | None:
    hits = [n for n, v in enumerate(row1) if str(v).strip() == STORE_ORDER_HEADER]
    if len(hits) > 1:
        raise ValueError("店舗表示順 heading appears more than once")
    return hits[0] if hits else None


def _as_order_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, float) and value.is_integer() and value >= 1:
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*[1-9][0-9]*\s*", value):
        return int(value)
    return None


def read_store_order(client, layout: dict | None = None) -> dict:
    """{"configured", "order" (shop IDs or None), "warnings", "values"}.

    ``order`` is None when the setting is absent or invalid: the caller then
    leaves every sheet in its current order.  ``layout``: ``read_layout``
    already read by the caller (a run uses the settings it started with,
    like 表示順 and 取得ON/OFF); None: read now."""
    # One read: the store rows, 店舗表示順 and the log heading (only
    # GitHub's blocks of 設定・ログ, located by heading).
    if layout is None:
        layout = read_layout(client)
    rows = layout["rows"]
    if layout["located"].order_problem:
        raise ValueError(layout["located"].order_problem)
    column = layout["located"].order_column
    if column is None:
        return {"configured": False, "order": None, "warnings": [], "values": {}}
    warnings, values, numbers = [], {}, {}
    for shop in SHOPS:
        if shop.label not in layout["stores"]:
            warnings.append(f"{shop.label}: 設定・ログに店舗の行がありません")
            continue
        row_number, _ = layout["stores"][shop.label]
        row = rows[row_number - 1] if row_number - 1 < len(rows) else []
        raw = row[column] if column < len(row) else ""
        values[shop.label] = raw
        number = _as_order_number(raw)
        if raw in ("", None):
            warnings.append(f"{shop.label}: 店舗表示順が空欄です")
        elif number is None:
            warnings.append(f"{shop.label}: 店舗表示順「{raw}」は1以上の整数ではありません")
        else:
            numbers[shop.shop_id] = number
    seen: dict[int, list[str]] = {}
    for shop in SHOPS:
        if shop.shop_id in numbers:
            seen.setdefault(numbers[shop.shop_id], []).append(shop.label)
    for number, labels in sorted(seen.items()):
        if len(labels) > 1:
            warnings.append(f"店舗表示順 {number} が重複しています: {'・'.join(labels)}")
    if warnings:
        return {"configured": True, "order": None, "warnings": warnings, "values": values}
    order = tuple(sorted(numbers, key=numbers.get))
    return {"configured": True, "order": order, "warnings": [], "values": values}


def add_store_order_setting(client, order=CURRENT_ORDER) -> dict:
    """Write the 店舗表示順 heading and one number per store into the column
    right of the store table (old layout K, new layout L).

    Only empty cells are written; an existing setting is left as it is.
    Every cell of that column from row 1 down to the last store row (old
    layout: the row above the run log; new layout: row 13, the separator
    before the private rate table) must be empty, or nothing is written."""
    layout = read_layout(client)
    located = layout["located"]
    if located.order_problem:
        raise ValueError(f"{located.order_problem}; 店舗表示順 not added")
    if located.order_column is not None:
        return {"added": False, "column": column_letter(located.order_column)}
    target = located.order_target
    rows = layout["rows"]
    col = column_letter(target)
    last = (NEW_SEPARATOR_ROW - 1 if located.kind == NEW else layout["log_row"] - 1)
    for n in range(1, last + 1):
        row = rows[n - 1] if n - 1 < len(rows) else []
        if target < len(row) and row[target] not in ("", None):
            raise ValueError(f"{LOG_SHEET}!{col}{n} is not empty; 店舗表示順 not added")
    missing = [s.label for s in SHOPS if s.label not in layout["stores"]]
    if missing:
        raise ValueError(f"store rows missing in {LOG_SHEET}: {missing}")
    rank = {shop_id: n for n, shop_id in enumerate(order, start=1)}
    data = [{"range": f"'{LOG_SHEET}'!{col}1", "values": [[STORE_ORDER_HEADER]]}]
    for shop in SHOPS:
        row_number, _ = layout["stores"][shop.label]
        data.append({"range": f"'{LOG_SHEET}'!{col}{row_number}",
                     "values": [[rank[shop.shop_id]]]})
    check_writes(located, data)
    client.batch_update_values(data)
    check = read_store_order(client)
    if check["order"] != tuple(order):
        raise RuntimeError(f"店舗表示順 read-back differs: {check}")
    return {"added": True, "column": col, "column_index": target, "order": list(order)}


def _grid(client, spec: ComparisonSpec, props: dict | None = None) -> tuple[dict, list[list]]:
    """``props``: sheet properties already read in this step (column moves
    do not change them)."""
    if props is None:
        props = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    grid = props[spec.sheet]["gridProperties"]
    rows = client.get_values(f"'{spec.sheet}'!A1:{column_letter(grid['columnCount'] - 1)}"
                             f"{grid['rowCount']}")
    return props[spec.sheet], rows


def _columns_by_heading(rows: list[list]) -> dict[str, list]:
    """Every column by heading, except the sheet-owned 当店買取 columns (their
    formula values are the sheet's; the columns themselves never move)."""
    header = [str(h) for h in rows[0]]
    out = {}
    for c, heading in enumerate(header):
        if is_sheet_owned(heading):
            continue
        column = [row[c] if c < len(row) else "" for row in rows[1:]]
        while column and column[-1] in ("", None):
            column.pop()
        out[heading] = column
    return out


def _check_formats(client, spec: ComparisonSpec, header: list[str],
                   sheet: dict | None = None) -> list[str]:
    """Each stale/error rule on a store price cell must read that store's own
    状態 column for the same price group.  ``sheet``: its structure, read
    after the move (None: read now)."""
    if sheet is None:
        sheet = client.get_structure([spec.sheet])["sheets"][0]
    owner = {}
    for shop in SHOPS:
        for prefix in spec.prefixes:
            price = spec.columns[shop_key(shop.shop_id, prefix, "price")]
            status = spec.columns[shop_key(shop.shop_id, prefix, "status")]
            owner[header.index(price)] = column_letter(header.index(status))
    problems = []
    for rule in sheet.get("conditionalFormats", []):
        condition = rule.get("booleanRule", {}).get("condition", {})
        if condition.get("type") != "CUSTOM_FORMULA":
            continue
        formula = condition["values"][0]["userEnteredValue"]
        for rng in rule["ranges"]:
            # The API leaves out zero values (a range starting at column A).
            for c in range(rng.get("startColumnIndex", 0), rng.get("endColumnIndex", len(header))):
                if c in owner and f"${owner[c]}2" not in formula:
                    problems.append(f"{header[c]}: {formula}")
    return problems


def apply_store_order(client, spec: ComparisonSpec, order: tuple[str, ...],
                      props: dict | None = None, *, formats_later: list | None = None) -> dict:
    """Move the visible store blocks of one sheet into ``order``.

    ``props``: {title: sheet properties} from this step's metadata read.
    ``formats_later``: a list; the conditional-format check of a moved
    sheet is appended to it instead of run here (``_check_moved_formats``
    then reads the rules of every moved sheet in one request)."""
    props, rows = _grid(client, spec, props)
    if not rows:
        raise StoreOrderError(f"{spec.sheet} is empty")
    header = [str(h) for h in rows[0]]
    found = spec.layout_of(header)  # layout v2, or v1 until migrate-v2
    if found is None:
        raise StoreOrderError(f"{spec.sheet}: headings are not the expected layout")
    layout, current = found
    if current == tuple(order):
        return {"sheet": spec.sheet, "changed": False, "moves": 0}
    before = _columns_by_heading(rows)
    first, width = spec.store_block_of(layout)
    requests, cur = [], list(current)
    for i, shop_id in enumerate(order):
        j = cur.index(shop_id)
        if j == i:
            continue
        requests.append({"moveDimension": {
            "source": {"sheetId": props["sheetId"], "dimension": "COLUMNS",
                       "startIndex": first + j * width, "endIndex": first + (j + 1) * width},
            "destinationIndex": first + i * width}})
        cur.insert(i, cur.pop(j))
    client.batch_update(requests)
    _, after_rows = _grid(client, spec, {spec.sheet: props})
    after_header = [str(h) for h in after_rows[0]]
    problems = []
    if spec.layout_of(after_header) != (layout, tuple(order)):
        problems.append("headings")
    if _columns_by_heading(after_rows) != before:
        problems.append("values moved apart from their headings")
    if formats_later is None:
        problems += _check_formats(client, spec, after_header)
    if problems:
        raise StoreOrderError(f"{spec.sheet}: 列は移動済みですが確認に失敗しました: {problems[:5]}")
    result = {"sheet": spec.sheet, "changed": True, "moves": len(requests),
              "from": list(current), "to": list(order)}
    if formats_later is not None:
        formats_later.append((spec, after_header))
    return result


def _check_moved_formats(client, moved: list, result: dict) -> None:
    """The format check of every moved sheet, with one structure read."""
    if not moved:
        return
    try:
        sheets = {s["properties"]["title"]: s
                  for s in client.get_structure([spec.sheet for spec, _ in moved])["sheets"]}
    except Exception as exc:
        for spec, _ in moved:
            result["sheets"].pop(spec.sheet, None)
            result["errors"][spec.sheet] = f"{type(exc).__name__}: {exc}"
        return
    for spec, header in moved:
        try:
            problems = _check_formats(client, spec, header, sheets[spec.sheet])
        except Exception as exc:
            problems = [f"{type(exc).__name__}: {exc}"]
        if problems:
            result["sheets"].pop(spec.sheet, None)
            result["errors"][spec.sheet] = (
                f"StoreOrderError: {spec.sheet}: 列は移動済みですが確認に失敗しました: {problems[:5]}")


def apply_configured_order(client, specs=SPECS, known_orders: dict | None = None, *,
                           layout: dict | None = None, props: dict | None = None) -> dict:
    """Read 店舗表示順 and apply it to every comparison sheet that exists.

    Never raises for a bad setting: it returns the warnings and moves nothing.
    A sheet that cannot be reordered is reported and the others still are.

    ``known_orders``: {sheet: store order} read back by this run right after
    its own write.  A sheet already in the configured order is left without
    another read (nothing is moved, so nothing can be overwritten); any other
    sheet is read and checked in full before and after the move.

    ``layout``: the run's ``read_layout`` (店舗表示順 as the run started);
    ``props``: {title: sheet properties} read after this run's writes (or a
    function returning them, called only when a sheet must be moved)."""
    try:
        setting = read_store_order(client, layout)
    except Exception as exc:  # e.g. the heading written twice
        setting = {"configured": True, "order": None, "values": {},
                   "warnings": [f"店舗表示順を読めません: {exc}"]}
    result = {"configured": setting["configured"], "warnings": setting["warnings"],
              "order": list(setting["order"] or []), "sheets": {}, "errors": {}}
    if setting["order"] is None:
        return result
    known = {sheet: tuple(order) for sheet, order in (known_orders or {}).items()}
    pending = [spec for spec in specs if known.get(spec.sheet) != setting["order"]]
    for spec in specs:
        if spec not in pending:
            result["sheets"][spec.sheet] = {"sheet": spec.sheet, "changed": False, "moves": 0}
    if callable(props):  # read only when a sheet must be moved
        props = props() if pending else {}
    if props is None:
        props = ({s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
                 if pending else {})
    moved: list = []
    for spec in pending:
        if spec.sheet not in props:
            continue
        try:
            result["sheets"][spec.sheet] = apply_store_order(client, spec, setting["order"], props,
                                                             formats_later=moved)
        except Exception as exc:
            result["errors"][spec.sheet] = f"{type(exc).__name__}: {exc}"
    _check_moved_formats(client, moved, result)
    return result


def apply_display_settings(client, specs=SPECS) -> dict:
    """Manual run without collecting prices: store order, then product order
    (表示順) on every comparison sheet that exists.

    An invalid 表示順 falls back (warning in ``sort``); one sheet that cannot
    be sorted never stops the others (``product_errors``)."""
    from .export import sort_comparison

    stores = apply_configured_order(client, specs)
    titles = {s["properties"]["title"] for s in client.metadata()["sheets"]}
    products, errors, sort = {}, {}, {}
    for spec in specs:
        if spec.sheet not in titles:
            continue
        try:
            result = sort_comparison(client, spec)
        except Exception as exc:
            errors[spec.sheet] = f"{type(exc).__name__}: {exc}"
            continue
        sort = sort or result.pop("sort", {})
        result.pop("sort", None)
        products[spec.sheet] = result
    return {"stores": stores, "products": products, "product_errors": errors, "sort": sort}
