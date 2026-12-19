"""SNS POP の観測1件（1商品×1価格）の共通形式。既存の Condition・PriceRecord を再利用する。"""
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from enum import StrEnum

from ..models import Condition


class PriceKind(StrEnum):
    NORMAL = "normal"          # 通常買取
    STORE_ONLY = "store_only"  # 店頭限定
    PICKUP = "pickup"          # PickUp（強化買取）
    CARTON = "carton"          # カートン（BOX比較の対象外）


class Availability(StrEnum):
    AVAILABLE = "available"        # 価格あり
    NO_PRICE = "no_price"          # 価格欄なし・空欄
    STOPPED = "stopped"            # 買取停止（「×」など店舗が停止を示す）
    UNDETERMINED = "undetermined"  # 「―」など意味が確定できない


class Review(StrEnum):
    AUTO = "auto"          # 自動採用（全ての安全確認を通過）
    PENDING = "pending"    # 確認待ち（理由は review_reasons）
    REJECTED = "rejected"  # 不採用（重複・旧POP・対象外など）


@dataclass
class SnsObservation:
    shop_id: str
    image_id: str                 # 画像の sha256 先頭16桁
    image_name: str
    slot: str                     # 店舗内の位置（例 "p1-r2c3"）
    row: int = 0                  # 画像内の行（1始まり）
    col: int = 0                  # 画像内の列（1始まり）
    product_id: str = ""          # 既存の商品ID（確証がなければ空）
    product_name: str = ""        # 商品マスタの商品名（照合できたとき）
    raw_name: str = ""            # OCR・画像照合で得た掲載名
    game_type: str = ""           # pokemon | one_piece | other
    product_type: str = ""        # box | carton | pack | special_set | other
    condition: Condition = Condition.UNKNOWN
    raw_condition: str = ""       # 判定の根拠（例 "黄色背景"、"シュリンクあり"）
    price: int | None = None
    price_text: str = ""          # OCR が読んだ価格の文字列（そのまま）
    price_kind: PriceKind = PriceKind.NORMAL
    availability: Availability = Availability.UNDETERMINED
    conditions_note: str = ""     # 店頭限定などの買取条件
    pop_date: str = ""            # POP記載日 YYYY-MM-DD
    posted_at: str = ""           # 投稿日時（X投稿の情報。手動投入時は空）
    post_id: str = ""
    source_url: str = ""
    page: str = ""
    table_type: str = ""
    ocr_text: str = ""            # OCR 認識結果（価格・商品名など、そのまま）
    confidence: float = 0.0       # 0〜1（商品照合と価格認識の低い方）
    match_method: str = ""        # name | alias | dictionary | image | excluded | none
    candidates: str = ""          # 商品マスタの候補「商品ID:根拠値|…」（確認画面に出す）
    crop_path: str = ""           # 該当部分の切り出し画像（非公開フォルダ内の相対パス）
    post_text: str = ""           # 投稿本文（手動投入）
    engine_version: str = ""      # 読み取り（Parser）の版
    dictionary_version: str = ""  # 照合に使った認識辞書の版（店舗別ダイジェスト）
    review: Review = Review.PENDING
    review_reasons: list = field(default_factory=list)
    fetched_at: str = ""          # 処理日時（ISO）

    def pend(self, reason: str) -> None:
        if self.review != Review.REJECTED:      # 不採用（古いPOP・対象外）は確認待ちに戻さない
            self.review = Review.PENDING
        if reason not in self.review_reasons:
            self.review_reasons.append(reason)

    def as_row(self) -> dict:
        row = asdict(self)
        row["review_reasons"] = "／".join(self.review_reasons)
        for k in ("condition", "price_kind", "availability", "review"):
            row[k] = str(row[k])
        return row


ROW_FIELDS = [f.name for f in fields(SnsObservation)]
