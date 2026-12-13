"""Single source of truth for sheet labels and internal field mappings."""
import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .shops import FIELD_LABELS, GROUP_PREFIXES, SHOP_FIELDS, SHOPS


COMPARISON_SHEET = "BOX価格比較"
MASTER_SHEET = "商品マスタ"
LOG_SHEET = "設定・ログ"

# Visible (A..V): 商品名, 最高値 ×2, two adjacent price columns per store in
# registry order, 中央値 ×2, 商品種別, 発売日, 更新日時.  Everything from
# product_id onward (W..) is retained for matching and provenance and hidden.
# Store columns are generated from ``shops.SHOPS`` so adding a store never
# needs hand-written headings; ホムラ headings follow the same pattern.
# The added category sheets use the same builder with their own price groups.
def _build_comparison_columns(groups=GROUP_PREFIXES) -> dict[str, str]:
    columns = {"display_name": "商品名"}
    for prefix, _, visible in groups:
        columns[f"{prefix}_highest"] = f"最高値（{visible}）"
    for shop in SHOPS:
        for prefix, _, visible in groups:
            columns[f"{shop.shop_id}_{prefix}_price"] = f"{shop.label}（{visible}）"
    for prefix, _, visible in groups:
        columns[f"{prefix}_median"] = f"中央値（{visible}）"
    columns.update({
        "product_label": "商品種別",
        "release_date": "発売日",
        "updated_at": "更新日時",
        "product_id": "商品ID",
        "normalized_name": "正規化名",
        "game_type": "ゲーム種別（内部）",
        "product_type": "商品区分（内部）",
    })
    for shop in SHOPS:
        for field in SHOP_FIELDS[1:]:
            for prefix, ordinal, _ in groups:
                columns[f"{shop.shop_id}_{prefix}_{field}"] = (
                    f"{shop.label}・{ordinal}{FIELD_LABELS[field]}")
    return columns


COMPARISON_COLUMNS = _build_comparison_columns()
VISIBLE_COMPARISON_COUNT = list(COMPARISON_COLUMNS).index("updated_at") + 1


@dataclass(frozen=True)
class ComparisonSpec:
    """One comparison sheet: which products it holds and its price groups.

    ``groups``: (prefix, ordinal, visible heading) like shops.GROUP_PREFIXES.
    ``failure_scopes``: collector failure keys that mean every price group of
    this sheet failed (the BOX sheet maps condition labels instead)."""
    key: str
    sheet: str
    game: str
    kind: str
    groups: tuple
    failure_scopes: tuple = ()

    @property
    def columns(self) -> dict[str, str]:
        return _COLUMNS_BY_GROUPS[self.groups]

    @property
    def headers(self) -> list[str]:
        return list(self.columns.values())

    @property
    def visible_count(self) -> int:
        return list(self.columns).index("updated_at") + 1

    @property
    def prefixes(self) -> tuple:
        return tuple(prefix for prefix, _, _ in self.groups)

    @property
    def store_block(self) -> tuple[int, int]:
        """(first column, width per store) of the visible store price columns."""
        first = self.headers.index(self.columns[shop_key(SHOPS[0].shop_id, self.prefixes[0], "price")])
        return first, len(self.prefixes)

    def store_headings(self, shop) -> list[str]:
        return [self.columns[shop_key(shop.shop_id, p, "price")] for p in self.prefixes]

    def headers_for(self, order) -> list[str]:
        """Headings with the visible store blocks in ``order`` (shop IDs).

        Only the visible price columns move; each store keeps its price
        groups next to each other.  Hidden internal columns never move."""
        first, width = self.store_block
        by_id = {shop.shop_id: shop for shop in SHOPS}
        if sorted(order) != sorted(by_id):
            raise ValueError(f"store order must list every store once: {order}")
        blocks = [h for shop_id in order for h in self.store_headings(by_id[shop_id])]
        headers = self.headers
        return headers[:first] + blocks + headers[first + width * len(SHOPS):]

    def store_order_of(self, header) -> tuple[str, ...] | None:
        """The store order of a sheet header, or None if it is not this
        sheet's layout with the store blocks in some order."""
        first, width = self.store_block
        header = [str(h) for h in header]
        by_heading = {tuple(self.store_headings(shop)): shop.shop_id for shop in SHOPS}
        order = []
        for n in range(len(SHOPS)):
            block = tuple(header[first + n * width:first + (n + 1) * width])
            if block not in by_heading:
                return None
            order.append(by_heading[block])
        order = tuple(order)
        if len(set(order)) != len(SHOPS) or header != self.headers_for(order):
            return None
        return order

    @property
    def price_fields(self) -> list[str]:
        return ([f"{p}_{kind}" for p in self.prefixes for kind in ("highest", "median")] +
                [shop_key(s.shop_id, p, "price") for s in SHOPS for p in self.prefixes])


SET_GROUPS = (("first", "第1", "未開封"),)
ONE_PIECE_GROUPS = (("first", "第1", "テープ未カット"), ("second", "第2", "テープカット"))
_COLUMNS_BY_GROUPS = {groups: _build_comparison_columns(groups)
                      for groups in (GROUP_PREFIXES, SET_GROUPS, ONE_PIECE_GROUPS)}
BOX_SPEC = ComparisonSpec("box", COMPARISON_SHEET, "pokemon", "box", GROUP_PREFIXES)
SET_SPEC = ComparisonSpec("pokemon_sets", "ポケカセット価格比較", "pokemon", "special_set",
                          SET_GROUPS, failure_scopes=("ポケカセット",))
ONE_PIECE_SPEC = ComparisonSpec("one_piece_box", "ワンピBOX価格比較", "one_piece", "box",
                                ONE_PIECE_GROUPS, failure_scopes=("ワンピースBOX",))
CATEGORY_SPECS = (SET_SPEC, ONE_PIECE_SPEC)
SPECS = (BOX_SPEC, *CATEGORY_SPECS)
SPEC_BY_KEY = {spec.key: spec for spec in SPECS}


def shop_key(shop_id: str, prefix: str, field: str) -> str:
    return f"{shop_id}_{prefix}_{field}"


COMPARISON_HEADERS = list(COMPARISON_COLUMNS.values())

# Column widths of BOX価格比較 chosen by the operator (2026-12-11: F..Q = the
# price columns of 北斎..ラウンジ at 150px).  Collection, publish, sorting and
# restore never send a width, so later manual widths are kept; only the
# one-time layout migration applies these widths to the columns it creates.
# Keys are headings, so the rule follows the columns.
MIN_COLUMN_WIDTHS = {
    COMPARISON_COLUMNS[f"{shop.shop_id}_{prefix}_price"]: 150
    for shop in SHOPS[1:] for prefix, _, _ in GROUP_PREFIXES}
MASTER_COLUMNS = {
    "display_name": "商品名", "product_label": "商品種別",
    "release_date": "発売日", "aliases": "別名・表記揺れ",
    "registration_status": "登録状態", "notes": "備考",
    "product_id": "商品ID", "normalized_name": "正規化名",
    "game_type": "ゲーム種別（内部）", "product_type": "商品区分（内部）",
    "release_source_url": "発売日出典URL",
    "official_name": "公式正式名称",
}
MASTER_HEADERS = list(MASTER_COLUMNS.values())
SETTINGS_HEADERS = ["店舗", "取得ON/OFF", "シュリンクあり件数", "シュリンクなし件数",
                    "最終更新日時", "取得状態", "件数急減閾値", "件数急減警告",
                    "エラー詳細", "備考"]
# Headings of the pre-multi-store layout, kept so the migration can verify it.
LEGACY_SETTINGS_HEADERS = ["店舗", "取得ON/OFF", "シュリンクあり件数", "シュリンクなし件数",
                           "最終更新日時", "取得状態", "件数急減閾値", "備考"]
LOG_HEADERS = ["実行日時", "店舗", "種別", "状態", "件数", "詳細"]
# Japanese display of the internal status codes (E9).  The codes stay the
# data everywhere (outcomes, run log 状態, history, collected data); only the
# cells and lines staff read show 「日本語（code）」.  The code is kept in the
# text so the manual and older log rows can still be matched.
STATUS_LABELS = {"success": "成功", "warning": "要確認", "error": "エラー",
                 "skipped": "対象外", "info": "情報", "stale": "前回価格",
                 "saved": "保存"}


def status_label(code: str) -> str:
    """「成功（success）」 for a known code; anything else is shown unchanged."""
    label = STATUS_LABELS.get(code) if isinstance(code, str) else None
    return f"{label}（{code}）" if label else code



SORT_SETTING_HEADER = "表示順"
SORT_OPTIONS = (
    "発売日が新しい順", "発売日が古い順", "商品名順", "最高買取価格が高い順",
)


def display_time(value: datetime) -> str:
    """Short Japanese business-time display; raw timestamps stay untouched."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("display time needs a timezone")
    return value.astimezone(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M")


def header_index(header: list[str], required: dict[str, str]) -> dict[str, int]:
    if len(header) != len(set(header)):
        raise ValueError("duplicate sheet heading")
    missing = set(required.values()) - set(header)
    if missing:
        raise ValueError(f"missing sheet headings: {sorted(missing)}")
    return {key: header.index(label) for key, label in required.items()}


def column_letter(index: int) -> str:
    if index < 0:
        raise ValueError("negative column")
    result = ""
    index += 1
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


def published_display_name(raw_name: str) -> str:
    """Strip only Homura's category label; keep the listed title's casing."""
    return re.sub(r"^【(?:シュリンク(?:無し|なし))?BOX】\s*", "", raw_name,
                  flags=re.IGNORECASE).strip()


def product_label(game: str, kind: str) -> str:
    labels = {("pokemon", "box"): "ポケカBOX",
              ("pokemon", "special_set"): "ポケカスペシャルセット",
              ("one_piece", "box"): "ワンピースBOX",
              ("one_piece", "special_set"): "ワンピーススペシャルセット"}
    return labels[(game, kind)]
