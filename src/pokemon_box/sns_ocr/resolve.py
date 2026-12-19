"""有効価格の決定。最高値を採るのではなく、店舗・商品・状態・価格区分ごとに、新しい掲載を
優先し、同じ日の矛盾は訂正関係が分からない限り確認待ちにする。古いPOPは新しい価格を
上書きしない。"""
from collections import defaultdict

from .models import Review, SnsObservation


def _when(o: SnsObservation) -> str:
    return o.posted_at or o.pop_date or ""


def key(o: SnsObservation) -> tuple:
    return (o.shop_id, o.product_id, o.game_type, str(o.condition), str(o.price_kind), o.conditions_note)


def resolve(observations: list[SnsObservation], current: dict | None = None) -> dict:
    """{key: 有効な観測}。current は前回までの有効価格 {key: {"when":…, "price":…}}。

    - 商品ID・状態・日付が無いもの、確認待ちのものは有効価格にしない（既存価格を保持）。
    - 同じ key で最新の日付が同じなのに価格が違う → 全て確認待ち（訂正関係が投稿日時で
      分かる場合は新しい投稿を採用し、古い方は不採用「訂正前」）。
    - 前回の有効価格より古い掲載 → 不採用「古いPOP」。同じ価格の重複 → 1件だけ残す。"""
    current = current or {}
    groups = defaultdict(list)
    for o in observations:
        if o.product_id and o.review != Review.REJECTED:
            groups[key(o)].append(o)
    result = {}
    for k, group in groups.items():
        group.sort(key=_when, reverse=True)
        newest = _when(group[0])
        prev = current.get(k)
        if prev and newest and newest < prev["when"]:
            for o in group:
                o.review, o.review_reasons = Review.REJECTED, ["古いPOP（前回の有効価格より古い）"]
            continue
        top = [o for o in group if _when(o) == newest]
        for o in group[len(top):]:
            o.review, o.review_reasons = Review.REJECTED, ["古いPOP（新しい掲載あり）"]
        prices = {o.price for o in top}
        if len(prices) > 1:
            posted = sorted({o.posted_at for o in top if o.posted_at})
            if o_corr := [o for o in top if o.posted_at and len(posted) > 1 and o.posted_at == posted[-1]]:
                for o in top:
                    if o not in o_corr:
                        o.review, o.review_reasons = Review.REJECTED, ["訂正前（同日の新しい投稿あり）"]
                top = o_corr
                prices = {o.price for o in top}
            if len(prices) > 1:
                for o in top:
                    o.pend("同じ日に異なる価格（優先順位を確定できない）")
                continue
        keep = next((o for o in top if o.review == Review.AUTO), None)
        for o in top:
            if keep is not None and o is not keep and o.review == Review.AUTO:
                o.review, o.review_reasons = Review.REJECTED, ["重複（同じ日・同じ価格）"]
        if keep is not None:
            result[k] = keep
    return result
