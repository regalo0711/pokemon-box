"""Condition-safe comparison and one-product-per-row export preparation."""
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import median

from .models import Condition, FetchStatus, PriceGroup, PriceRecord
from .safety import validate_batch


@dataclass(frozen=True)
class Comparison:
    game_type: str
    product_type: str
    product_name: str
    condition: Condition
    highest: int
    median: int | float
    shop_count: int


def compare_prices(records: Iterable[PriceRecord]) -> list[Comparison]:
    """Compare only records with the same product and exact condition."""
    records = list(records)
    if records:
        validate_batch(records)
    groups: dict[tuple, list[int]] = defaultdict(list)
    for record in records:
        if (record.status == FetchStatus.SUCCESS
                and record.condition != Condition.UNKNOWN):
            key = (record.game_type, record.product_type,
                   record.product_name, record.condition)
            groups[key].append(record.price)
    return [Comparison(*key, max(prices), median(prices), len(prices))
            for key, prices in sorted(groups.items())]


def box_comparison_rows(records: Sequence[PriceRecord],
                        shop_ids: Sequence[str]) -> list[dict[str, object]]:
    """Prepare BOX価格比較 rows. Ambiguous group summaries remain blank."""
    if not records:
        return []
    validate_batch(records)
    if len(shop_ids) != len(set(shop_ids)):
        raise ValueError("duplicate shop_id in columns")
    if any(r.game_type != "pokemon" or r.product_type != "box"
           for r in records):
        raise ValueError("BOX view currently accepts pokemon box only")

    products: dict[str, list[PriceRecord]] = defaultdict(list)
    for record in records:
        if record.shop_id not in shop_ids:
            raise ValueError(f"missing shop column: {record.shop_id}")
        products[record.product_name].append(record)

    rows = []
    for name, items in sorted(products.items()):
        row: dict[str, object] = {"product_name": name}
        for group in PriceGroup:
            eligible = [r for r in items if r.price_group == group
                        and r.status == FetchStatus.SUCCESS]
            conditions = {r.condition for r in eligible}
            for shop in shop_ids:
                matching = [r for r in eligible if r.shop_id == shop]
                if len(matching) > 1:
                    raise ValueError(f"multiple conditions in {shop}/{name}/{group}")
                row[f"{shop}_{group}_price"] = matching[0].price if matching else None
            row[f"{group}_condition"] = (
                next(iter(conditions)).value if len(conditions) == 1
                else "mixed" if conditions else None)
            row[f"{group}_highest"] = (
                max(r.price for r in eligible) if len(conditions) == 1 else None)
            row[f"{group}_median"] = (
                median(r.price for r in eligible) if len(conditions) == 1 else None)
        rows.append(row)
    return rows


def box_comparison_headers(shop_ids: Sequence[str]) -> list[str]:
    """Stable column order: exactly two price columns per shop."""
    headers = ["product_name"]
    for shop in shop_ids:
        headers.extend([f"{shop}_first_price", f"{shop}_second_price"])
    for group in PriceGroup:
        headers.extend([f"{group}_condition", f"{group}_highest",
                        f"{group}_median"])
    return headers

