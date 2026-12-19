"""取得時の安全装置。異常は「確認待ち」にして、正常な既存価格を壊さない。"""
from collections import defaultdict

from ..models import Condition
from .models import Availability, PriceKind, Review, SnsObservation

MIN_CONFIDENCE = 0.70
JUMP_RATIO = 0.5            # 前回の有効価格から±50%超の変化は確認待ち
COUNT_DROP_RATIO = 0.5      # 前回より読めた枠が半分未満なら警告


def basic_checks(obs: SnsObservation) -> None:
    """1件ごとの確認。自動採用の条件を満たさないものは pending（理由つき）。"""
    if obs.availability != Availability.AVAILABLE:
        # 「〆」「―」・空欄は0円にも買取停止の確定にもしない（読み落としの可能性があり、
        # 正常な既存価格を消してしまうため）。記録して確認待ちにする
        obs.pend({Availability.STOPPED: "停止の記号（自動反映しない）",
                  Availability.NO_PRICE: "価格の掲載なし（自動反映しない）"}.get(
                      obs.availability, "価格を確定できない"))
        return
    if obs.price is None:
        obs.pend("価格なし")
    if not obs.product_id:
        obs.pend("商品ID未確定")
    if obs.condition == Condition.UNKNOWN:
        obs.pend("商品状態が未確定（unknown）")
    if obs.confidence < MIN_CONFIDENCE:
        obs.pend(f"認識信頼度が低い（{obs.confidence:.2f}）")
    if not obs.pop_date and not obs.posted_at:
        obs.pend("掲載日・投稿日時が不明")


def cross_checks(observations: list[SnsObservation]) -> None:
    """同じ画像・同じ商品の価格どうしの整合（シュリンク逆転・カートン混同）。"""
    by_item = defaultdict(list)
    for o in observations:
        if o.price is not None:
            by_item[(o.image_id, o.row, o.col)].append(o)
    for group in by_item.values():
        sealed = [o for o in group if o.condition == Condition.SEALED and o.price_kind == PriceKind.NORMAL]
        unsealed = [o for o in group if o.condition == Condition.UNSEALED and o.price_kind == PriceKind.NORMAL]
        for s in sealed:
            for u in unsealed:
                if s.price < u.price:
                    s.pend("シュリンクあり＜なし（状態の逆転の疑い）")
                    u.pend("シュリンクあり＜なし（状態の逆転の疑い）")
        cartons = [o for o in group if o.price_kind == PriceKind.CARTON]
        boxes = [o for o in group if o.price_kind != PriceKind.CARTON and o.product_type == "box"]
        for c in cartons:
            for b in boxes:
                if c.price <= b.price:
                    c.pend("カートン≦BOX（カートンとBOXの混同の疑い）")
                    b.pend("カートン≦BOX（カートンとBOXの混同の疑い）")


def jump_check(obs: SnsObservation, previous: int | None) -> None:
    if previous and obs.price and abs(obs.price - previous) / previous > JUMP_RATIO:
        obs.pend(f"前回の有効価格{previous:,}円から大きく変化")


def count_drop(previous: int | None, current: int) -> str:
    if previous and current < previous * COUNT_DROP_RATIO:
        return f"読み取れた枠が急減（前回{previous}→今回{current}）"
    return ""


def finalize(obs: SnsObservation) -> None:
    """理由が1つもなければ自動採用。"""
    if not obs.review_reasons and obs.review != Review.REJECTED:
        obs.review = Review.AUTO
