"""だるま買取 長野店：値札の赤字「¥…」と、その上の商品画像。

POP のデザインはゲームごとに違う（ワンピース＝羊皮紙と生成りの値札、ポケカ＝金色と銅色の
値札）。どちらも価格は赤字なので、赤字の価格の行を基準にする（値札の形・色や固定座標に
依存しない）。商品名は印字されないことが多いので、承認済み参照画像で照合する（位置では決め
ない：新商品の追加で掲載位置がずれるため）。商品状態・掲載日は画像に無く、投稿本文
（ctx.meta）から受け取る。受け取れなければ unknown・日付なしのまま確認待ちにする。"""
import statistics

from ...models import Condition
from .. import imaging, pricecell
from ..models import Availability, PriceKind
from .base import Context, ParseResult

def red_text(image):
    """赤字の画素。色相ではなく「赤が緑・青より十分強い」ことで見る（銅色・金色・羊皮紙の
    背景も色相は赤〜橙に近いが、赤と緑の差が小さい）。"""
    import numpy as np  # noqa: PLC0415
    b, g, r = (image[..., i].astype(np.int16) for i in range(3))
    return (((r - g) >= 100) & ((r - b) >= 80)).astype(np.uint8) * 255
_HINT = {"sealed": Condition.SEALED, "unsealed": Condition.UNSEALED,
         "unopened": Condition.UNOPENED, "tape_cut": Condition.TAPE_CUT}


def flatten_background(crop):
    """背景（羊皮紙・金色）を一様な灰色にする。背景の模様は画像間で同じ位置に同じように
    写るため、局所特徴の照合で別の商品どうしを一致させてしまう（実証試験で確認）。"""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    bg = cv2.inRange(hsv, np.array((10, 50, 110)), np.array((35, 255, 255)))
    bg = cv2.morphologyEx(bg, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    out = crop.copy()
    out[bg > 0] = (128, 128, 128)
    return out


class Parser:
    shop_id = "daruma_nagano"
    version = "daruma-3"
    # ワンピースのパックは共通の意匠（ロゴ・枠）が多く、別商品でも対応点が最大237（実証）。
    # 同一商品は288以上。余裕を取り 260 未満は同一商品とみなさない。
    MIN_INLIERS = 260

    def parse(self, image, ctx: Context) -> ParseResult:
        H, W = image.shape[:2]
        result = ParseResult()
        red = red_text(image)
        lines = imaging.text_lines(red, join=max(3, int(W * 0.004)), min_h=int(H * 0.012),
                                   max_h=int(H * 0.06), min_w=int(W * 0.03))
        found = []
        for box in lines:
            if box[2] > W * 0.3:
                continue
            cell = imaging.crop(image, box, pad=3)
            tm = red_text(cell)
            gl = pricecell.glyphs(tm)
            if not gl or len(pricecell.price_run(gl, max(g[3] for g in gl))) < 3:
                continue      # 数字が接していると字数が減るため、判定は価格として読めるか（下）で行う
            reading = pricecell.read_cell(pricecell.text_mask(cell, text_mask=tm, trim=0.0))
            if (reading.price is not None and reading.price >= 1000) or "不一致" in reading.reason:
                found.append((box, reading))
        if found:   # 価格の文字の大きさがそろうものだけ（飾り文字などを除く）
            mh = statistics.median(b[3] for b, _ in found)
            found = [(b, r) for b, r in found if abs(b[3] - mh) <= 0.25 * mh]
        if len(found) < 3:
            result.layout_ok = False
            result.notes.append(f"価格の値札が見つからない（{len(found)}件）")
        placed = imaging.grid_positions([b for b, _ in found], image.shape)
        reading_of = {b: r for b, r in found}
        rows = max((r for r, _, _ in placed), default=0)
        cols = max((c for _, c, _ in placed), default=0)
        result.layout = f"{cols}x{rows}"
        centers = sorted(b[0] + b[2] / 2 for _, _, b in placed)
        steps = [b - a for a, b in zip(centers, centers[1:]) if b - a > W * 0.05]
        pitch = statistics.median(steps) if steps else W / 7
        hint = _HINT.get(ctx.meta.get("condition_hint", ""), Condition.UNKNOWN)
        for row, col, (x, y, w, h) in placed:
            above = [b[1] + b[3] for _, _, b in placed if b[1] + b[3] < y - h and abs(b[0] - x) < pitch * 0.5]
            top = max(max(above, default=0) + h, y - int(h * 11))
            cx = x + w / 2 - pitch * 0.1
            pkg = (int(cx - pitch * 0.42), top, int(pitch * 0.84), max(10, y - int(h * 1.0) - top))
            crop = flatten_background(imaging.crop(image, pkg))
            vec = imaging.descriptor(crop)
            pid, score, why = ctx.references.best(ctx.shop_id, vec, crop=crop, min_inliers=self.MIN_INLIERS)
            item = ctx.matcher.by_id.get(pid)
            reading = reading_of[(x, y, w, h)]
            slot = f"r{row}c{col}"
            obs = ctx.observation(
                slot=slot, row=row, col=col, product_id=pid, product_name=item.name if item else "",
                game_type=item.game_type if item else ("pokemon" if rows >= 3 else "one_piece"),
                product_type=item.product_type if item else "box",
                condition=hint, raw_condition=ctx.meta.get("condition_text", ""),
                price=reading.price, price_text=reading.text, price_kind=PriceKind.NORMAL,
                availability=reading.availability, ocr_text=reading.text,
                confidence=min(reading.confidence, score if pid else 0.0),
                match_method="image" if pid else "none", pop_date=ctx.meta.get("pop_date", ""))
            if reading.reason:
                obs.pend(reading.reason)
            if not pid and reading.availability == Availability.AVAILABLE:
                obs.pend(f"商品を特定できない（{why}）")
            result.observations.append(obs)
            result.vectors[slot] = vec
            result.crops[slot] = crop
        return result
