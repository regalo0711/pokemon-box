from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class PriceRecord:
    store: str
    product_name: str
    price_yen: int
    product_url: str
    collected_at: datetime

    def __post_init__(self) -> None:
        if not self.store or not self.product_name or not self.product_url:
            raise ValueError("store, product_name and product_url are required")
        if not isinstance(self.price_yen, int) or self.price_yen < 0:
            raise ValueError("price_yen must be a non-negative integer")
        if self.collected_at.tzinfo is None:
            raise ValueError("collected_at must have a timezone")


@dataclass(frozen=True)
class Comparison:
    normalized_name: str
    lowest: PriceRecord
    highest: PriceRecord

    @property
    def spread_yen(self) -> int:
        return self.highest.price_yen - self.lowest.price_yen

