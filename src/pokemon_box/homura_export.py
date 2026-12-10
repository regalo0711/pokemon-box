"""Update Homura's raw prices without moving product rows or manual columns."""
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from statistics import median
import math
import re

from .models import FetchStatus, PriceGroup, PriceRecord
from .models import output_group
from .normalize import normalize_condition, normalize_name
from .safety import validate_batch
from .sheet_schema import (COMPARISON_COLUMNS, COMPARISON_HEADERS,
                           COMPARISON_SHEET, MASTER_COLUMNS, MASTER_HEADERS,
                           MASTER_SHEET, column_letter, header_index,
                           LOG_SHEET, SORT_OPTIONS, SORT_SETTING_HEADER,
                           display_time, product_label,
                           published_display_name)


LEGACY_HEADER = [
    "product_id", "game_type", "product_type", "product_name",
    "final_first", "final_second", "manual_first", "manual_second",
    "exclude", "review_status", "display_note", "first_highest",
    "first_median", "first_average", "first_lowest", "second_highest",
    "second_median", "second_average", "second_lowest", "base_first",
    "base_second", "valid_shop_count_first", "valid_shop_count_second",
    "auto_first", "auto_second", "price_status_first", "price_status_second",
    "homura_first_raw_price", "homura_second_raw_price",
    "homura_first_fetched_at", "homura_second_fetched_at",
    "homura_first_status", "homura_second_status",
    "homura_first_source_url", "homura_second_source_url",
    "homura_first_raw_name", "homura_second_raw_name",
    "homura_first_raw_condition", "homura_second_raw_condition",
]
HEADER = COMPARISON_HEADERS


def product_id(game: str, kind: str, name: str) -> str:
    key = "\x1f".join((game, kind, name))
    return "homura-" + sha256(key.encode("utf-8")).hexdigest()[:16]


def _summary(prices: list[int]) -> tuple[int | str, int | float | str]:
    return (max(prices), median(prices)) if prices else ("", "")


def compare_store_columns(row: list[object], headings: list[str],
                          game: str, kind: str) -> dict[str, object]:
    """Aggregate only successful prices with the same exact condition."""
    result = {}
    for group, label in ((PriceGroup.FIRST, "第1"), (PriceGroup.SECOND, "第2")):
        prices = []
        conditions = set()
        suffix = f"・{label}価格"
        candidates = []
        prefix = "first" if group == PriceGroup.FIRST else "second"
        for index, heading in enumerate(headings):
            if heading == COMPARISON_COLUMNS[f"homura_{prefix}_price"]:
                shop = "ホムラ"
                status_label = COMPARISON_COLUMNS[f"homura_{prefix}_status"]
                condition_label = COMPARISON_COLUMNS[f"homura_{prefix}_raw_condition"]
            elif heading.endswith(suffix):
                shop = heading[:-len(suffix)]
                status_label = f"{shop}・{label}取得状態"
                condition_label = f"{shop}・{label}掲載状態"
            else:
                continue
            if status_label not in headings or condition_label not in headings:
                raise ValueError(f"store provenance columns are missing: {shop}")
            candidates.append((index, shop, status_label, condition_label))
        for index, shop, status_label, condition_label in candidates:
            price = row[index] if index < len(row) else ""
            status = row[headings.index(status_label)] if headings.index(status_label) < len(row) else ""
            raw_condition = row[headings.index(condition_label)] if headings.index(condition_label) < len(row) else ""
            if status != FetchStatus.SUCCESS:
                continue
            condition = normalize_condition(raw_condition)
            if output_group(game, kind, condition, raw_condition) != group:
                continue
            if type(price) is not int or price <= 0:
                raise ValueError(f"invalid published price: {shop}")
            prices.append(price)
            conditions.add(condition)
        high, med = _summary(prices) if len(conditions) <= 1 else ("", "")
        result[f"{prefix}_highest"] = high
        result[f"{prefix}_median"] = med
    return result


def snapshot_rows(records: list[PriceRecord]) -> dict[str, dict[str, object]]:
    """One product per row; do not infer a missing condition's price."""
    validate_batch(records)
    grouped: dict[tuple[str, str, str], dict[PriceGroup, PriceRecord]] = defaultdict(dict)
    for record in records:
        if (record.shop_id, record.game_type, record.product_type) != ("homura", "pokemon", "box"):
            raise ValueError("Homura export accepts only Pokemon BOX records")
        if record.price_group is None:
            raise ValueError("out-of-scope condition in Homura export")
        key = (record.game_type, record.product_type, record.product_name)
        if record.price_group in grouped[key]:
            raise ValueError(f"ambiguous price group: {key}")
        grouped[key][record.price_group] = record
    result = {}
    for (game, kind, name), groups in sorted(grouped.items()):
        first, second = groups.get(PriceGroup.FIRST), groups.get(PriceGroup.SECOND)
        source = first or second
        def field(record, attr):
            return getattr(record, attr) if record else ""
        def price(record):
            return record.price if record and record.status == FetchStatus.SUCCESS else ""
        def date(record):
            return record.fetched_at.isoformat() if record else ""
        first_price, second_price = price(first), price(second)
        first_high, first_med = _summary([first_price] if type(first_price) is int else [])
        second_high, second_med = _summary([second_price] if type(second_price) is int else [])
        pid = product_id(game, kind, name)
        result[pid] = {
            "display_name": published_display_name(source.raw_name),
            "product_label": product_label(game, kind),
            "first_highest": first_high, "first_median": first_med,
            "second_highest": second_high, "second_median": second_med,
            "homura_first_price": first_price, "homura_second_price": second_price,
            "updated_at": display_time(max(r.fetched_at for r in groups.values())),
            "product_id": pid, "normalized_name": name,
            "game_type": game, "product_type": kind,
            "homura_first_fetched_at": date(first),
            "homura_second_fetched_at": date(second),
            "homura_first_status": first.status.value if first else "unavailable",
            "homura_second_status": second.status.value if second else "unavailable",
            "homura_first_source_url": field(first, "source_url"),
            "homura_second_source_url": field(second, "source_url"),
            "homura_first_raw_name": field(first, "raw_name"),
            "homura_second_raw_name": field(second, "raw_name"),
            "homura_first_raw_condition": field(first, "raw_condition"),
            "homura_second_raw_condition": field(second, "raw_condition"),
        }
    return result


def migrate_legacy_rows(rows: list[list[object]]) -> list[list[object]]:
    """Lossless migration of the populated old fields; reject other data."""
    if not rows or rows[0] != LEGACY_HEADER:
        raise ValueError("legacy comparison header changed")
    migrated = [HEADER[:]]
    seen = set()
    for old in rows[1:]:
        old = (old + [""] * len(LEGACY_HEADER))[:len(LEGACY_HEADER)]
        if not old[0]:
            if any(value not in (None, "") for value in old):
                raise ValueError("unidentified legacy row")
            continue
        if old[0] in seen or old[0] != product_id(*old[1:4]):
            raise ValueError("duplicate or changed legacy product identity")
        seen.add(old[0])
        if any(value not in (None, "") for value in old[4:27]):
            raise ValueError("legacy manual or calculation data require review")
        def val(i):
            return old[i] if old[i] is not None else ""
        first = val(27) if val(31) == "success" else ""
        second = val(28) if val(32) == "success" else ""
        if any(type(p) is not int or p <= 0 for p in (first, second) if p != ""):
            raise ValueError("invalid legacy raw price")
        source_name = val(35) or val(36)
        display = published_display_name(source_name) if source_name else old[3]
        record = {
            "display_name": display, "product_label": product_label(old[1], old[2]),
            "release_date": "",
            "first_highest": first, "first_median": first,
            "second_highest": second, "second_median": second,
            "homura_first_price": first, "homura_second_price": second,
            "updated_at": display_time(datetime.fromisoformat(
                max(str(val(29)), str(val(30))))),
            "product_id": old[0], "normalized_name": old[3],
            "game_type": old[1], "product_type": old[2],
            "homura_first_fetched_at": val(29),
            "homura_second_fetched_at": val(30),
            "homura_first_status": val(31), "homura_second_status": val(32),
            "homura_first_source_url": val(33),
            "homura_second_source_url": val(34),
            "homura_first_raw_name": val(35),
            "homura_second_raw_name": val(36),
            "homura_first_raw_condition": val(37),
            "homura_second_raw_condition": val(38),
            "homura_first_attempted_at": val(29),
            "homura_second_attempted_at": val(30),
            "homura_first_issue": "", "homura_second_issue": "",
        }
        migrated.append([record[key] for key in COMPARISON_COLUMNS])
    return migrated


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
    """Use exact typed aliases; never infer identity from a partial title."""
    by_id = {}
    by_name = defaultdict(set)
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
    return by_id, by_name


def _resolve_records(records: list[PriceRecord], master_by_id: dict,
                     names: dict, indexes: dict) -> list[PriceRecord]:
    resolved = []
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
            pid = direct
        elif len(candidates) == 1:
            pid = next(iter(candidates))
        elif len(candidates) > 1:
            raise ValueError(f"ambiguous master title: {record.product_name}")
        else:
            resolved.append(record)
            continue
        canonical = master_by_id[pid][indexes["normalized_name"]]
        if not canonical or product_id(*key[:2], canonical) != pid:
            raise ValueError(f"master identity mismatch: {pid}")
        resolved.append(replace(record, product_name=canonical))
    return resolved


def _sort_mode(client) -> str:
    """Validate the operator's setting before any price update is written."""
    setting = client.get_values(f"'{LOG_SHEET}'!J1:K1")
    if len(setting) != 1 or setting[0][:1] != [SORT_SETTING_HEADER] or len(setting[0]) < 2:
        raise ValueError("display order setting is missing")
    mode = setting[0][1]
    if mode not in SORT_OPTIONS:
        raise ValueError(f"invalid display order: {mode}")
    return mode


def sort_comparison(client) -> dict[str, int | str]:
    """Move complete product rows together, using master dates and stable ties."""
    mode = _sort_mode(client)
    metadata = client.metadata()
    tabs = {s["properties"]["title"]: s["properties"] for s in metadata["sheets"]}
    for name in (COMPARISON_SHEET, MASTER_SHEET):
        if name not in tabs:
            raise ValueError(f"required sheet is missing: {name}")
    width = tabs[COMPARISON_SHEET]["gridProperties"]["columnCount"]
    rows = client.get_values(f"'{COMPARISON_SHEET}'!A1:{column_letter(width-1)}1000")
    if not rows:
        raise ValueError("comparison sheet is empty")
    cols = header_index(rows[0], COMPARISON_COLUMNS)
    master_width = tabs[MASTER_SHEET]["gridProperties"]["columnCount"]
    masters = client.get_values(f"'{MASTER_SHEET}'!A1:{column_letter(master_width-1)}1000")
    if not masters:
        raise ValueError("product master is empty")
    master_cols = header_index(masters[0], MASTER_COLUMNS)
    master_by_id, _ = _master_lookup(masters, master_cols)
    values = []
    original_rows = []
    seen = set()
    for row in rows[1:]:
        row = (row + [""] * len(rows[0]))[:len(rows[0])]
        pid = row[cols["product_id"]]
        if not pid:
            if any(value not in (None, "") for value in row):
                raise ValueError("unidentified comparison row")
            continue
        if pid in seen or pid not in master_by_id:
            raise ValueError(f"duplicate or unmatched comparison product_id: {pid}")
        seen.add(pid)
        original_rows.append(row[:])
        master = master_by_id[pid]
        display = master[master_cols["display_name"]]
        if not display:
            raise ValueError(f"master display name is blank: {pid}")
        row[cols["display_name"]] = display
        row[cols["release_date"]] = master[master_cols["release_date"]]
        values.append(row)
    def key(row):
        pid = row[cols["product_id"]]
        master = master_by_id[pid]
        date = master[master_cols["release_date"]]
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
    updates = []
    for i, row in enumerate(ordered, 2):
        if i-2 >= len(original_rows) or row != original_rows[i-2]:
            updates.append({"range": f"'{COMPARISON_SHEET}'!A{i}:{column_letter(len(rows[0])-1)}{i}",
                            "values": [row]})
    if updates:
        client.batch_update_values(updates)
        actual = client.get_values(f"'{COMPARISON_SHEET}'!A1:{column_letter(width-1)}{len(ordered)+1}")
        check = [(row + [""] * len(rows[0]))[:len(rows[0])] for row in actual[1:]]
        if check != ordered:
            raise RuntimeError("comparison sort readback mismatch")
    price_fields = ("first_highest", "first_median", "second_highest",
                    "second_median", "homura_first_price", "homura_second_price")
    client.format_number_columns(tabs[COMPARISON_SHEET]["sheetId"],
                                 [cols[key] for key in price_fields],
                                 tabs[COMPARISON_SHEET]["gridProperties"]["rowCount"])
    return {"order": mode, "products": len(ordered), "moved_rows": len(updates)}


def publish_homura(client, records: list[PriceRecord], *,
                   failed_categories: dict[str, str] | None = None,
                   attempted_at: datetime | None = None) -> dict[str, int]:
    """Publish valid product states while retaining unsuccessful previous prices."""
    failures = failed_categories or {}
    categories = {"シュリンクあり", "シュリンクなし"}
    if set(failures) - categories:
        raise ValueError("unknown failed Homura category")
    if not records and not failures:
        raise ValueError("empty collection needs an explicit failure reason")
    attempted_at = attempted_at or (max(r.fetched_at for r in records)
                                    if records else datetime.now(timezone.utc))
    if attempted_at.tzinfo is None or attempted_at.utcoffset() is None:
        raise ValueError("attempted_at needs a timezone")
    _sort_mode(client)
    metadata = client.metadata()
    tabs = {s["properties"]["title"]: s["properties"] for s in metadata["sheets"]}
    if COMPARISON_SHEET not in tabs or MASTER_SHEET not in tabs:
        raise ValueError("required sheet is missing")
    count = tabs[COMPARISON_SHEET]["gridProperties"]["columnCount"]
    rows = client.get_values(f"'{COMPARISON_SHEET}'!A1:{column_letter(count - 1)}1000")
    if not rows:
        raise ValueError("comparison sheet is empty")
    indexes = header_index(rows[0], COMPARISON_COLUMNS)
    master_width = tabs[MASTER_SHEET]["gridProperties"]["columnCount"]
    master_rows = client.get_values(
        f"'{MASTER_SHEET}'!A1:{column_letter(master_width - 1)}1000")
    if not master_rows:
        raise ValueError("product master is empty")
    master_indexes = header_index(master_rows[0], MASTER_COLUMNS)
    master_by_id, master_names = _master_lookup(master_rows, master_indexes)
    for pid, master in master_by_id.items():
        if pid != product_id(master[master_indexes["game_type"]],
                             master[master_indexes["product_type"]],
                             master[master_indexes["normalized_name"]]):
            raise ValueError(f"master identity mismatch: {pid}")
    resolved = _resolve_records(records, master_by_id, master_names,
                                master_indexes)
    snapshot = snapshot_rows(resolved) if resolved else {}
    grouped: dict[str, dict[PriceGroup, PriceRecord]] = defaultdict(dict)
    for record in resolved:
        grouped[product_id(record.game_type, record.product_type,
                           record.product_name)][record.price_group] = record

    existing: dict[str, tuple[int, list[object]]] = {}
    for row_number, current in enumerate(rows[1:], start=2):
        current = (current + [""] * len(rows[0]))[:len(rows[0])]
        pid = current[indexes["product_id"]]
        if not pid:
            if any(value not in (None, "") for value in current):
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
        for prefix in ("first", "second"):
            price = current[indexes[f"homura_{prefix}_price"]]
            status = current[indexes[f"homura_{prefix}_status"]]
            if price not in (None, "") and (type(price) is not int or price <= 0):
                raise ValueError(f"invalid previous price for {pid}/{prefix}")
            if status == "success" and (price in (None, "") or not
                                         current[indexes[f"homura_{prefix}_source_url"]]):
                raise ValueError(f"previous price provenance is missing: {pid}/{prefix}")
        existing[pid] = (row_number, current)
    new_ids = snapshot.keys() - existing.keys()
    if len(rows) + len(new_ids) > tabs[COMPARISON_SHEET]["gridProperties"]["rowCount"]:
        raise ValueError("comparison tab has insufficient rows")
    new_master_ids = new_ids - master_by_id.keys()
    if len(master_rows) + len(new_master_ids) > tabs[MASTER_SHEET]["gridProperties"]["rowCount"]:
        raise ValueError("product master has insufficient rows")

    updates = []
    expected = {}
    assigned = {}
    new_master_count = 0
    next_row = len(rows) + 1
    for pid in [*existing, *(pid for pid in snapshot if pid in new_ids)]:
        if pid in existing:
            row_number, previous = existing[pid]
            current = previous[:]
        else:
            row_number, previous = next_row, [""] * len(rows[0])
            current = previous[:]
            next_row += 1
            candidate = snapshot[pid]
            for key in ("display_name", "product_label", "product_id",
                        "normalized_name", "game_type", "product_type"):
                current[indexes[key]] = candidate[key]
        master = master_by_id.get(pid)
        if master is not None:
            current[indexes["display_name"]] = master[master_indexes["display_name"]]
            current[indexes["release_date"]] = master[master_indexes["release_date"]]

        successful_times = []
        for group, prefix, category in ((PriceGroup.FIRST, "first", "シュリンクあり"),
                                        (PriceGroup.SECOND, "second", "シュリンクなし")):
            record = grouped.get(pid, {}).get(group)
            def put(suffix, value):
                current[indexes[f"homura_{prefix}_{suffix}"]] = value
            if record is None:
                put("attempted_at", attempted_at.isoformat())
                put("status", "error" if category in failures else "stale")
                put("issue", failures.get(category, "今回の一覧で確認できず（未更新）"))
            elif record.status == FetchStatus.SUCCESS:
                put("price", record.price)
                put("fetched_at", record.fetched_at.isoformat())
                put("attempted_at", record.fetched_at.isoformat())
                put("status", "success")
                put("source_url", record.source_url)
                put("raw_name", record.raw_name)
                put("raw_condition", record.raw_condition)
                put("issue", "")
                successful_times.append(record.fetched_at)
            elif record.status in (FetchStatus.UNAVAILABLE, FetchStatus.SUSPENDED):
                put("price", "")
                put("attempted_at", record.fetched_at.isoformat())
                put("status", record.status.value)
                put("source_url", record.source_url)
                put("raw_name", record.raw_name)
                put("raw_condition", record.raw_condition)
                put("issue", "明示的な未掲載" if record.status == FetchStatus.UNAVAILABLE
                    else "明示的な買取停止")
            else:
                put("attempted_at", record.fetched_at.isoformat())
                put("status", "error")
                put("issue", f"価格取得エラー: {record.source_url}")
        if successful_times:
            current[indexes["updated_at"]] = display_time(max(successful_times))
        summary = compare_store_columns(current, rows[0],
                                        current[indexes["game_type"]],
                                        current[indexes["product_type"]])
        for key, value in summary.items():
            current[indexes[key]] = value

        if pid in existing:
            changes = {key: current[index] for key, index in indexes.items()
                       if current[index] != previous[index]}
            if changes:
                _append_updates(updates, COMPARISON_SHEET, row_number,
                                indexes, changes)
        else:
            updates.append({"range": f"'{COMPARISON_SHEET}'!A{row_number}:"
                                     f"{column_letter(len(current)-1)}{row_number}",
                            "values": [current]})
        expected[pid] = current
        assigned[pid] = row_number
        if pid in new_master_ids:
            candidate = snapshot[pid]
            master_row = [""] * len(master_rows[0])
            fields = {"display_name": candidate["display_name"],
                      "product_label": candidate["product_label"],
                      "registration_status": "要確認", "product_id": pid,
                      "normalized_name": candidate["normalized_name"],
                      "game_type": candidate["game_type"],
                      "product_type": candidate["product_type"]}
            for key, value in fields.items():
                master_row[master_indexes[key]] = value
            master_row_number = len(master_rows) + new_master_count + 1
            updates.append({"range": f"'{MASTER_SHEET}'!A{master_row_number}:"
                                     f"{column_letter(len(master_row)-1)}{master_row_number}",
                            "values": [master_row]})
            new_master_count += 1
    if updates:
        client.batch_update_values(updates)
    actual = client.get_values(
        f"'{COMPARISON_SHEET}'!A1:{column_letter(count-1)}{max(assigned.values(), default=1)}")
    for pid, row_number in assigned.items():
        row = (actual[row_number-1] + [""] * len(rows[0]))[:len(rows[0])]
        if row != expected[pid]:
            raise RuntimeError(f"comparison readback failed for {pid}")
    sort_result = sort_comparison(client)
    return {"records": len(records), "products": len(snapshot),
            "new_products": len(new_ids),
            "unupdated_products": sum(pid not in grouped for pid in existing),
            "moved_rows": sort_result["moved_rows"]}
