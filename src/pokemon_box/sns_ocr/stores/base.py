"""店舗 Parser の共通部品。"""
from dataclasses import dataclass, field

from ..models import SnsObservation


@dataclass
class ParseResult:
    observations: list[SnsObservation] = field(default_factory=list)
    layout_ok: bool = True           # 既知のレイアウトとして読めたか（False ならデザイン変更の疑い）
    layout: str = ""                 # 例 "pokemon 7x3"
    pop_date: str = ""               # 画像から読めた掲載日（YYYY-MM-DD）
    notes: list[str] = field(default_factory=list)
    vectors: dict = field(default_factory=dict)   # slot → 商品画像の特徴量（参照画像の登録・評価用）
    crops: dict = field(default_factory=dict)     # slot → 商品画像（局所特徴の照合・参照画像の登録用）


@dataclass
class Context:
    """Parser に渡す共通の道具。"""
    shop_id: str
    image_name: str
    image_id: str
    matcher: object                  # matching.Matcher
    references: object               # matching.ReferenceIndex
    meta: dict = field(default_factory=dict)   # 投稿情報（posted_at, post_id, source_url, condition_hint 等）

    def observation(self, **kw) -> SnsObservation:
        base = dict(shop_id=self.shop_id, image_id=self.image_id, image_name=self.image_name,
                    posted_at=self.meta.get("posted_at", ""), post_id=self.meta.get("post_id", ""),
                    source_url=self.meta.get("source_url", ""))
        base.update(kw)
        if "slot" not in base:
            base["slot"] = f"r{base.get('row', 0)}c{base.get('col', 0)}"
        return SnsObservation(**base)
