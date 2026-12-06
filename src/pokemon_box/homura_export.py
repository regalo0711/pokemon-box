"""Update Homura's raw prices without moving product rows or manual columns."""
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from statistics import median

from .models import FetchStatus, PriceGroup, PriceRecord
from .models import output_group
from .normalize import normalize_condition
from .safety import validate_batch
from .sheet_schema import (COMPARISON_COLUMNS, COMPARISON_HEADERS,
                           COMPARISON_SHEET, MASTER_COLUMNS, MASTER_HEADERS,
                           MASTER_SHEET, column_letter, header_index,
                           display_time, product_label, published_display_name)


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
        for index, heading in enumerate(headings):
            if not heading.endswith(suffix):
                continue
            shop = heading[:-len(suffix)]
            status_label = f"{shop}・{label}取得状態"
            condition_label = f"{shop}・{label}掲載状態"
            if status_label not in headings or condition_label not in headings:
                raise ValueError(f"store provenance columns are missing: {shop}")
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
        prefix = "first" if group == PriceGroup.FIRST else "second"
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


def publish_homura(client, records: list[PriceRecord]) -> dict[str, int]:
    """Update current price fields by heading, preserving names and IDs."""
    snapshot = snapshot_rows(records)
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
    master_by_id = {}
    for row in master_rows[1:]:
        row += [""] * (len(master_rows[0]) - len(row))
        pid = row[master_indexes["product_id"]]
        if pid:
            if pid in master_by_id:
                raise ValueError(f"duplicate master product_id: {pid}")
            master_by_id[pid] = row
    master_ids = set(master_by_id)
    existing = {}
    for row_number, row in enumerate(rows[1:], start=2):
        row += [""] * (len(rows[0]) - len(row))
        pid = row[indexes["product_id"]]
        if not pid:
            if any(value not in (None, "") for value in row):
                raise ValueError(f"unidentified row {row_number}")
            continue
        if pid in existing:
            raise ValueError(f"duplicate product_id: {pid}")
        if pid != product_id(row[indexes["game_type"]],
                             row[indexes["product_type"]],
                             row[indexes["normalized_name"]]):
            raise ValueError(f"product identity changed at row {row_number}")
        existing[pid] = row_number
    if len(rows) + len(snapshot.keys() - existing.keys()) > 1000:
        raise ValueError("comparison tab has insufficient rows")
    updates = []
    assigned = {}
    next_row = len(rows) + 1
    for pid, values in snapshot.items():
        row_number = existing.get(pid)
        if row_number is None:
            row_number = next_row
            next_row += 1
            full = [""] * len(rows[0])
            for key, value in values.items():
                full[indexes[key]] = value
            full_summary = compare_store_columns(full, rows[0], values["game_type"],
                                                 values["product_type"])
            for key, value in full_summary.items():
                full[indexes[key]] = value
            updates.append({"range": f"'{COMPARISON_SHEET}'!A{row_number}:{column_letter(len(full)-1)}{row_number}",
                            "values": [full]})
        else:
            # Display name is deliberately excluded: a verified master name wins.
            excluded = {"display_name", "product_label", "product_id",
                        "normalized_name", "game_type", "product_type",
                        "first_highest", "first_median", "second_highest",
                        "second_median"}
            _append_updates(updates, COMPARISON_SHEET, row_number, indexes,
                            {key: value for key, value in values.items()
                             if key not in excluded})
            projected = rows[row_number-1][:]
            for key, value in values.items():
                if key not in {"display_name", "product_label", "product_id",
                               "normalized_name", "game_type", "product_type"}:
                    projected[indexes[key]] = value
            summary = compare_store_columns(projected, rows[0],
                                            values["game_type"], values["product_type"])
            _append_updates(updates, COMPARISON_SHEET, row_number, indexes, summary)
            master = master_by_id.get(pid)
            if master and master[master_indexes["registration_status"]] == "確定":
                if master[master_indexes["normalized_name"]] != values["normalized_name"]:
                    raise ValueError(f"master identity mismatch: {pid}")
                official = master[master_indexes["display_name"]]
                if not official:
                    raise ValueError(f"confirmed master name is blank: {pid}")
                _append_updates(updates, COMPARISON_SHEET, row_number, indexes,
                                {"display_name": official})
        assigned[pid] = row_number
        if pid not in master_ids:
            master_row = [""] * len(master_rows[0])
            fields = {"display_name": values["display_name"],
                      "product_label": values["product_label"],
                      "registration_status": "要確認", "product_id": pid,
                      "normalized_name": values["normalized_name"],
                      "game_type": values["game_type"],
                      "product_type": values["product_type"]}
            for key, value in fields.items():
                master_row[master_indexes[key]] = value
            # Count newly queued master records instead of relying on row order.
            master_row_number = len(master_rows) + 1 + sum(
                1 for update in updates if update["range"].startswith(f"'{MASTER_SHEET}'!"))
            updates.append({"range": f"'{MASTER_SHEET}'!A{master_row_number}:{column_letter(len(master_row)-1)}{master_row_number}",
                            "values": [master_row]})
            master_ids.add(pid)
    for pid, row_number in existing.items():
        if pid not in snapshot:
            projected = rows[row_number-1][:]
            stale = {"homura_first_price": "", "homura_second_price": "",
                     "homura_first_status": "unavailable",
                     "homura_second_status": "unavailable"}
            _append_updates(updates, COMPARISON_SHEET, row_number, indexes, stale)
            for key, value in stale.items():
                projected[indexes[key]] = value
            summary = compare_store_columns(projected, rows[0],
                                            projected[indexes["game_type"]],
                                            projected[indexes["product_type"]])
            _append_updates(updates, COMPARISON_SHEET, row_number, indexes, summary)
    client.batch_update_values(updates)
    actual = client.get_values(f"'{COMPARISON_SHEET}'!A1:{column_letter(count-1)}{max(next_row-1, *existing.values(), 1)}")
    for pid, values in snapshot.items():
        row = actual[assigned[pid]-1] + [""] * len(rows[0])
        if row[indexes["product_id"]] != pid or any(
            row[indexes[key]] != value for key, value in values.items()
            if key not in {"display_name", "product_label", "normalized_name",
                           "game_type", "product_type", "first_highest",
                           "first_median", "second_highest", "second_median"}):
            raise RuntimeError(f"comparison readback failed for {pid}")
        summary = compare_store_columns(row, rows[0], values["game_type"],
                                        values["product_type"])
        if any(row[indexes[key]] != value for key, value in summary.items()):
            raise RuntimeError(f"comparison summary readback failed for {pid}")
    return {"records": len(records), "products": len(snapshot),
            "new_products": len(snapshot.keys() - existing.keys()),
            "unavailable_products": len(existing.keys() - snapshot.keys())}
