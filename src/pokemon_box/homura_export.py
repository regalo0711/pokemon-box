"""ホムラ entry points kept for the existing workflow and tests.

All publishing logic is store-independent and lives in ``export.py``; this
module only adapts the Homura call signature and the one-time legacy-layout
migration.
"""
from datetime import datetime

from .export import (ShopRun, compare_store_columns, product_id,  # noqa: F401
                     publish_prices, snapshot_rows, sort_comparison)
from .models import PriceRecord
from .sheet_schema import (COMPARISON_COLUMNS, display_time,
                           product_label, published_display_name)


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
# GitHub-written headings only (this legacy entry point has no 当店買取 column).
HEADER = list(COMPARISON_COLUMNS.values())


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
        migrated.append([record.get(key, "") for key in COMPARISON_COLUMNS])
    return migrated


def publish_homura(client, records: list[PriceRecord], *,
                   failed_categories: dict[str, str] | None = None,
                   attempted_at: datetime | None = None) -> dict[str, int]:
    """Publish Homura only; other stores' columns stay untouched."""
    failures = failed_categories or {}
    if set(failures) - {"シュリンクあり", "シュリンクなし"}:
        raise ValueError("unknown failed Homura category")
    return publish_prices(client, [ShopRun("homura", records, failures, attempted_at)])
