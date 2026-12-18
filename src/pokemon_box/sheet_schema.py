"""Single source of truth for sheet labels and internal field mappings."""
import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .shops import FIELD_LABELS, GROUP_PREFIXES, SHOP_FIELDS, SHOPS


COMPARISON_SHEET = "BOX価格比較"
MASTER_SHEET = "商品マスタ"
LOG_SHEET = "設定・ログ"

# Sheet-owned columns: their row-1 heading starts with this prefix.  The
# operator's array formula (in row 1) fills rows 2..; GitHub never writes,
# clears, compares or sorts rows >= 2 of these columns (stage-2 spec §1).
OWN_PRICE_PREFIX = "当店買取"
# 設定・ログ row 1: the cell with this text and everything right of it is the
# private own-buyback area (never written, backed up or published).
LOG_PRIVATE_MARKER = "当店買取設定"
# GitHub reads 設定・ログ only up to column U (U stays empty; the private area
# starts at V1), so private values are never fetched, logged or echoed.
LOG_PUBLIC_LAST_COLUMN = "U"


def before_private(row1: list) -> list:
    """設定・ログ row 1 without the private area (the 当店買取設定 cell and
    everything right of it)."""
    row1 = list(row1)
    hits = [c for c, v in enumerate(row1) if str(v).strip() == LOG_PRIVATE_MARKER]
    return row1[:hits[0]] if hits else row1


def _is_formula_error(text: str) -> bool:
    """A Sheets error value shown by a broken formula (#REF!, #ERROR!, #N/A …)."""
    return isinstance(text, str) and text.strip() in _SHEETS_ERRORS


_SHEETS_ERRORS = {"#REF!", "#ERROR!", "#N/A", "#VALUE!", "#NAME?", "#DIV/0!",
                  "#NUM!", "#NULL!", "#SPILL!", "#CALC!", "#LOADING..."}


def is_sheet_owned(header) -> bool:
    """True for a heading of a sheet-owned (formula) column."""
    return isinstance(header, str) and header.startswith(OWN_PRICE_PREFIX)


# Layout v2 (2026-12-17): A 商品名, the sheet-owned 当店買取 columns, two
# adjacent price columns per store (店舗表示順), 最高値 ×groups (hidden),
# 商品種別, 発売日, 更新日時, then the hidden internal columns.  ``columns``
# below are the GitHub-written fields only (no 当店買取 heading), so finding
# them by heading works on a v1 sheet as well during the transition.
#
# Layout v1 (frozen, until migrate-v2): A 商品名, 最高値 ×groups, stores,
# 中央値 ×groups, 商品種別, 発売日, 更新日時, hidden internal columns.
# Store columns are generated from ``shops.SHOPS`` so adding a store never
# needs hand-written headings.
def _build_comparison_columns(groups=GROUP_PREFIXES, layout: str = "v2") -> dict[str, str]:
    columns = {"display_name": "商品名"}
    if layout == "v1":
        for prefix, _, visible in groups:
            columns[f"{prefix}_highest"] = f"最高値（{visible}）"
    for shop in SHOPS:
        for prefix, _, visible in groups:
            columns[f"{shop.shop_id}_{prefix}_price"] = f"{shop.label}（{visible}）"
    for prefix, _, visible in groups:
        if layout == "v1":
            columns[f"{prefix}_median"] = f"中央値（{visible}）"
        else:
            columns[f"{prefix}_highest"] = f"最高値（{visible}）"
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

# Layout v3 (2026-12-18) = v2 + one hidden 「7日前価格」 column per store and
# price group, APPENDED after the last internal column (no existing column
# moves).  GitHub writes them on every publish from the price history (the
# market price of the same product, store and price group about 7 days
# earlier; blank when there is none, never 0).  The sheet's own formulas read
# them; GitHub never reads them back for anything but its write check.
SEVEN_DAY_LABEL = "7日前価格"


def seven_day_key(shop_id: str, prefix: str) -> str:
    return f"{shop_id}_{prefix}_price_7d"


def _build_seven_day_columns(groups=GROUP_PREFIXES) -> dict[str, str]:
    """「ホムラ・第1・7日前価格」 …: store by store (registry order), each store's
    price groups numbered like its 「・第k取得状態」 columns."""
    return {seven_day_key(shop.shop_id, prefix): f"{shop.label}・{ordinal}・{SEVEN_DAY_LABEL}"
            for shop in SHOPS for prefix, ordinal, _ in groups}


@dataclass(frozen=True)
class ComparisonSpec:
    """One comparison sheet: which products it holds and its price groups.

    ``groups``: (prefix, ordinal, visible heading) like shops.GROUP_PREFIXES.
    ``failure_scopes``: collector failure keys that mean every price group of
    this sheet failed (the BOX sheet maps condition labels instead).
    ``own_labels``: the condition word of each group in the 当店買取 headings."""
    key: str
    sheet: str
    game: str
    kind: str
    groups: tuple
    failure_scopes: tuple = ()
    own_labels: tuple = ()

    @property
    def columns(self) -> dict[str, str]:
        """GitHub-written fields of layout v2 (no sheet-owned column)."""
        return _COLUMNS_BY_GROUPS[self.groups]

    @property
    def columns_v1(self) -> dict[str, str]:
        return _V1_COLUMNS_BY_GROUPS[self.groups]

    @property
    def seven_day_columns(self) -> dict[str, str]:
        """Layout v3 only: the appended 7日前価格 fields (key -> heading)."""
        return _SEVEN_DAY_BY_GROUPS[self.groups]

    @property
    def own_headings(self) -> list[str]:
        return [f"{OWN_PRICE_PREFIX}・{label}" for label in self.own_labels]

    def headers_of(self, layout: str = "v2") -> list[str]:
        if layout == "v1":
            return list(self.columns_v1.values())
        fields = list(self.columns.values())
        headers = fields[:1] + self.own_headings + fields[1:]
        if layout == "v3":
            headers += list(self.seven_day_columns.values())
        elif layout != "v2":
            raise ValueError(f"unknown layout: {layout}")
        return headers

    @property
    def headers_v3(self) -> list[str]:
        """Full row 1 of layout v3 (v2 + the appended 7日前価格 columns)."""
        return self.headers_of("v3")

    @property
    def headers(self) -> list[str]:
        """Full row 1 of layout v2 (store blocks in registry order)."""
        return self.headers_of("v2")

    @property
    def headers_v1(self) -> list[str]:
        return self.headers_of("v1")

    @property
    def legacy_headings(self) -> set[str]:
        """Headings only layout v1 has (中央値): still moved with their rows
        by sorting until migrate-v2 deletes them; never computed."""
        return set(self.columns_v1.values()) - set(self.columns.values())

    @property
    def visible_count(self) -> int:
        """v2: everything from the first 最高値 column on is hidden."""
        return self.headers.index(self.columns[f"{self.prefixes[0]}_highest"])

    @property
    def prefixes(self) -> tuple:
        return tuple(prefix for prefix, _, _ in self.groups)

    def store_block_of(self, layout: str = "v2") -> tuple[int, int]:
        """(first column, width per store) of the visible store price columns."""
        first = self.headers_of(layout).index(
            self.columns[shop_key(SHOPS[0].shop_id, self.prefixes[0], "price")])
        return first, len(self.prefixes)

    @property
    def store_block(self) -> tuple[int, int]:
        return self.store_block_of("v2")

    def store_headings(self, shop) -> list[str]:
        return [self.columns[shop_key(shop.shop_id, p, "price")] for p in self.prefixes]

    def headers_for(self, order, layout: str = "v2") -> list[str]:
        """Headings with the visible store blocks in ``order`` (shop IDs).

        Only the visible price columns move; each store keeps its price
        groups next to each other.  The 当店買取 columns and the hidden
        columns never move."""
        first, width = self.store_block_of(layout)
        by_id = {shop.shop_id: shop for shop in SHOPS}
        if sorted(order) != sorted(by_id):
            raise ValueError(f"store order must list every store once: {order}")
        blocks = [h for shop_id in order for h in self.store_headings(by_id[shop_id])]
        headers = self.headers_of(layout)
        return headers[:first] + blocks + headers[first + width * len(SHOPS):]

    def layout_of(self, header) -> tuple[str, tuple[str, ...]] | None:
        """(layout, store order) of a sheet header — "v3", "v2" or the frozen
        "v1" — or None if it is none of them with the store blocks in some
        order."""
        header = [str(h) for h in header]
        by_heading = {tuple(self.store_headings(shop)): shop.shop_id for shop in SHOPS}
        # The 当店買取 headings come from the sheet's own formula (B1/C1): a
        # formula error there (#ERROR!, #REF!) must not stop the market-price
        # update.  Only a 当店買取 heading or an error value is accepted there
        # (never arbitrary text, so backups can always tell the column is
        # private).
        own = range(1, 1 + len(self.own_headings))
        if (len(header) > own.stop - 1
                and all(is_sheet_owned(header[i]) or _is_formula_error(header[i]) for i in own)):
            v2_header = header[:1] + self.own_headings + header[own.stop:]
        else:
            v2_header = None
        for layout in ("v3", "v2", "v1"):
            first, width = self.store_block_of(layout)
            order = []
            for n in range(len(SHOPS)):
                block = tuple(header[first + n * width:first + (n + 1) * width])
                if block not in by_heading:
                    break
                order.append(by_heading[block])
            else:
                order = tuple(order)
                candidate = header if layout == "v1" else v2_header
                if len(set(order)) == len(SHOPS) and candidate == self.headers_for(order, layout):
                    return layout, order
        return None

    def store_order_of(self, header) -> tuple[str, ...] | None:
        """The store order of a sheet header (v2 or v1), or None if it is not
        this sheet's layout with the store blocks in some order."""
        found = self.layout_of(header)
        return found[1] if found else None

    @property
    def price_fields(self) -> list[str]:
        """Number-formatted columns: 最高値 and the store prices."""
        return ([f"{p}_highest" for p in self.prefixes] +
                [shop_key(s.shop_id, p, "price") for s in SHOPS for p in self.prefixes])


SET_GROUPS = (("first", "第1", "未開封"),)
ONE_PIECE_GROUPS = (("first", "第1", "テープ未カット"), ("second", "第2", "テープカット"))
_COLUMNS_BY_GROUPS = {groups: _build_comparison_columns(groups)
                      for groups in (GROUP_PREFIXES, SET_GROUPS, ONE_PIECE_GROUPS)}
_V1_COLUMNS_BY_GROUPS = {groups: _build_comparison_columns(groups, "v1")
                         for groups in (GROUP_PREFIXES, SET_GROUPS, ONE_PIECE_GROUPS)}
_SEVEN_DAY_BY_GROUPS = {groups: _build_seven_day_columns(groups)
                        for groups in (GROUP_PREFIXES, SET_GROUPS, ONE_PIECE_GROUPS)}
BOX_SPEC = ComparisonSpec("box", COMPARISON_SHEET, "pokemon", "box", GROUP_PREFIXES,
                          own_labels=("シュリンクあり", "シュリンクなし"))
SET_SPEC = ComparisonSpec("pokemon_sets", "ポケカセット価格比較", "pokemon", "special_set",
                          SET_GROUPS, failure_scopes=("ポケカセット",), own_labels=("未開封",))
ONE_PIECE_SPEC = ComparisonSpec("one_piece_box", "ワンピBOX価格比較", "one_piece", "box",
                                ONE_PIECE_GROUPS, failure_scopes=("ワンピースBOX",),
                                own_labels=("テープ未カット", "テープカット"))
CATEGORY_SPECS = (SET_SPEC, ONE_PIECE_SPEC)
SPECS = (BOX_SPEC, *CATEGORY_SPECS)
SPEC_BY_KEY = {spec.key: spec for spec in SPECS}


def shop_key(shop_id: str, prefix: str, field: str) -> str:
    return f"{shop_id}_{prefix}_{field}"


# Full row 1 of BOX価格比較: layout v2 (with the 当店買取 headings) and the
# frozen layout v1 (with 中央値) that migrate-v2 converts.
COMPARISON_HEADERS = BOX_SPEC.headers
COMPARISON_HEADERS_V1 = BOX_SPEC.headers_v1
COMPARISON_COLUMNS_V1 = BOX_SPEC.columns_v1
VISIBLE_COMPARISON_COUNT = BOX_SPEC.visible_count
VISIBLE_COMPARISON_COUNT_V1 = list(COMPARISON_COLUMNS_V1).index("updated_at") + 1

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
