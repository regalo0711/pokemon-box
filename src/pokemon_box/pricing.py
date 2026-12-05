from collections import defaultdict
from collections.abc import Iterable

from .models import Comparison, PriceRecord
from .normalize import normalize_name


def compare_prices(records: Iterable[PriceRecord]) -> list[Comparison]:
    groups: dict[str, list[PriceRecord]] = defaultdict(list)
    for record in records:
        groups[normalize_name(record.product_name)].append(record)
    return [
        Comparison(name, min(items, key=lambda r: r.price_yen),
                   max(items, key=lambda r: r.price_yen))
        for name, items in sorted(groups.items()) if len(items) >= 2
    ]

