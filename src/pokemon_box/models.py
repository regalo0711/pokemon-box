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
    # A readable published price at or above the safety cap: kept in the raw
    # data, never compared, and not counted as a collection failure.
    OVER_LIMIT = "over_limit"
    ERROR = "error"


# Internal records may retain every known condition. Only these exact
# game/product/condition combinations have output price columns.
OUTPUT_CONDITIONS: dict[tuple[str, str], dict[Condition, PriceGroup]] = {
    ("pokemon", "box"): {
        Condition.SEALED: PriceGroup.FIRST,
        Condition.UNSEALED: PriceGroup.SECOND,
    },
    ("pokemon", "special_set"): {
        Condition.UNOPENED: PriceGroup.FIRST,
    },
    ("one_piece", "box"): {
        Condition.UNOPENED: PriceGroup.FIRST,
        Condition.TAPE_CUT: PriceGroup.SECOND,
    },
    ("one_piece", "special_set"): {
        Condition.UNOPENED: PriceGroup.FIRST,
    },
}


# Store-specific comparison rules approved by the operator.  The raw label is
# stored unchanged; the rule only decides which price column it is compared in.
#
# ラウンジ (approved 2026-12-11): a plain 「未開封」 Pokemon BOX listing is
# compared in the first group (有・未開封).  This does not claim that the store
# states the box is shrink-wrapped; explicit 「※シュリンクなし」 listings stay
# in the second group.  No other store is affected.
#
# 北斎 (approved by the operator 2026-12-12): the store prints one or two
# prices per BOX without saying what they mean.  The collector labels each
# price by its position (these labels are what the store shows, not a
# condition); the operator decided that the left / single price is compared
# as シュリンクあり and the right price as シュリンクなし.  This is the
# operator's rule, not a statement by the store.
HOKUSAI_LEFT = "2価格掲載の左"
HOKUSAI_RIGHT = "2価格掲載の右"
HOKUSAI_SINGLE = "1価格掲載"
HOKUSAI_NO_PRICE_FIRST = "価格なし（第1価格）"
HOKUSAI_NO_PRICE_SECOND = "価格なし（第2価格）"
SHOP_CONDITION_RULES: dict[tuple[str, str, str, str], PriceGroup] = {
    ("lounge", "pokemon", "box", "未開封"): PriceGroup.FIRST,
    ("hokusai", "pokemon", "box", HOKUSAI_LEFT): PriceGroup.FIRST,
    ("hokusai", "pokemon", "box", HOKUSAI_SINGLE): PriceGroup.FIRST,
    ("hokusai", "pokemon", "box", HOKUSAI_NO_PRICE_FIRST): PriceGroup.FIRST,
    ("hokusai", "pokemon", "box", HOKUSAI_RIGHT): PriceGroup.SECOND,
    ("hokusai", "pokemon", "box", HOKUSAI_NO_PRICE_SECOND): PriceGroup.SECOND,
}
_RULE_CONDITION = {PriceGroup.FIRST: "sealed", PriceGroup.SECOND: "unsealed"}


def shop_rule_group(shop_id: str | None, game_type: str, product_type: str,
                    condition: "Condition", raw_condition: str) -> PriceGroup | None:
    # A rule only fills in a label that has no explicit meaning of its own.
    if shop_id is None or condition not in (Condition.UNOPENED, Condition.UNKNOWN):
        return None
    return SHOP_CONDITION_RULES.get((shop_id, game_type, product_type, raw_condition))


def comparison_condition(shop_id: str | None, game_type: str, product_type: str,
                         condition: "Condition", raw_condition: str) -> "Condition":
    """Condition used only to check that one column compares like with like."""
    rule = shop_rule_group(shop_id, game_type, product_type, condition, raw_condition)
    if rule:
        return Condition(_RULE_CONDITION[rule])
    return condition


def output_group(game_type: str, product_type: str,
                 condition: Condition, raw_condition: str,
                 shop_id: str | None = None) -> PriceGroup | None:
    rule = shop_rule_group(shop_id, game_type, product_type, condition, raw_condition)
    if rule is not None:
        return rule
    group = OUTPUT_CONDITIONS.get((game_type, product_type), {}).get(condition)
    if (game_type, product_type, condition) == ("one_piece", "box", Condition.UNOPENED):
        # "Unopened" alone does not prove that the box tape is uncut.
        from .normalize import normalize_name
        label = normalize_name(raw_condition)
        if not any(term in label for term in ("テープ未カット", "テープ未切断", "tape uncut",
                                              "テープ付")):
            return None
    return group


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
        if (self.game_type, self.product_type) not in OUTPUT_CONDITIONS:
            raise ValueError("unsupported game_type/product_type")
        if self.price_group != output_group(self.game_type, self.product_type,
                                             self.condition, self.raw_condition,
                                             self.shop_id):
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
    if condition == Condition.UNKNOWN:
        # A store rule for a position-only label (北斎) gives the record the
        # condition of its column, so left and right prices stay distinct.
        rule = shop_rule_group(shop_id, game_type, product_type, condition, raw_condition)
        if rule is not None:
            condition = Condition(_RULE_CONDITION[rule])
    return PriceRecord(
        shop_id=shop_id, raw_name=raw_name,
        product_name=normalize_name(product_name or raw_name),
        game_type=game_type, product_type=product_type,
        raw_condition=raw_condition, condition=condition,
        price_group=output_group(game_type, product_type, condition,
                                 raw_condition, shop_id), price=price,
        fetched_at=fetched_at, source_url=source_url, status=status,
    )

