"""Store registry: the single place to add, hold or reorder a store.

``collector`` is "module:Class" for an implemented store, or None while the
source is on hold.  The order here is the column order in BOX価格比較.
``label`` is the Japanese heading prefix and the 店舗 value in 設定・ログ; it
must never change for an existing store (headings are resolved by name).
"""
from dataclasses import dataclass
from importlib import import_module


@dataclass(frozen=True)
class Shop:
    shop_id: str
    label: str
    collector: str | None = None
    hold_reason: str = ""
    # False: listings that match no product in 商品マスタ are reported as
    # 未照合 and never added as new 要確認 products.  ラウンジ lists ~170
    # vintage BOXes that are not in this comparison; they must not flood the
    # master.  A product another store adds in the same run is still joined.
    adds_new_products: bool = True
    # Non-empty: the collector runs (when ON) and its raw data is saved, but no
    # price is compared or written, because the price grouping is not
    # confirmed.  Records a collector returns anyway are dropped.
    raw_only_reason: str = ""
    # Notes earlier versions wrote in this store's 設定・ログ row (restore
    # still recognises such a row as created by migration).
    legacy_notes: tuple[str, ...] = ()

    @property
    def settings_note(self) -> str:
        """The 備考 written into a new 設定・ログ store row by migration."""
        if not self.collector:
            return f"保留: {self.hold_reason}"
        if self.raw_only_reason:
            return f"原データのみ: {self.raw_only_reason}"
        return "手動実行のみ。ONで取得対象"

    def load_collector(self, **kwargs):
        if not self.collector:
            raise ValueError(f"{self.label}: 取得モジュール未実装（{self.hold_reason}）")
        module, cls = self.collector.split(":")
        return getattr(import_module(module), cls)(**kwargs)


SHOPS: tuple[Shop, ...] = (
    Shop("homura", "ホムラ", "collectors.homura:HomuraCollector"),
    Shop("hokusai", "北斎", "collectors.hokusai:HokusaiCollector",
         raw_only_reason="公開価格表の2価格（例: 6,800円 / 6,100円）の意味が店舗から公表されて"
                         "いないため、原データ保存のみ（比較・最高値・中央値の対象外）",
         legacy_notes=("保留: 公開価格表の2価格（例: 6,600円 / 6,000円）の意味がサイトに明記されていない",)),
    Shop("maison", "メゾン", None,
         "公開Web価格表なし（X投稿・LINEのみ）。プレオープン中"),
    Shop("bancho", "番長", None,
         "公開Web価格表なし（X・LINEのみ）。運営者・所在地も未確認"),
    Shop("daruma_nagano", "だるま長野", None,
         "公開Web価格表なし（X投稿画像のみ）"),
    Shop("masai", "マサイ", "collectors.masai:MasaiCollector"),
    Shop("lounge", "ラウンジ", "collectors.lounge:LoungeCollector",
         adds_new_products=False),
)
SHOP_IDS = tuple(shop.shop_id for shop in SHOPS)
SHOP_BY_ID = {shop.shop_id: shop for shop in SHOPS}
SHOP_BY_LABEL = {shop.label: shop for shop in SHOPS}

# Per-shop, per-price-group fields kept in BOX価格比較.  Visible price first.
SHOP_FIELDS = ("price", "fetched_at", "status", "source_url", "raw_name",
               "raw_condition", "attempted_at", "issue")
FIELD_LABELS = {"fetched_at": "取得日時", "status": "取得状態",
                "source_url": "取得元URL", "raw_name": "掲載名",
                "raw_condition": "掲載状態", "attempted_at": "取得試行日時",
                "issue": "異常理由"}
GROUP_PREFIXES = (("first", "第1", "有・未開封"), ("second", "第2", "無・カット"))
