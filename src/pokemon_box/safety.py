from collections.abc import Collection

from .models import PriceRecord


def validate_batch(records: Collection[PriceRecord], *, min_count: int = 1,
                   max_count: int = 10000) -> None:
    """Fail closed before replacing a sheet with an empty or implausible batch."""
    if not min_count <= len(records) <= max_count:
        raise ValueError(f"record count {len(records)} is outside {min_count}..{max_count}")
    keys = [(r.store, r.product_url) for r in records]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate store/product URL in batch")

