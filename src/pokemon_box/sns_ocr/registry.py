"""店舗固有の処理の登録。新しいSNS店舗は stores/<shop_id>.py に Parser を書き、ここに1行足す。

Parser の約束（stores/base.py）：
  shop_id: str, version: str（変えるとキャッシュが無効になる）
  parse(image, ctx) -> ParseResult  … 1画像の観測一覧と、レイアウト判定の結果
"""
from importlib import import_module

STORES = {
    "daruma_nagano": "pokemon_box.sns_ocr.stores.daruma_nagano:Parser",
    "bancho": "pokemon_box.sns_ocr.stores.bancho:Parser",
    "maison": "pokemon_box.sns_ocr.stores.maison:Parser",
}


def parser_for(shop_id: str):
    if shop_id not in STORES:
        raise KeyError(f"未登録のSNS店舗: {shop_id}")
    module, cls = STORES[shop_id].split(":")
    return getattr(import_module(module), cls)()
