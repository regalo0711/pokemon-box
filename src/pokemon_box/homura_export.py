"""Publish complete Homura snapshots into the official comparison tab.

Only A:D and AB:AM are owned here. E:AA remain available for manual inputs and
future formulas. A missing published price is always blank, never zero.
"""
from collections import defaultdict
from hashlib import sha256

from .models import FetchStatus, PriceGroup, PriceRecord
from .safety import validate_batch


SHEET_NAME = "BOX価格比較"
LEGACY_HEADER = ["商品ID", "商品名", "店舗", "買取価格（円）", "取得日時（JST）",
                 "商品URL", "最安価格（円）", "最高価格（円）", "価格差（円）"]
HEADER = [
    "product_id", "game_type", "product_type", "product_name",
    "final_first", "final_second", "manual_first", "manual_second",
    "exclude", "review_status", "display_note",
    "first_highest", "first_median", "first_average", "first_lowest",
    "second_highest", "second_median", "second_average", "second_lowest",
    "base_first", "base_second", "valid_shop_count_first",
    "valid_shop_count_second", "auto_first", "auto_second",
    "price_status_first", "price_status_second",
    "homura_first_raw_price", "homura_second_raw_price",
    "homura_first_fetched_at", "homura_second_fetched_at",
    "homura_first_status", "homura_second_status",
    "homura_first_source_url", "homura_second_source_url",
    "homura_first_raw_name", "homura_second_raw_name",
    "homura_first_raw_condition", "homura_second_raw_condition",
]


def product_id(game: str, kind: str, name: str) -> str:
    key = "\x1f".join((game, kind, name))
    return "homura-" + sha256(key.encode("utf-8")).hexdigest()[:16]


def snapshot_rows(records: list[PriceRecord]) -> dict[str, tuple[list[str], list[object]]]:
    validate_batch(records)
    grouped: dict[tuple[str, str, str], dict[PriceGroup, PriceRecord]] = defaultdict(dict)
    for record in records:
        if record.shop_id != "homura" or record.game_type != "pokemon" or record.product_type != "box":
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
        def field(record, field_name):
            return getattr(record, field_name) if record else ""
        def price(record):
            return record.price if record and record.status == FetchStatus.SUCCESS else ""
        def date(record):
            return record.fetched_at.isoformat() if record else ""
        values = [price(first), price(second), date(first), date(second),
                  first.status.value if first else "unavailable",
                  second.status.value if second else "unavailable",
                  field(first, "source_url"), field(second, "source_url"),
                  field(first, "raw_name"), field(second, "raw_name"),
                  field(first, "raw_condition"), field(second, "raw_condition")]
        pid = product_id(game, kind, name)
        result[pid] = ([pid, game, kind, name], values)
    return result


def publish_homura(client, records: list[PriceRecord]) -> dict[str, int]:
    """Validate the whole snapshot, update owned ranges, then read it back."""
    snapshot = snapshot_rows(records)
    metadata = client.metadata()
    tabs = [s["properties"] for s in metadata["sheets"]]
    target = next((s for s in tabs if s["title"] == SHEET_NAME), None)
    if target is None:
        raise ValueError("BOX価格比較 tab is missing")
    if target["gridProperties"]["rowCount"] < len(snapshot) + 1:
        raise ValueError("comparison tab has insufficient rows")
    if target["gridProperties"]["columnCount"] < len(HEADER):
        client.resize_columns(target["sheetId"], len(HEADER))
    rows = client.get_values("'BOX価格比較'!A1:AM1000")
    old_header = rows[0] if rows else []
    if old_header != HEADER:
        if old_header != LEGACY_HEADER or any(any(value != "" for value in row)
                                                  for row in rows[1:]):
            raise ValueError("comparison schema differs or contains unmigrated data")
        client.update_values("'BOX価格比較'!A1:AM1", [HEADER])
        rows = [HEADER]
    existing = {}
    for row_number, row in enumerate(rows[1:], start=2):
        if not row or not row[0]:
            if any(value != "" for value in row):
                raise ValueError(f"unidentified row {row_number}")
            continue
        pid = row[0]
        if pid in existing:
            raise ValueError(f"duplicate product_id: {pid}")
        if len(row) < 4 or pid != product_id(*row[1:4]):
            raise ValueError(f"product identity changed at row {row_number}")
        existing[pid] = row_number
    updates = []
    assigned = {}
    next_row = max(len(rows) + 1, 2)
    for pid, (identity, raw_values) in snapshot.items():
        row_number = existing.get(pid)
        if row_number is None:
            row_number = next_row
            next_row += 1
            updates.append({"range": f"'{SHEET_NAME}'!A{row_number}:D{row_number}",
                            "values": [identity]})
        assigned[pid] = row_number
        updates.append({"range": f"'{SHEET_NAME}'!AB{row_number}:AM{row_number}",
                        "values": [raw_values]})
    for pid, row_number in existing.items():
        if pid not in snapshot:
            stale = ["", "", "", "", "unavailable", "unavailable"] + [""] * 6
            updates.append({"range": f"'{SHEET_NAME}'!AB{row_number}:AM{row_number}",
                            "values": [stale]})
    client.batch_update_values(updates)
    actual = client.get_values(f"'{SHEET_NAME}'!A1:AM{max(next_row - 1, *existing.values(), 1)}")
    if actual[0] != HEADER:
        raise RuntimeError("comparison header readback failed")
    for pid, (identity, raw_values) in snapshot.items():
        row_number = assigned[pid]
        row = actual[row_number - 1]
        row += [""] * (len(HEADER) - len(row))
        if row[:4] != identity or row[27:39] != raw_values:
            raise RuntimeError(f"comparison readback failed for {pid}")
    return {"records": len(records), "products": len(snapshot),
            "new_products": len(snapshot.keys() - existing.keys()),
            "unavailable_products": len(existing.keys() - snapshot.keys())}
