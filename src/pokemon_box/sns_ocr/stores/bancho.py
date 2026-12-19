"""買取番長：黄帯（上）と赤帯（下）の価格。商品名は画像のみ（承認済み参照画像で照合）。

レイアウトは凡例の文字で判定する（固定座標は使わない）：
  「シュリ」… ポケカBOX：黄=シュリンクあり、赤=シュリンクなし
  「カートン」「テープ」… ワンピース：黄=テープ付きBOX、赤=カートン（テープカットではない）
  凡例なし … 特殊商品：「未開封」ラベル＋黄帯のみ
更新日は右下の「YYYY.MM.DD」。"""
import re

from ...models import Condition
from .. import imaging, ocr, pricecell
from ..models import Availability, PriceKind
from .base import Context, ParseResult

YELLOW = [((18, 80, 150), (40, 255, 255))]
RED = [((0, 120, 150), (8, 255, 255)), ((172, 120, 150), (179, 255, 255))]
TEXT_RED = [((0, 50, 50), (14, 255, 255)), ((160, 50, 50), (179, 255, 255))]   # 黄帯の赤字（にじみを含む）


class Parser:
    shop_id = "bancho"
    version = "bancho-2"
    # 別商品どうしの対応点は最大42（実証、8枚・81枠）。同一商品の実測は無い（同じ商品が
    # 複数の画像に無いため）ので暫定値。別の日のPOPで再確認が必要。
    MIN_INLIERS = 60

    def parse(self, image, ctx: Context) -> ParseResult:
        import cv2  # noqa: PLC0415
        H, W = image.shape[:2]
        result = ParseResult()
        mode = self._mode(image)
        result.layout = mode
        result.pop_date = self._date(image)
        ymask = imaging.color_mask(image, "yellow", {"yellow": YELLOW})
        rmask = imaging.color_mask(image, "red", {"red": RED})
        ycells = self._cells(image, ymask, W, H, "red")
        rcells = self._cells(image, rmask, W, H, "white")
        if not ycells:
            result.layout_ok = False
            result.notes.append("黄帯の価格欄が見つからない")
            return result
        placed = imaging.grid_positions(ycells, image.shape)
        for row, col, yb in placed:
            below = [] if mode == "special" else [rb for rb in rcells if self._under(yb, rb)]
            pkg = self._package(yb, ycells + rcells, H)
            vec = imaging.descriptor(imaging.crop(image, pkg)) if pkg[3] > 10 else None
            pid, score, why = ctx.references.best(ctx.shop_id, vec, crop=imaging.crop(image, pkg), min_inliers=self.MIN_INLIERS) if vec is not None else ("", 0.0, "商品画像なし")
            item = ctx.matcher.by_id.get(pid)
            game = item.game_type if item else ("one_piece" if mode == "one_piece" else "pokemon")
            ptype = item.product_type if item else ("special_set" if mode == "special" else "box")
            slot = f"r{row}c{col}"
            prices = [("yellow", yb, ymask)] + [("red", rb, rmask) for rb in below[:1]]
            for colour, box, mask in prices:
                cell = imaging.crop(image, box)
                bg = imaging.crop(mask, box)
                reading = pricecell.read_cell(pricecell.text_mask(cell, bg))
                cond, raw, kind, otype = self._condition(mode, colour, ptype)
                obs = ctx.observation(
                    slot=slot, row=row, col=col, product_id=pid, product_name=item.name if item else "",
                    raw_name="", game_type=game, product_type=otype or ptype, condition=cond, raw_condition=raw,
                    price=reading.price, price_text=reading.text, price_kind=kind,
                    availability=reading.availability, ocr_text=reading.text,
                    confidence=min(reading.confidence, score if pid else 0.0),
                    match_method="image" if pid else "none")
                if reading.reason:
                    obs.pend(reading.reason)
                if not pid and reading.availability == Availability.AVAILABLE:
                    obs.pend(f"商品を特定できない（{why}）")
                result.observations.append(obs)
            result.vectors[slot] = vec
            result.crops[slot] = imaging.crop(image, pkg)
        return result

    # --- 補助 ---
    def _mode(self, image) -> str:
        import cv2  # noqa: PLC0415
        H, W = image.shape[:2]
        strip = image[int(H * 0.12):int(H * 0.20), int(W * 0.15):int(W * 0.85)]
        strip = cv2.resize(strip, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        text, _ = ocr.run_tesseract(strip, lang="jpn", psm=6)
        if re.search(r"カートン|テープ|力ートン", text):
            return "one_piece"
        if re.search(r"シュリ|シユリ", text):
            return "pokemon"
        return "special"

    def _date(self, image) -> str:
        import cv2  # noqa: PLC0415
        H, W = image.shape[:2]
        corner = image[int(H * 0.90):H, int(W * 0.72):W]
        gray = cv2.cvtColor(corner, cv2.COLOR_BGR2GRAY)
        _, b = cv2.threshold(gray, 170, 255, cv2.THRESH_BINARY_INV)
        b = cv2.resize(b, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        text, _ = ocr.run_tesseract(cv2.cvtColor(b, cv2.COLOR_GRAY2BGR), lang="eng", psm=6,
                                    whitelist="0123456789.")
        m = re.search(r"(20\d\d)\.(\d{1,2})\.(\d{1,2})", text.replace(" ", ""))
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""

    @staticmethod
    def _cells(image, mask, W, H, text_colour=None):
        """価格欄の候補。帯の色で埋まっていて（充填率）、中の文字が1色（黄帯=赤字・赤帯=白字）で、
        同じ画像の主な価格欄と高さがそろうものだけ。商品写真の同系色を価格欄と誤らない。"""
        cand = []
        for b in imaging.horizontal_bands(mask):
            if not H * 0.10 < b[1] < H * 0.93:
                continue
            for c in imaging.split_band(image, mask, b, min_width=int(W * 0.10)):
                if c[2] < c[3] * 2.2:
                    continue
                fill = float((imaging.crop(mask, c) > 0).mean())
                if fill < 0.7:
                    continue
                if text_colour is not None and Parser._purity(imaging.crop(image, c), imaging.crop(mask, c),
                                                              text_colour) < 0.45:
                    continue
                cand.append(c)
        if not cand:
            return []
        ref = max(cand, key=lambda c: c[2] * c[3])[3]
        return [c for c in cand if 0.6 * ref <= c[3] <= 1.6 * ref]

    @staticmethod
    def _purity(cell, bg, text_colour) -> float:
        """背景以外の画素のうち、文字色の割合（背景以外がほぼ無ければ1）。"""
        import cv2  # noqa: PLC0415
        other = bg == 0
        n = int(other.sum())
        if n < other.size * 0.03:
            return 1.0
        hit = imaging.color_mask(cell, text_colour, {"red": TEXT_RED, "white": [((0, 0, 200), (179, 60, 255))]}) > 0
        return float((hit & other).sum()) / n

    @staticmethod
    def _under(yb, rb) -> bool:
        x0, x1 = max(yb[0], rb[0]), min(yb[0] + yb[2], rb[0] + rb[2])
        gap = rb[1] - (yb[1] + yb[3])
        return (x1 - x0 > 0.6 * min(yb[2], rb[2]) and -yb[3] * 0.3 <= gap <= yb[3] * 0.6
                and 0.5 * yb[3] <= rb[3] <= 1.6 * yb[3])

    @staticmethod
    def _package(yb, cells, H):
        x, y, w, h = yb
        above = [c[1] + c[3] for c in cells
                 if c[1] + c[3] <= y and min(x + w, c[0] + c[2]) - max(x, c[0]) > 0.5 * w]
        top = max(above) if above else int(H * 0.15)
        top = max(top, y - int(w * 1.6))
        return (x, top, w, max(0, y - top))

    @staticmethod
    def _condition(mode, colour, ptype):
        """(Condition, 根拠, 価格区分, 商品区分の上書き)"""
        if mode == "pokemon":
            if colour == "yellow":
                return Condition.SEALED, "黄帯（凡例 上=シュリンク有）", PriceKind.NORMAL, ""
            return Condition.UNSEALED, "赤帯（凡例 下=シュリンク無）", PriceKind.NORMAL, ""
        if mode == "one_piece":
            if colour == "yellow":
                return Condition.UNOPENED, "黄帯（凡例 上=BOX テープ付き）", PriceKind.NORMAL, ""
            return Condition.UNOPENED, "赤帯（凡例 下=カートン）", PriceKind.CARTON, "carton"
        return Condition.UNOPENED, "未開封（ラベル）", PriceKind.NORMAL, ""
