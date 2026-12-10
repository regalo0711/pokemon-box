"""Single source of truth for sheet labels and internal field mappings."""
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .shops import FIELD_LABELS, GROUP_PREFIXES, SHOP_FIELDS, SHOPS


COMPARISON_SHEET = "BOX価格比較"
MASTER_SHEET = "商品マスタ"
LOG_SHEET = "設定・ログ"

# Visible: names, summaries, two adjacent price columns per store, update time.
# Everything from product_id onward is retained for matching and provenance and
# hidden in the sheet UI.  Store columns are generated from ``shops.SHOPS`` so
# adding a store never needs hand-written headings; existing ホムラ headings are
# unchanged because they follow the same pattern.
def _build_comparison_columns() -> dict[str, str]:
    columns = {
        "display_name": "商品名",
        "product_label": "商品種別",
        "release_date": "発売日",
        "first_highest": "最高値（有・未開封）",
        "first_median": "中央値（有・未開封）",
        "second_highest": "最高値（無・カット）",
        "second_median": "中央値（無・カット）",
    }
    for shop in SHOPS:
        for prefix, _, visible in GROUP_PREFIXES:
            columns[f"{shop.shop_id}_{prefix}_price"] = f"{shop.label}（{visible}）"
    columns.update({
        "updated_at": "更新日時",
        "product_id": "商品ID",
        "normalized_name": "正規化名",
        "game_type": "ゲーム種別（内部）",
        "product_type": "商品区分（内部）",
    })
    for shop in SHOPS:
        for field in SHOP_FIELDS[1:]:
            for prefix, ordinal, _ in GROUP_PREFIXES:
                columns[f"{shop.shop_id}_{prefix}_{field}"] = (
                    f"{shop.label}・{ordinal}{FIELD_LABELS[field]}")
    return columns


COMPARISON_COLUMNS = _build_comparison_columns()
VISIBLE_COMPARISON_COUNT = list(COMPARISON_COLUMNS).index("updated_at") + 1


def shop_key(shop_id: str, prefix: str, field: str) -> str:
    return f"{shop_id}_{prefix}_{field}"


COMPARISON_HEADERS = list(COMPARISON_COLUMNS.values())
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
