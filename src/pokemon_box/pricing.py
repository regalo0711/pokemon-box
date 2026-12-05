"""Condition-safe comparison and one-product-per-row export preparation."""
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import median

from .models import (Condition, FetchStatus, OUTPUT_CONDITIONS,
                     PriceGroup, PriceRecord)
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


@dataclass(frozen=True)
class ExportIssue:
    game_type: str
    product_type: str
    product_name: str
    shop_id: str
    price_group: PriceGroup | None
    reason: str


@dataclass(frozen=True)
class ComparisonOutput:
    rows: list[dict[str, object]]
    issues: list[ExportIssue]


def compare_prices(records: Iterable[PriceRecord]) -> list[Comparison]:
    """Compare only records with the same product and exact condition."""
    records = list(records)
    if records:
        validate_batch(records)
    groups: dict[tuple, list[int]] = defaultdict(list)
    for record in records:
        if record.status == FetchStatus.SUCCESS and record.price_group is not None:
            key = (record.game_type, record.product_type,
                   record.product_name, record.condition)
            groups[key].append(record.price)
    return [Comparison(*key, max(prices), median(prices), len(prices))
            for key, prices in sorted(groups.items())]


def prepare_comparison(records: Sequence[PriceRecord],
                       shop_ids: Sequence[str]) -> ComparisonOutput:
    """Prepare one row per product; log excluded cells without aborting others."""
    if not records:
        return ComparisonOutput([], [])
    if len(records) > 10000:
        raise ValueError("record count exceeds 10000")
    if len(shop_ids) != len(set(shop_ids)):
        raise ValueError("duplicate shop_id in columns")

    products: dict[tuple[str, str, str], list[PriceRecord]] = defaultdict(list)
    for record in records:
        if record.shop_id not in shop_ids:
            raise ValueError(f"missing shop column: {record.shop_id}")
        products[(record.game_type, record.product_type,
                  record.product_name)].append(record)

    rows: list[dict[str, object]] = []
    issues: list[ExportIssue] = []
    for (game, product_type, name), items in sorted(products.items()):
        row: dict[str, object] = {"game_type": game,
                                  "product_type": product_type,
                                  "product_name": name}
        for record in items:
            if record.status != FetchStatus.SUCCESS or record.price_group is None:
                expected = OUTPUT_CONDITIONS[(game, product_type)].get(record.condition)
                issues.append(ExportIssue(game, product_type, name, record.shop_id,
                                          expected, record.status.value if record.status
                                          != FetchStatus.SUCCESS else "out_of_scope_condition"))
        for group in PriceGroup:
            eligible = [r for r in items if r.price_group == group
                        and r.status == FetchStatus.SUCCESS]
            selected: list[PriceRecord] = []
            for shop in shop_ids:
                matching = [r for r in eligible if r.shop_id == shop]
                if len(matching) > 1:
                    issues.append(ExportIssue(game, product_type, name, shop,
                                              group, "multiple_records"))
                elif matching:
                    selected.append(matching[0])
                row[f"{shop}_{group}_price"] = (
                    matching[0].price if len(matching) == 1 else None)
            conditions = {r.condition for r in selected}
            if len(conditions) > 1:
                for record in selected:
                    issues.append(ExportIssue(game, product_type, name,
                                              record.shop_id, group,
                                              "condition_mismatch"))
                    row[f"{record.shop_id}_{group}_price"] = None
            row[f"{group}_condition"] = (
                next(iter(conditions)).value if len(conditions) == 1
                else "mixed" if conditions else None)
            row[f"{group}_highest"] = (
                max(r.price for r in selected) if len(conditions) == 1 else None)
            row[f"{group}_median"] = (
                median(r.price for r in selected) if len(conditions) == 1 else None)
        rows.append(row)
    return ComparisonOutput(rows, issues)


def box_comparison_rows(records: Sequence[PriceRecord],
                        shop_ids: Sequence[str]) -> list[dict[str, object]]:
    """Compatibility helper for the initial Pokemon BOX view."""
    if any((r.game_type, r.product_type) != ("pokemon", "box")
           for r in records):
        raise ValueError("BOX view currently accepts pokemon box only")
    return prepare_comparison(records, shop_ids).rows


def box_comparison_headers(shop_ids: Sequence[str]) -> list[str]:
    """Stable column order: exactly two price columns per shop."""
    headers = ["game_type", "product_type", "product_name"]
    for shop in shop_ids:
        headers.extend([f"{shop}_first_price", f"{shop}_second_price"])
    for group in PriceGroup:
        headers.extend([f"{group}_condition", f"{group}_highest",
                        f"{group}_median"])
    return headers

