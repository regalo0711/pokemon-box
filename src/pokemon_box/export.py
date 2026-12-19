"""Publish raw prices of any registered store without moving rows or manual data.

Each store run updates only that store's columns.  Stores that were not run
(OFF, on hold, or crashed before collection) keep every cell unchanged.
Product identity comes from 商品マスタ; existing product IDs are never
rewritten, and a fuzzy title that fits more than one product is left out
instead of being merged.
"""
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import math
import re

from collectors.common import MAX_PRICE

from .models import (FetchStatus, PriceGroup, PriceRecord, comparison_condition,
                     output_group)
from .normalize import loose_match_key, normalize_condition, normalize_name
from .safety import validate_batch
from .sheet_schema import (LOG_PUBLIC_LAST_COLUMN, BOX_SPEC, COMPARISON_COLUMNS, COMPARISON_SHEET, LOG_SHEET,
                           MASTER_COLUMNS, MASTER_SHEET, SORT_OPTIONS,
                           SORT_SETTING_HEADER, column_letter, display_time,
                           header_index, product_label, published_display_name,
                           ComparisonSpec, is_sheet_owned, seven_day_key, shop_key)
from .sheets import get_many
from .shops import GROUP_PREFIXES, SHOP_BY_ID, SHOPS

GROUP_PREFIX = {PriceGroup.FIRST: "first", PriceGroup.SECOND: "second"}
CATEGORY_LABELS = {"first": "シュリンクあり", "second": "シュリンクなし"}
PRICE_FIELDS = BOX_SPEC.price_fields


def product_id(game: str, kind: str, name: str) -> str:
    """Stable ID of a product's normalized name.  The prefix is historical."""
    key = "\x1f".join((game, kind, name))
    return "homura-" + sha256(key.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ShopRun:
    """One store's collection outcome handed to ``publish_prices``.

    ``failures`` is keyed by the raw condition label of a failed scope.
    """
    shop_id: str
    records: list[PriceRecord]
    failures: dict[str, str] = field(default_factory=dict)
    attempted_at: datetime | None = None


@dataclass
class PublishReport:
    records: int = 0
    products: int = 0
    new_products: int = 0
    unupdated_products: int = 0
    moved_rows: int = 0
    matched: dict[str, int] = field(default_factory=dict)
    unmatched: dict[str, list[str]] = field(default_factory=dict)
    ambiguous: dict[str, list[str]] = field(default_factory=dict)
    excluded: dict[str, list[str]] = field(default_factory=dict)
    store_errors: dict[str, str] = field(default_factory=dict)
    # Per store: 取得 / 照合 / 有効価格 / 状態不明 / 未照合 / 安全上限除外 /
    # その他除外 of this sheet (see ``count_breakdown``).
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    sort: dict = field(default_factory=dict)       # 表示順 used and any warning
    # Layout v3 only: 7日前価格 cells written with a value / left blank
    # (counts only, never a price) and any warning.
    seven_day: dict = field(default_factory=dict)
    stopped: int = 0                               # OFF-store prices set aside
    expired: int = 0                               # SNS prices past their TTL cleared
    # One entry per collected record: how it was matched and whether its
    # price is compared.  Saved as 照合後データ; not printed in the run log.
    resolution: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def writable_columns(header: list, spec: ComparisonSpec) -> list[bool]:
    """Per column of row 1: may GitHub write rows >= 2 of it?

    Only the headings GitHub owns (``spec.columns``, the layout-v3
    7日前価格 columns, plus the v1 中央値 columns that still move with their
    rows until migrate-v2): a 当店買取 (sheet-owned formula) column, or any
    heading GitHub does not know, is never written, cleared, compared or
    moved."""
    known = (set(spec.columns.values()) | spec.legacy_headings
             | set(spec.seven_day_columns.values()))
    return [str(h) in known and not is_sheet_owned(str(h)) for h in header]


def _masked(row: list, writable: list[bool]) -> list:
    """The row with every column GitHub does not write blanked (for checks)."""
    return [value if ok else "" for value, ok in zip(row, writable)]


def _row_updates(sheet: str, row_number: int, row: list, writable: list[bool]) -> list[dict]:
    """One range per run of writable columns of a row (all in the same
    values:batchUpdate call, so no extra request)."""
    out, start = [], None
    for c in range(len(row) + 1):
        ok = c < len(row) and writable[c]
        if ok and start is None:
            start = c
        elif not ok and start is not None:
            out.append({"range": f"'{sheet}'!{column_letter(start)}{row_number}:"
                                 f"{column_letter(c - 1)}{row_number}",
                        "values": [row[start:c]]})
            start = None
    return out


# Same text as sns_ocr.publish.EXPIRED_ISSUE (the SNS job's 期限切れ除外), so
# both paths leave identical cells.  Not imported: the official pipeline never
# imports sns_ocr (a test checks the two stay equal).
EXPIRED_ISSUE = "SNS価格の有効期限切れ（24時間超）。価格履歴には残る"


def _validity_start(value) -> datetime | None:
    """取得日時 of a cell as an aware datetime; missing, unparsable or
    timezone-less -> None (treated as expired)."""
    if isinstance(value, datetime):
        t = value
    elif isinstance(value, str) and value.strip():
        try:
            t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return t if t.tzinfo is not None and t.utcoffset() is not None else None


def price_expired(shop_id: str, fetched_at, now: datetime) -> bool:
    """True when a store with ``price_ttl_hours`` has a price whose 取得日時
    (validity start) is missing, unreadable or older than ``now - TTL``."""
    ttl = SHOP_BY_ID[shop_id].price_ttl_hours
    if ttl is None:
        return False
    start = _validity_start(fetched_at)
    return start is None or now - start > timedelta(hours=ttl)


def compare_store_columns(row: list[object], headings: list[str],
                          game: str, kind: str, spec: ComparisonSpec = BOX_SPEC,
                          *, now: datetime | None = None) -> dict[str, object]:
    """最高値 of each price group: only successful prices with the same exact
    condition.

    Stale, error, suspended, unlisted and unknown-condition cells are left out,
    and so is any price at or above the safety cap (it stays in the cell's raw
    data, never in 最高値).  With ``now``, a price of a store with
    ``price_ttl_hours`` whose 取得日時 is past its TTL (or unreadable) is left
    out too."""
    indexes = header_index(headings, spec.columns)
    result = {}
    for group, prefix in GROUP_PREFIX.items():
        if prefix not in spec.prefixes:
            continue
        prices, conditions = [], set()
        for shop in SHOPS:
            def cell(field_name):
                i = indexes[shop_key(shop.shop_id, prefix, field_name)]
                return row[i] if i < len(row) else ""
            if cell("status") != FetchStatus.SUCCESS:
                continue
            if now is not None and price_expired(shop.shop_id, cell("fetched_at"), now):
                continue
            raw_condition = cell("raw_condition")
            condition = normalize_condition(raw_condition)
            if output_group(game, kind, condition, raw_condition, shop.shop_id) != group:
                continue
            price = cell("price")
            if type(price) is not int or price <= 0:
                raise ValueError(f"invalid published price: {shop.label}")
            if price >= MAX_PRICE:
                continue
            prices.append(price)
            conditions.add(comparison_condition(shop.shop_id, game, kind, condition,
                                                raw_condition))
        result[f"{prefix}_highest"] = max(prices) if prices and len(conditions) <= 1 else ""
    return result


def _display_name(record: PriceRecord) -> str:
    if record.shop_id == "homura":
        return published_display_name(record.raw_name)
    return record.product_name


def snapshot_rows(records: list[PriceRecord], spec: ComparisonSpec = BOX_SPEC
                  ) -> dict[str, dict[str, object]]:
    """One candidate row per product from one store; never infer a missing price."""
    validate_batch(records)
    shops = {r.shop_id for r in records}
    if len(shops) != 1 or not shops <= SHOP_BY_ID.keys():
        raise ValueError("snapshot accepts one registered store at a time")
    shop = next(iter(shops))
    grouped: dict[tuple[str, str, str], dict[PriceGroup, PriceRecord]] = defaultdict(dict)
    for record in records:
        if (record.game_type, record.product_type) != (spec.game, spec.kind):
            raise ValueError(f"{spec.sheet} accepts only {spec.game}/{spec.kind} records")
        if record.price_group is None or GROUP_PREFIX[record.price_group] not in spec.prefixes:
            raise ValueError("out-of-scope condition in export")
        key = (record.game_type, record.product_type, record.product_name)
        if record.price_group in grouped[key]:
            raise ValueError(f"ambiguous price group: {key}")
        grouped[key][record.price_group] = record
    result = {}
    for (game, kind, name), groups in sorted(grouped.items()):
        row: dict[str, object] = {}
        prices: dict[str, int | str] = {}
        for group, prefix in GROUP_PREFIX.items():
            if prefix not in spec.prefixes:
                continue
            r = groups.get(group)
            price = r.price if r and r.status == FetchStatus.SUCCESS else ""
            prices[prefix] = price
            row[shop_key(shop, prefix, "price")] = price
            row[shop_key(shop, prefix, "fetched_at")] = r.fetched_at.isoformat() if r else ""
            row[shop_key(shop, prefix, "status")] = r.status.value if r else "unavailable"
            for attr in ("source_url", "raw_name", "raw_condition"):
                row[shop_key(shop, prefix, attr)] = getattr(r, attr) if r else ""
        for prefix, price in prices.items():
            row[f"{prefix}_highest"] = price if type(price) is int else ""
        source = groups.get(PriceGroup.FIRST) or groups.get(PriceGroup.SECOND)
        pid = product_id(game, kind, name)
        row.update({"display_name": _display_name(source),
                    "product_label": product_label(game, kind),
                    "updated_at": display_time(max(r.fetched_at for r in groups.values())),
                    "product_id": pid, "normalized_name": name,
                    "game_type": game, "product_type": kind})
        result[pid] = row
    return result


def _append_updates(updates: list[dict], sheet: str, row_number: int,
                    indexes: dict[str, int], changes: dict[str, object]) -> None:
    """Coalesce adjacent fields while deriving positions from headings."""
    ordered = sorted((indexes[key], value) for key, value in changes.items())
    groups: list[list[tuple[int, object]]] = []
    for item in ordered:
        if not groups or item[0] != groups[-1][-1][0] + 1:
            groups.append([])
        groups[-1].append(item)
    for group in groups:
        first, last = group[0][0], group[-1][0]
        updates.append({"range": f"'{sheet}'!{column_letter(first)}{row_number}:"
                                 f"{column_letter(last)}{row_number}",
                        "values": [[value for _, value in group]]})


def _master_lookup(master_rows: list[list[object]], indexes: dict[str, int]):
    """Exact names and looser match keys from typed master names/aliases.

    A name whose match key is generic (see ``normalize.loose_match_key``)
    is registered for exact matching only."""
    by_id = {}
    by_name = defaultdict(set)
    by_key = defaultdict(set)
    for row in master_rows[1:]:
        row = (row + [""] * len(master_rows[0]))[:len(master_rows[0])]
        pid = row[indexes["product_id"]]
        if not pid:
            if any(value not in (None, "") for value in row):
                raise ValueError("unidentified product master row")
            continue
        if pid in by_id:
            raise ValueError(f"duplicate master product_id: {pid}")
        by_id[pid] = row
        game, kind = row[indexes["game_type"]], row[indexes["product_type"]]
        names = [row[indexes["normalized_name"]], row[indexes["display_name"]]]
        if "official_name" in indexes:
            names.append(row[indexes["official_name"]])
        aliases = row[indexes["aliases"]]
        if isinstance(aliases, str):
            names.extend(re.split(r"[\n,、;；]", aliases))
        for name in names:
            if isinstance(name, str) and name.strip():
                by_name[(game, kind, normalize_name(name))].add(pid)
                # A generic key (empty, or only 第N弾) is exact-match only.
                key = loose_match_key(name)
                if key:
                    by_key[(game, kind, key)].add(pid)
    return by_id, by_name, by_key


@dataclass
class _Resolution:
    resolved: list[PriceRecord]
    unmatched: list[PriceRecord]
    ambiguous: list[PriceRecord]
    methods: list[str] = field(default_factory=list)  # parallel to ``resolved``


def _resolve_records(records: list[PriceRecord], master_by_id: dict,
                     names: dict, keys: dict, indexes: dict) -> _Resolution:
    """Exact name first; then a unique match key.  Ambiguity is never merged.

    An exact name that fits several master rows is a master integrity problem
    and stops publishing.  A fuzzy key that fits several rows only leaves that
    listing out of this run.
    """
    out = _Resolution([], [], [])
    for record in records:
        key = (record.game_type, record.product_type, record.product_name)
        candidates = names.get(key, set())
        direct = product_id(*key)
        if direct in master_by_id:
            if candidates - {direct}:
                raise ValueError(f"ambiguous master title: {record.product_name}")
            master = master_by_id[direct]
            if (master[indexes["game_type"]], master[indexes["product_type"]]) != key[:2]:
                raise ValueError(f"master product type mismatch: {direct}")
            pid, method = direct, "完全一致（正規化名）"
        elif len(candidates) == 1:
            pid, method = next(iter(candidates)), "完全一致（商品名・別名）"
        elif len(candidates) > 1:
            raise ValueError(f"ambiguous master title: {record.product_name}")
        else:
            fuzzy = keys.get((*key[:2], loose_match_key(record.product_name)), set())
            if len(fuzzy) > 1:
                out.ambiguous.append(record)
                continue
            if not fuzzy:
                out.unmatched.append(record)
                continue
            pid, method = next(iter(fuzzy)), "表記ゆれ一致"
        canonical = master_by_id[pid][indexes["normalized_name"]]
        if not canonical or product_id(*key[:2], canonical) != pid:
            raise ValueError(f"master identity mismatch: {pid}")
        out.resolved.append(replace(record, product_name=canonical))
        out.methods.append(method)
    return out


def _entry(record: PriceRecord, label: str, *, product_id: str = "", match: str,
           compared: bool = False, reason: str = "") -> dict:
    return {"shop_id": record.shop_id, "shop": label, "raw_name": record.raw_name,
            "product_name": record.product_name, "raw_price": record.price,
            "raw_condition": record.raw_condition, "condition": record.condition.value,
            "price_group": record.price_group.value if record.price_group else "",
            "source_url": record.source_url, "fetched_at": record.fetched_at.isoformat(),
            "status": record.status.value, "product_id": product_id, "match": match,
            "compared": compared, "reason": reason}


# Row 1 from F to U: GitHub's cells in both 設定・ログ layouts (old: A:U is
# GitHub's; new: F1:L1 store headings and M1:U1 システム設定), so the 表示順
# pair is found without ever reading the new layout's private A1:E1 or V1..
SORT_SETTING_RANGE = f"'{LOG_SHEET}'!F1:{LOG_PUBLIC_LAST_COLUMN}1"
DEFAULT_SORT = "発売日が新しい順"
# Run-log kind of the 表示順 (M1) memory: an "info" row whose 詳細 is the
# option is written when a valid setting is first used or changed, so a later
# invalid M1 can fall back to the last valid one.
SORT_LOG_KIND = "表示順"


def _sort_cell(row: list[list[object]]) -> tuple[str | None, str]:
    """(valid option or None, the problem in Japanese) of row 1 as read."""
    row = row[0] if row else []
    count = row.count(SORT_SETTING_HEADER)
    if count != 1:
        return None, ("1行目に「表示順」の見出しがありません" if not count else
                      f"1行目に「表示順」の見出しが{count}つあります")
    index = row.index(SORT_SETTING_HEADER)
    mode = row[index + 1] if index + 1 < len(row) else ""
    if mode not in SORT_OPTIONS:
        return None, f"値「{mode}」は4つの選択肢のどれでもありません"
    return mode, ""


def sort_setting(client) -> str:
    """Read the operator's display order from the 表示順 cell pair in row 1."""
    return _sort_mode(client.get_values(SORT_SETTING_RANGE))


def _sort_mode(row: list[list[object]]) -> str:
    """The valid option of row 1 as read; raises if it is not valid."""
    mode, problem = _sort_cell(row)
    if mode is None:
        raise ValueError("display order setting is missing" if "見出し" in problem
                         else f"invalid display order: {problem}")
    return mode


def resolve_sort_setting(client, row: list | None = None,
                         log_rows: list | None = None) -> dict:
    """The product order to use; an invalid 表示順 never stops publishing.

    Valid M1 → that option.  Invalid → the last valid option recorded in the
    run log, else 発売日が新しい順, with a warning for 設定・ログ.
    ``row``: row 1 of 設定・ログ already read; ``log_rows``: 設定・ログ already
    read from A1 (the log is read here only if M1 is invalid and it is None)."""
    if row is None:
        row = client.get_values(SORT_SETTING_RANGE)
    mode, problem = _sort_cell(row)
    if mode is not None:
        return {"order": mode, "configured": True, "warning": ""}
    from .sheet_logging import latest_log_detail
    try:
        last = latest_log_detail(client, SORT_LOG_KIND, "info", SORT_OPTIONS, rows=log_rows)
    except Exception:  # an unreadable log only loses the memory
        last = None
    source = f"前回の有効な設定「{last}」" if last else f"既定の「{DEFAULT_SORT}」"
    return {"order": last or DEFAULT_SORT, "configured": False, "last_valid": last,
            "warning": f"「表示順」（M1）が不正です（{problem}）。{source}で並べ替えました"
                       "（価格は反映済み）。M1を4つの選択肢から選び直してください"}


def _tabs(client, spec: ComparisonSpec = BOX_SPEC) -> dict:
    metadata = client.metadata()
    tabs = {s["properties"]["title"]: s["properties"] for s in metadata["sheets"]}
    for name in (spec.sheet, MASTER_SHEET):
        if name not in tabs:
            raise ValueError(f"required sheet is missing: {name}")
    return tabs


def _whole(tabs: dict, sheet: str, rows: int = 0) -> str:
    grid = tabs[sheet]["gridProperties"]
    return (f"'{sheet}'!A1:{column_letter(grid['columnCount'] - 1)}"
            f"{max(grid['rowCount'], rows)}")


def _read_publish_inputs(client, tabs: dict, spec: ComparisonSpec, *, rows: int = 0,
                         master_rows: int = 0, log_rows: list | None = None,
                         resolve: bool = True) -> tuple[dict | None, list, list]:
    """表示順, the comparison sheet and 商品マスタ in one request (values:batchGet).

    ``rows``/``master_rows``: read at least this many rows (rows written in
    this run beyond the grid size known before the write).  The 表示順 is
    resolved (``resolve_sort_setting``; None if ``resolve`` is False): an
    invalid M1 never stops a write.
    ``log_rows``: 設定・ログ already read in this run (the remembered setting)."""
    setting, sheet, masters = get_many(client, [
        SORT_SETTING_RANGE, _whole(tabs, spec.sheet, rows), _whole(tabs, MASTER_SHEET, master_rows)])
    sort = resolve_sort_setting(client, setting, log_rows) if resolve else None
    for name, values in ((spec.sheet, sheet), (MASTER_SHEET, masters)):
        if not values:
            raise ValueError(f"{name} is empty")
    return sort, sheet, masters


def sort_comparison(client, spec: ComparisonSpec = BOX_SPEC, *,
                    loaded: tuple | None = None, log_rows: list | None = None
                    ) -> dict[str, int | str]:
    """Move complete product rows together, using master dates and stable ties.

    Rows are identified by 商品ID, never by position: blank rows between
    products are closed up and every product is written exactly once.
    ``loaded``: (tabs, mode, rows, masters) read right after this run's price
    write (its read-back), so they are not read again."""
    sort = None
    if loaded is None:
        tabs = _tabs(client, spec)
        sort, rows, masters = _read_publish_inputs(client, tabs, spec, log_rows=log_rows)
        mode = sort["order"]
    else:
        tabs, mode, rows, masters = loaded
    if mode not in SORT_OPTIONS:
        raise ValueError(f"invalid display order: {mode}")
    width = tabs[spec.sheet]["gridProperties"]["columnCount"]
    cols = header_index(rows[0], spec.columns)
    master_cols = header_index(masters[0], MASTER_COLUMNS)
    master_by_id, _, _ = _master_lookup(masters, master_cols)
    writable = writable_columns(rows[0], spec)
    values = []
    # Every data row as it is now, blank rows included, by its row position.
    # Sheet-owned (当店買取) columns are blanked: never read, moved or written.
    current_rows = [_masked((row + [""] * len(rows[0]))[:len(rows[0])], writable)
                    for row in rows[1:]]
    seen = set()
    for row in current_rows:
        row = row[:]
        pid = row[cols["product_id"]]
        if not pid:
            if any(value not in (None, "") for value in row):
                raise ValueError("unidentified comparison row")
            continue
        if pid in seen or pid not in master_by_id:
            raise ValueError(f"duplicate or unmatched comparison product_id: {pid}")
        seen.add(pid)
        master = master_by_id[pid]
        display = master[master_cols["display_name"]]
        if not display:
            raise ValueError(f"master display name is blank: {pid}")
        row[cols["display_name"]] = display
        row[cols["release_date"]] = master[master_cols["release_date"]]
        values.append(row)

    def key(row):
        pid = row[cols["product_id"]]
        date = master_by_id[pid][master_cols["release_date"]]
        valid_date = type(date) in (int, float) and math.isfinite(date) and date > 0
        name = normalize_name(str(row[cols["display_name"]]))
        if mode == "発売日が新しい順":
            return (not valid_date, -date if valid_date else 0, name, pid)
        if mode == "発売日が古い順":
            return (not valid_date, date if valid_date else 0, name, pid)
        if mode == "商品名順":
            return (name, pid)
        price = row[cols["first_highest"]]
        valid_price = type(price) in (int, float) and math.isfinite(price) and price > 0
        return (not valid_price, -price if valid_price else 0, name, pid)

    ordered = sorted(values, key=key)
    # Products fill rows 2.. in order; rows below them that held a product
    # or a gap become blank, so no product is left behind twice.
    blank = [""] * len(rows[0])
    target = ordered + [blank] * (len(current_rows) - len(ordered))
    updates, moved = [], 0
    for i, row in enumerate(target, 2):
        if i - 2 >= len(current_rows) or row != current_rows[i - 2]:
            moved += 1
            updates += _row_updates(spec.sheet, i, row, writable)
    if updates:
        client.batch_update_values(updates)
        actual = client.get_values(f"'{spec.sheet}'!A1:{column_letter(width - 1)}{len(target) + 1}")
        check = [_masked((row + [""] * len(rows[0]))[:len(rows[0])], writable)
                 for row in actual[1:]]
        check += [blank] * (len(target) - len(check))
        if check != target:
            raise RuntimeError("comparison sort readback mismatch")
    # Sorting moves dates into rows that may never have held one, so the
    # 発売日 column keeps its yyyy/mm/dd display along with the prices.
    client.format_number_columns(tabs[spec.sheet]["sheetId"],
                                 [cols[k] for k in spec.price_fields],
                                 max(tabs[spec.sheet]["gridProperties"]["rowCount"],
                                     len(ordered) + 1),
                                 date_columns=(cols["release_date"],))
    result = {"order": mode, "products": len(ordered), "moved_rows": moved}
    if sort is not None:
        result["sort"] = sort
    return result


def _failure_prefixes(run: ShopRun, spec: ComparisonSpec = BOX_SPEC) -> dict[str, str]:
    """Map failed raw scope labels to the price-group prefix they cover."""
    result = {}
    for label, reason in run.failures.items():
        if label in spec.failure_scopes:  # the whole category of this sheet
            result.update({prefix: reason for prefix in spec.prefixes})
            continue
        condition = normalize_condition(label)
        group = output_group(spec.game, spec.kind, condition, label, run.shop_id)
        if group is not None and GROUP_PREFIX[group] not in spec.prefixes:
            group = None
        if group is None:
            # A failed scope with no output column (e.g. a raw 「未開封」 label
            # for Pokemon BOX) cannot change any cell; it is still logged.
            continue
        result[GROUP_PREFIX[group]] = reason
    return result


# Issue text of a price kept from a store that is now OFF (status "stale":
# yellow, never in 最高値).  Only a fresh successful fetch after the
# store is ON again makes the cell "success" again.
STOPPED_ISSUE = "取得OFF（停止中）の前回価格。参考値で、最高値には含めない"


def _over_cap(record: PriceRecord) -> bool:
    """A successful price at or above the safety cap is never compared."""
    return record.status == FetchStatus.SUCCESS and record.price >= MAX_PRICE


def count_breakdown(entries: list[dict]) -> dict[str, dict[str, int]]:
    """Per store: how this sheet's listings were used (from 照合後データ).

    取得 = 有効価格 + 状態不明 + 未照合 + 安全上限除外 + その他除外;
    照合 = listings given a product (matched or a new product row)."""
    out: dict[str, dict[str, int]] = {}
    for e in entries:
        c = out.setdefault(e["shop"], dict.fromkeys(COUNT_KINDS, 0))
        c["取得"] += 1
        c["照合"] += bool(e["product_id"])
        if e["compared"]:
            c["有効価格"] += 1
        elif e["match"] == "対象外" and e["condition"] == "unknown":
            c["状態不明"] += 1
        elif e["match"] == "未照合":
            c["未照合"] += 1
        elif e["reason"] == "安全上限による除外":
            c["安全上限除外"] += 1
        else:
            c["その他除外"] += 1
    return out


COUNT_KINDS = ("取得", "照合", "有効価格", "状態不明", "未照合", "安全上限除外", "その他除外")


def _seven_day_columns(header: list, spec: ComparisonSpec, seven_day,
                       report: PublishReport) -> tuple[dict[str, int], dict | None]:
    """({key: column} of the 7日前価格 columns, the run's 7-day prices).

    Empty when the sheet is not layout v3 (no history read at all).  A sheet
    with only some of the columns gets none written, with a warning."""
    header = [str(h) for h in header]
    found = {key: header.index(h) for key, h in spec.seven_day_columns.items() if h in header}
    if not found:
        return {}, None
    if len(found) != len(spec.seven_day_columns):
        report.seven_day = {"warning": f"{spec.sheet}: 7日前価格の列が一部しかないため書き込みません"
                                       "（migrate-v3-dry-run で確認してください）"}
        return {}, None
    prices = seven_day.prices() if seven_day is not None else None
    report.seven_day = {"filled": 0, "blank": 0}
    if prices is None:
        report.seven_day["warning"] = (seven_day.warning if seven_day is not None and
                                       seven_day.warning else
                                       "7日前価格の参照なし（全商品「データなし」で反映）")
    return found, prices


def publish_prices(client, runs: list[ShopRun], spec: ComparisonSpec = BOX_SPEC, *,
                   disabled=(), log_rows: list | None = None, ensure_products=(),
                   seven_day=None, now: datetime | None = None) -> dict:
    """Publish valid store states while retaining unsuccessful previous prices.

    Raises before any write on identity, structure or provenance corruption.
    The 表示順 is taken from the read-back after the write; an invalid one
    never stops the write (fallback and a warning in ``sort``).
    ``disabled``: shop IDs that are OFF; their kept prices are set aside as
    stopped (yellow, not aggregated) in this same write.  ``log_rows``:
    設定・ログ already read in this run (the remembered 表示順).
    ``ensure_products``: 商品マスタ IDs (e.g. registered from the official site
    in this run) that get a row even when no store lists them yet; their
    prices stay blank (never 0) until a store lists them.
    ``seven_day``: the run's ``seven_day.SevenDayLookup``.  On a layout-v3
    sheet every 7日前価格 cell is written in the same value write (a price,
    or blank = データなし; all blank when the history could not be read or
    no lookup is given).  A v2 sheet has no such column: nothing changes.
    ``now``: the run time (default: the clock).  A success price of a store
    with ``price_ttl_hours`` (the SNS stores) past its TTL is cleared in this
    same write, exactly as the SNS job's 期限切れ除外 does, so an expired SNS
    price never reaches 最高値 or the sheet formulas even when that job stops.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now needs a timezone")
    if not runs:
        raise ValueError("no store runs to publish")
    if len({run.shop_id for run in runs}) != len(runs):
        raise ValueError("duplicate store run")
    report = PublishReport()
    prepared = []
    for run in runs:
        if run.shop_id not in SHOP_BY_ID:
            raise ValueError(f"unregistered store: {run.shop_id}")
        label = SHOP_BY_ID[run.shop_id].label
        try:
            if not run.records and not run.failures:
                raise ValueError("empty collection needs an explicit failure reason")
            if run.records:
                validate_batch(run.records)
            for r in run.records:
                if r.shop_id != run.shop_id:
                    raise ValueError(f"record from {r.shop_id} in {run.shop_id} run")
                if (r.game_type, r.product_type) != (spec.game, spec.kind):
                    raise ValueError(f"{spec.sheet} accepts only {spec.game}/{spec.kind} records")
        except ValueError as exc:
            # A broken collector result is contained to that store: none of its
            # records are used and its cells are marked as failed.
            reason = f"取得結果の不整合: {exc}"
            report.store_errors[label] = reason
            scopes = spec.failure_scopes or tuple(CATEGORY_LABELS.values())
            run = ShopRun(run.shop_id, [], {c: reason for c in scopes}, run.attempted_at)
        attempted = run.attempted_at or (max(r.fetched_at for r in run.records)
                                         if run.records else datetime.now(timezone.utc))
        if attempted.tzinfo is None or attempted.utcoffset() is None:
            raise ValueError("attempted_at needs a timezone")
        prepared.append((run, attempted, _failure_prefixes(run, spec)))
        report.records += len(run.records)

    disabled = [shop.shop_id for shop in SHOPS if shop.shop_id in set(disabled)
                and shop.shop_id not in {run.shop_id for run, _, _ in prepared}]
    tabs = _tabs(client, spec)
    _, rows, master_rows = _read_publish_inputs(client, tabs, spec, resolve=False)
    indexes = header_index(rows[0], spec.columns)
    writable = writable_columns(rows[0], spec)
    seven_columns, seven_prices = _seven_day_columns(rows[0], spec, seven_day, report)
    indexes.update(seven_columns)
    master_indexes = header_index(master_rows[0], MASTER_COLUMNS)
    master_by_id, master_names, master_keys = _master_lookup(master_rows, master_indexes)
    for pid, master in master_by_id.items():
        if pid != product_id(master[master_indexes["game_type"]],
                             master[master_indexes["product_type"]],
                             master[master_indexes["normalized_name"]]):
            raise ValueError(f"master identity mismatch: {pid}")

    # grouped[pid][shop_id][prefix] = record
    grouped: dict[str, dict[str, dict[str, PriceRecord]]] = defaultdict(lambda: defaultdict(dict))
    candidates: dict[str, dict[str, object]] = {}
    # Keyed by game, kind and match key: a new title never joins a product
    # of another category (a set never joins a BOX of the same name).
    new_by_key: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for run, _, _ in prepared:
        shop_def = SHOP_BY_ID[run.shop_id]
        label = shop_def.label
        in_scope = [r for r in run.records if r.price_group is not None]
        out_of_scope = [r for r in run.records if r.price_group is None]
        if out_of_scope:
            report.excluded[label] = [f"{r.raw_name}/{r.raw_condition}" for r in out_of_scope]
            report.resolution += [_entry(r, label, match="対象外",
                                         reason="比較対象外の商品状態") for r in out_of_scope]
        res = _resolve_records(in_scope, master_by_id, master_names, master_keys, master_indexes)
        if res.ambiguous:
            report.ambiguous[label] = sorted({r.raw_name for r in res.ambiguous})
            report.resolution += [_entry(r, label, match="曖昧",
                                         reason="複数の商品に当てはまるため除外")
                                  for r in res.ambiguous]
        if res.unmatched:
            report.unmatched[label] = sorted({r.raw_name for r in res.unmatched})
        report.matched[label] = len(res.resolved)
        how = {id(r): m for r, m in zip(res.resolved, res.methods)}
        # A title new to the master that another store already introduced in
        # this run (same match key, exactly one candidate) joins that row.
        unmatched = []
        for r in res.unmatched:
            # An empty or generic match key (a name made only of generic
            # words, e.g. サン&ムーン, or only 第N弾) never joins anything.
            key = loose_match_key(r.product_name)
            pids = new_by_key.get((r.game_type, r.product_type, key), set()) if key else set()
            if len(pids) == 1:
                r = replace(r, product_name=candidates[next(iter(pids))]["normalized_name"])
                how[id(r)] = "他店舗の新規商品と統合"
            elif not shop_def.adds_new_products:
                report.resolution.append(_entry(
                    r, label, match="未照合",
                    reason="商品マスタに該当なし（この店舗は新規商品を追加しない）"))
                continue
            else:
                how[id(r)] = "新規（商品マスタへ要確認で追加）"
            unmatched.append(r)
        res.unmatched = unmatched
        accepted = res.resolved + res.unmatched
        slots: dict[tuple[str, str], list[PriceRecord]] = defaultdict(list)
        for r in accepted:
            pid = product_id(r.game_type, r.product_type, r.product_name)
            slots[(pid, GROUP_PREFIX[r.price_group])].append(r)
        for (pid, prefix), items in slots.items():
            if len(items) > 1:
                # Several listings fit one product cell: leave the cell out
                # of this run instead of picking one.
                report.ambiguous.setdefault(label, []).extend(
                    sorted(f"{r.raw_name}（同一商品に複数掲載）" for r in items))
                report.resolution += [_entry(r, label, product_id=pid, match="重複",
                                             reason="同一商品に複数掲載のため除外")
                                      for r in items]
                continue
            grouped[pid][run.shop_id][prefix] = items[0]
            r = items[0]
            ok = r.status == FetchStatus.SUCCESS and not _over_cap(r)
            report.resolution.append(_entry(
                r, label, product_id=pid, match=how[id(r)], compared=ok,
                reason="" if ok else "安全上限による除外" if _over_cap(r) else
                {"unavailable": "明示的な未掲載", "suspended": "買取停止",
                 "over_limit": "安全上限による除外",
                 "error": "価格を採用できない"}[r.status.value]))
        new_unmatched = [r for r in res.unmatched
                         if len(slots[(product_id(r.game_type, r.product_type, r.product_name),
                                       GROUP_PREFIX[r.price_group])]) == 1]
        if new_unmatched:
            for pid, row in snapshot_rows(new_unmatched, spec).items():
                candidates.setdefault(pid, row)
                key = loose_match_key(row["normalized_name"])
                if key:
                    new_by_key[(row["game_type"], row["product_type"], key)].add(pid)

    existing: dict[str, tuple[int, list[object]]] = {}
    for row_number, current in enumerate(rows[1:], start=2):
        current = (current + [""] * len(rows[0]))[:len(rows[0])]
        pid = current[indexes["product_id"]]
        if not pid:
            if any(value not in (None, "") for value in _masked(current, writable)):
                raise ValueError(f"unidentified row {row_number}")
            continue
        if pid in existing:
            raise ValueError(f"duplicate product_id: {pid}")
        if pid not in master_by_id:
            raise ValueError(f"comparison product_id missing from master: {pid}")
        if pid != product_id(current[indexes["game_type"]],
                             current[indexes["product_type"]],
                             current[indexes["normalized_name"]]):
            raise ValueError(f"product identity changed at row {row_number}")
        if not master_by_id[pid][master_indexes["display_name"]]:
            raise ValueError(f"master display name is blank: {pid}")
        if (current[indexes["game_type"]], current[indexes["product_type"]]) != (spec.game, spec.kind):
            raise ValueError(f"{spec.sheet} row {row_number} is not {spec.game}/{spec.kind}")
        for shop in SHOPS:
            for prefix in spec.prefixes:
                price = current[indexes[shop_key(shop.shop_id, prefix, "price")]]
                status = current[indexes[shop_key(shop.shop_id, prefix, "status")]]
                if price not in (None, "") and (type(price) is not int or price <= 0):
                    raise ValueError(f"invalid previous price for {pid}/{shop.shop_id}/{prefix}")
                if status == "success" and (price in (None, "") or not
                                             current[indexes[shop_key(shop.shop_id, prefix, "source_url")]]):
                    raise ValueError(f"previous price provenance is missing: {pid}/{shop.shop_id}/{prefix}")
        existing[pid] = (row_number, current)

    def _name_of(pid):
        if pid in master_by_id:
            return master_by_id[pid][master_indexes["normalized_name"]]
        return candidates[pid]["normalized_name"]
    # New rows are appended in name order (stable, independent of ID hashes).
    wanted = {pid for pid in ensure_products if pid in master_by_id and pid not in existing
              and (master_by_id[pid][master_indexes["game_type"]],
                   master_by_id[pid][master_indexes["product_type"]]) == (spec.game, spec.kind)}
    new_ids = sorted((pid for pid in {*grouped, *wanted} if pid not in existing),
                     key=lambda pid: (_name_of(pid), pid))
    for pid in new_ids:
        if pid not in master_by_id and pid not in candidates:
            raise AssertionError(f"new product without candidate: {pid}")
    if len(rows) + len(new_ids) > tabs[spec.sheet]["gridProperties"]["rowCount"]:
        raise ValueError("comparison tab has insufficient rows")
    new_master_ids = [pid for pid in new_ids if pid not in master_by_id]
    if len(master_rows) + len(new_master_ids) > tabs[MASTER_SHEET]["gridProperties"]["rowCount"]:
        raise ValueError("product master has insufficient rows")

    updates = []
    expected = {}
    assigned = {}
    next_row = len(rows) + 1
    for pid in [*existing, *new_ids]:
        if pid in existing:
            row_number, previous = existing[pid]
            current = previous[:]
        else:
            row_number, previous = next_row, [""] * len(rows[0])
            current = previous[:]
            next_row += 1
            if pid in master_by_id:
                master = master_by_id[pid]
                base = {"display_name": master[master_indexes["display_name"]],
                        "product_label": product_label(master[master_indexes["game_type"]],
                                                       master[master_indexes["product_type"]]),
                        "product_id": pid,
                        "normalized_name": master[master_indexes["normalized_name"]],
                        "game_type": master[master_indexes["game_type"]],
                        "product_type": master[master_indexes["product_type"]]}
            else:
                base = candidates[pid]
            for key in ("display_name", "product_label", "product_id",
                        "normalized_name", "game_type", "product_type"):
                current[indexes[key]] = base[key]
        master = master_by_id.get(pid)
        if master is not None:
            current[indexes["display_name"]] = master[master_indexes["display_name"]]
            current[indexes["release_date"]] = master[master_indexes["release_date"]]

        successful_times = []
        for run, attempted_at, failed in prepared:
            shop = run.shop_id
            for prefix in spec.prefixes:
                record = grouped.get(pid, {}).get(shop, {}).get(prefix)

                def put(suffix, value):
                    current[indexes[shop_key(shop, prefix, suffix)]] = value

                def get(suffix):
                    return current[indexes[shop_key(shop, prefix, suffix)]]
                if record is None:
                    # Failed scope: always "error" (red), with or without a
                    # previous price.  Successful list without this product:
                    # "stale" (yellow) if a previous price is kept, otherwise
                    # "unlisted" (blank, no colour).
                    had_price = get("price") not in (None, "")
                    put("attempted_at", attempted_at.isoformat())
                    if prefix in failed:
                        put("status", "error")
                        put("issue", failed[prefix])
                    elif had_price:
                        put("status", "stale")
                        put("issue", "今回の一覧で確認できず（未更新）")
                    else:
                        put("status", "unlisted")
                        put("issue", "")
                elif record.status == FetchStatus.SUCCESS and not _over_cap(record):
                    put("price", record.price)
                    put("fetched_at", record.fetched_at.isoformat())
                    put("attempted_at", record.fetched_at.isoformat())
                    put("status", "success")
                    put("source_url", record.source_url)
                    put("raw_name", record.raw_name)
                    put("raw_condition", record.raw_condition)
                    put("issue", "")
                    successful_times.append(record.fetched_at)
                elif record.status in (FetchStatus.UNAVAILABLE, FetchStatus.SUSPENDED,
                                       FetchStatus.OVER_LIMIT) or _over_cap(record):
                    status = FetchStatus.OVER_LIMIT if _over_cap(record) else record.status
                    put("price", "")
                    put("attempted_at", record.fetched_at.isoformat())
                    put("status", status.value)
                    put("source_url", record.source_url)
                    put("raw_name", record.raw_name)
                    put("raw_condition", record.raw_condition)
                    put("issue", {FetchStatus.UNAVAILABLE: "明示的な未掲載",
                                  FetchStatus.SUSPENDED: "明示的な買取停止",
                                  FetchStatus.OVER_LIMIT: "安全上限による除外（掲載価格は原データに保存）",
                                  }[status])
                else:
                    put("attempted_at", record.fetched_at.isoformat())
                    put("status", "error")
                    put("issue", f"価格取得エラー: {record.source_url}")
        for shop in disabled:
            for prefix in spec.prefixes:
                status_index = indexes[shop_key(shop, prefix, "status")]
                if current[status_index] == "success":
                    current[status_index] = "stale"
                    current[indexes[shop_key(shop, prefix, "issue")]] = STOPPED_ISSUE
                    report.stopped += 1
        # After the OFF handling: an OFF store's kept price is already stale
        # (as before); only a still-success SNS price past its TTL is cleared.
        for shop in SHOPS:
            if shop.price_ttl_hours is None:
                continue
            for prefix in spec.prefixes:
                def at(suffix):
                    return indexes[shop_key(shop.shop_id, prefix, suffix)]
                if (current[at("status")] == "success"
                        and price_expired(shop.shop_id, current[at("fetched_at")], now)):
                    current[at("price")] = ""
                    current[at("status")] = "unlisted"
                    current[at("issue")] = EXPIRED_ISSUE
                    current[at("attempted_at")] = now.isoformat()
                    report.expired += 1
        if successful_times:
            latest = max(successful_times)
            current[indexes["updated_at"]] = display_time(latest)
        summary = compare_store_columns(current, rows[0],
                                        current[indexes["game_type"]],
                                        current[indexes["product_type"]], spec, now=now)
        for key, value in summary.items():
            current[indexes[key]] = value
        if seven_columns:
            for shop in SHOPS:
                for prefix in spec.prefixes:
                    value = (seven_day.value(seven_prices, spec.key, pid, shop.shop_id, prefix)
                             if seven_day is not None else "")
                    current[seven_columns[seven_day_key(shop.shop_id, prefix)]] = value
                    report.seven_day["filled" if value != "" else "blank"] += 1

        if pid in existing:
            changes = {key: current[index] for key, index in indexes.items()
                       if current[index] != previous[index]}
            if changes:
                _append_updates(updates, spec.sheet, row_number, indexes, changes)
        else:
            # A new row: every GitHub column, never a 当店買取 column.
            updates += _row_updates(spec.sheet, row_number, current, writable)
        expected[pid] = _masked(current, writable)
        assigned[pid] = row_number

    for n, pid in enumerate(new_master_ids):
        candidate = candidates[pid]
        master_row = [""] * len(master_rows[0])
        shops = sorted({SHOP_BY_ID[s].label for s in grouped[pid]})
        fields = {"display_name": candidate["display_name"],
                  "product_label": candidate["product_label"],
                  "registration_status": "要確認", "product_id": pid,
                  "normalized_name": candidate["normalized_name"],
                  "game_type": candidate["game_type"],
                  "product_type": candidate["product_type"]}
        if shops != ["ホムラ"]:
            fields["notes"] = f"自動追加（{'・'.join(shops)}の掲載名）。既存商品との対応を確認"
        for key, value in fields.items():
            master_row[master_indexes[key]] = value
        master_row_number = len(master_rows) + n + 1
        updates.append({"range": f"'{MASTER_SHEET}'!A{master_row_number}:"
                                 f"{column_letter(len(master_row) - 1)}{master_row_number}",
                        "values": [master_row]})
    if updates:
        client.batch_update_values(updates)
    # One read-back of the whole sheet, 商品マスタ and 表示順: it verifies the
    # write and is what the sort below starts from (read after the write, so
    # hand edits made before it are kept).
    sort, actual, masters_after = _read_publish_inputs(
        client, tabs, spec, rows=max(assigned.values(), default=1),
        master_rows=len(master_rows) + len(new_master_ids), log_rows=log_rows)
    for pid, row_number in assigned.items():
        row = _masked((actual[row_number - 1] + [""] * len(rows[0]))[:len(rows[0])],
                      writable) if row_number - 1 < len(actual) else None
        if row != expected[pid]:
            raise RuntimeError(f"comparison readback failed for {pid}")
    report.sort = sort
    sort_result = sort_comparison(client, spec, loaded=(tabs, sort["order"], actual, masters_after))
    report.counts = count_breakdown(report.resolution)
    report.products = len(grouped)
    report.new_products = len(new_ids)
    report.unupdated_products = sum(pid not in grouped for pid in existing)
    report.moved_rows = sort_result["moved_rows"]
    # The store order of the sheet as read back: 店舗表示順 needs no new read
    # for a sheet that is already in the configured order.
    order = spec.store_order_of([str(h) for h in actual[0]])
    return {**report.as_dict(), "store_order": list(order) if order else None}
