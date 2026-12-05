"""Canonical data contract shared by collectors, comparison and exports."""
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .normalize import normalize_name


class Condition(StrEnum):
    SEALED = "sealed"
    UNSEALED = "unsealed"
    UNOPENED = "unopened"
    TAPE_CUT = "tape_cut"
    OPENED = "opened"
    UNKNOWN = "unknown"


class PriceGroup(StrEnum):
    FIRST = "first"
    SECOND = "second"


class FetchStatus(StrEnum):
    SUCCESS = "success"
    SUSPENDED = "suspended"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


ALLOWED_CONDITIONS = {
    "box": frozenset(Condition),
    "special_set": frozenset({Condition.SEALED, Condition.UNSEALED,
                              Condition.UNOPENED, Condition.OPENED,
                              Condition.UNKNOWN}),
}

GROUP_FOR_CONDITION = {
    Condition.SEALED: PriceGroup.FIRST,
    Condition.UNOPENED: PriceGroup.FIRST,
    Condition.UNSEALED: PriceGroup.SECOND,
    Condition.TAPE_CUT: PriceGroup.SECOND,
    Condition.OPENED: PriceGroup.SECOND,
}


@dataclass(frozen=True)
class PriceRecord:
    shop_id: str
    raw_name: str
    product_name: str
    game_type: str
    product_type: str
    raw_condition: str
    condition: Condition
    price_group: PriceGroup | None
    price: int | None
    fetched_at: datetime
    source_url: str
    status: FetchStatus

    def __post_init__(self) -> None:
        if not isinstance(self.condition, Condition):
            raise ValueError("condition must be a Condition")
        if self.price_group is not None and not isinstance(self.price_group, PriceGroup):
            raise ValueError("price_group must be a PriceGroup or None")
        if not isinstance(self.status, FetchStatus):
            raise ValueError("status must be a FetchStatus")
        if not all((self.shop_id, self.raw_name, self.product_name,
                    self.game_type, self.product_type, self.source_url)):
            raise ValueError("identifiers, names and source_url are required")
        if self.product_name != normalize_name(self.product_name):
            raise ValueError("product_name must be normalized")
        if self.product_type not in ALLOWED_CONDITIONS:
            raise ValueError(f"unsupported product_type: {self.product_type}")
        if self.game_type not in {"pokemon", "one_piece"}:
            raise ValueError(f"unsupported game_type: {self.game_type}")
        if self.condition not in ALLOWED_CONDITIONS[self.product_type]:
            raise ValueError("condition is not allowed for product_type")
        if self.price_group != GROUP_FOR_CONDITION.get(self.condition):
            raise ValueError("price_group must match condition")
        if self.status == FetchStatus.SUCCESS:
            if type(self.price) is not int or self.price <= 0:
                raise ValueError("success requires a positive integer price")
        elif self.price is not None:
            raise ValueError("non-success records must have no price")
        if self.fetched_at.tzinfo is None or self.fetched_at.utcoffset() is None:
            raise ValueError("fetched_at must include a timezone offset")

    @property
    def identity(self) -> tuple[str, str, str, str, Condition]:
        return (self.shop_id, self.game_type, self.product_type,
                self.product_name, self.condition)


def make_record(*, shop_id: str, raw_name: str, game_type: str,
                product_type: str, raw_condition: str, price: int | None,
                fetched_at: datetime, source_url: str,
                status: FetchStatus = FetchStatus.SUCCESS,
                product_name: str | None = None) -> PriceRecord:
    from .normalize import normalize_condition

    condition = normalize_condition(raw_condition)
    return PriceRecord(
        shop_id=shop_id, raw_name=raw_name,
        product_name=normalize_name(product_name or raw_name),
        game_type=game_type, product_type=product_type,
        raw_condition=raw_condition, condition=condition,
        price_group=GROUP_FOR_CONDITION.get(condition), price=price,
        fetched_at=fetched_at, source_url=source_url, status=status,
    )

