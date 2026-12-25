"""トレカメゾン：商品名・状態・価格・日付が文字で印字される。OCR が主、画像は補助。

区画の格子（4×4・2×2・2×1）は固定しない。白い文字の行を見つけ、「¥価格」の行（右寄せ）を
基準に、同じ行の左の文字＝状態ラベル、その上の行＝商品名、とまとめる。
表の種類（通常・店頭・PickUp）は表題の文字で判定し、店頭限定は通常価格と混ぜない
（price_kind と conditions_note を分ける）。ページ番号（例 1—2）と日付は右上から読む。
価格は数字OCRの2回読み（pricecell）に加え、行全体の日本語OCRに含まれる数字と照合する。"""
import os
import re
import unicodedata

from ...models import Condition
from .. import imaging, ocr, pricecell
from ..models import Availability, PriceKind
from .base import Context, ParseResult

TEXT_WHITE = [((0, 0, 170), (179, 60, 255))]
_LABEL = {"あり": Condition.SEALED, "なし": Condition.UNSEALED, "未開": Condition.UNOPENED}


def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s).replace(" ", "")


# 『店頭買取価格表』を比較に含める切替（既定 OFF＝店頭は比較外・履歴のみ）。設定はこの1か所。
STOREFRONT_SWITCH_ENV = "SNS_MAISON_STOREFRONT_AS_NORMAL"
STOREFRONT_TITLE = "店頭買取価格表"
_STOREFRONT_EXCLUDE = ("限定", "のみ")   # 『店頭限定』『店頭のみ』は切替に関係なく比較外


def storefront_as_normal(env=None) -> bool:
    """切替が ON か（環境変数 SNS_MAISON_STOREFRONT_AS_NORMAL が 1/true/yes/on）。"""
    value = (os.environ if env is None else env).get(STOREFRONT_SWITCH_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


def is_storefront_title(title: str) -> bool:
    """表題が『店頭買取価格表』そのもの（『店頭限定』『店頭のみ』を含まない）か。"""
    title = _nfkc(title)
    return STOREFRONT_TITLE in title and not any(w in title for w in _STOREFRONT_EXCLUDE)


def classify_title(title: str, *, as_normal: bool | None = None) -> tuple[str, PriceKind, str]:
    """表題 → (table_type, price_kind, conditions_note)。読めなければ table_type が空。

    切替 ON のときだけ『店頭買取価格表』を通常価格（NORMAL）とし、conditions_note に表題を残す。"""
    if as_normal is None:
        as_normal = storefront_as_normal()
    if "店頭" in title:
        if as_normal and is_storefront_title(title):
            return "storefront", PriceKind.NORMAL, STOREFRONT_TITLE
        return "store_only", PriceKind.STORE_ONLY, "店頭限定"
    if re.search(r"pick|ピック", title, re.I):
        return "pickup", PriceKind.PICKUP, ""
    if "価格表" in title or "買取" in title:
        return "normal", PriceKind.NORMAL, ""
    return "", PriceKind.NORMAL, ""


def _ocr_box(image, box, *, lang="jpn", psm=7, scale=2.0):
    import cv2  # noqa: PLC0415
    crop = imaging.crop(image, box, pad=4)
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    _, b = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    b = cv2.resize(b, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    b = cv2.copyMakeBorder(b, 16, 16, 16, 16, cv2.BORDER_CONSTANT, value=255)
    return ocr.run_tesseract(cv2.cvtColor(b, cv2.COLOR_GRAY2BGR), lang=lang, psm=psm)


FULL_WIDTH = 1448     # 通常の画像の横幅。投稿によって小さい画像（1076px など）がある
BASE_WIDTH = 2600     # 小さい画像を拡大する先（2026-12-25 の2枚63価格で 1448〜2600 を比べ、最も正確だった）


def enlarge(image):
    """通常より小さい画像だけを拡大する。小さいままだと数字の線が切れたり隣とつながったりする。"""
    import cv2  # noqa: PLC0415
    w = image.shape[1]
    if w >= FULL_WIDTH * 0.97:
        return image
    f = BASE_WIDTH / w
    return cv2.resize(image, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)


# 商品名が商品マスタ・認識辞書に一致しないときだけ試す、別の読み取り条件（拡大率）
NAME_RETRY_SCALES = (1.0, 1.5, 3.0)


def read_name(image, box, matcher) -> str:
    """商品名を読む。照合できなければ拡大率を変えて読み直し、照合できた読みを採る。

    読み直しで得た商品は、最初の読みでも最も近い候補だったときだけ採る（別商品への取り違えを防ぐ）。
    どの読みも照合できなければ最初の読みを返す（確認待ちになる）。"""
    first = _nfkc(_ocr_box(image, box, psm=7)[0])
    if matcher is None or not first or matcher.match_name(first, game="pokemon")[1] != "none":
        return first
    near = matcher.candidates_for_name(first, k=2)
    if not near or (len(near) > 1 and near[0][1] - near[1][1] < 0.15):
        return first
    for scale in NAME_RETRY_SCALES:
        text = _nfkc(_ocr_box(image, box, psm=7, scale=scale)[0])
        if text and matcher.match_name(text, game="pokemon")[0] == near[0][0]:
            return text
    return first


class Parser:
    shop_id = "maison"
    version = "maison-5"
    identify_by = "name"      # 商品名（＋認識辞書の店舗別略称・OCR誤り）で engine が特定する

    def parse(self, image, ctx: Context) -> ParseResult:
        image = enlarge(image)
        H, W = image.shape[:2]
        result = ParseResult()
        # 表題・日付・ページ：上部の白文字の行のうち、最も大きい行＝表題、右上の小さい行＝日付・ページ
        top = image.copy()
        top[int(H * 0.16):] = 0
        tmask = imaging.color_mask(top, "w", {"w": TEXT_WHITE})
        heads = imaging.text_lines(tmask, join=max(4, int(W * 0.012)), min_h=int(H * 0.006),
                                   max_h=int(H * 0.08), min_w=int(W * 0.04))
        title_box = max(heads, key=lambda b: b[3], default=None)
        small = [b for b in heads if title_box and b[3] < title_box[3] * 0.6 and b[0] > W * 0.55]
        title = _ocr_box(image, title_box, psm=7, scale=1.0)[0] if title_box else ""
        head = _ocr_box(image, max(small, key=lambda b: b[0]), lang="eng", psm=7, scale=2.5)[0] if small else ""
        title, head = _nfkc(title), _nfkc(head)
        m = re.search(r"(20\d\d)/(\d{1,2})/(\d{1,2})", head)
        result.pop_date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""
        pm = re.search(r"/(\d)\D{1,3}(\d)$", head)
        page = f"{pm.group(1)}-{pm.group(2)}" if pm else ""
        table, kind, note = classify_title(title)
        if not table:
            result.layout_ok = False
            result.notes.append(f"表題を読めない（{title}）")
        result.notes.append(f"表題={title} 右上={head}")
        # 白文字の行
        body = image.copy()
        body[:(title_box[1] + title_box[3] + 4) if title_box else int(H * 0.11)] = 0
        body[int(H * 0.93):] = 0
        mask = imaging.color_mask(body, "w", {"w": TEXT_WHITE})
        lines = imaging.text_lines(mask, join=max(4, int(W * 0.008)), min_h=int(H * 0.008),
                                   max_h=int(H * 0.08), min_w=int(W * 0.03))
        # 価格の行：pricecell で4桁以上の数字列として読めるもの（右寄せ）
        priced = []
        for box in lines:
            if box[2] > W * 0.45:
                continue
            cell = imaging.crop(image, box, pad=3)
            tm = imaging.color_mask(cell, "w", {"w": TEXT_WHITE})
            gl = pricecell.glyphs(tm)
            if not gl or len(pricecell.price_run(gl, max(g[3] for g in gl))) < 5:
                continue      # 「¥」＋4桁以上でなければ価格の行ではない
            reading = pricecell.read_cell(pricecell.text_mask(cell, text_mask=tm, trim=0.0))
            if reading.price is not None and reading.price >= 1000 or "不一致" in reading.reason:
                priced.append((box, reading))
        if not priced:
            result.layout_ok = False
            result.notes.append("価格の行が見つからない")
            return result
        cols = imaging.cluster_1d([b[0] + b[2] for b, _ in priced], W * 0.04)
        panels = []
        for ci, cx in enumerate(cols):
            col = sorted(((b, r) for b, r in priced if abs(b[0] + b[2] - cx) <= W * 0.04), key=lambda t: t[0][1])
            group = []
            for b, r in col:
                if group and b[1] - (group[-1][0][1] + group[-1][0][3]) > group[-1][0][3] * 1.6:
                    panels.append((ci, group))
                    group = []
                group.append((b, r))
            if group:
                panels.append((ci, group))
        rows = imaging.cluster_1d([g[0][0][1] for _, g in panels], H * 0.05)
        result.layout = f"{len(cols)}x{len(rows)} {table}"
        for ci, group in panels:
            row = 1 + min(range(len(rows)), key=lambda i: abs(rows[i] - group[0][0][1]))
            col = ci + 1
            first = group[0][0]
            labels = [self._left_of(lines, b) for b, _ in group]
            left = min([lb[0] for lb in labels if lb] + [first[0]])
            name_box = self._name_above(lines, first, left)
            raw_name = read_name(image, name_box, ctx.matcher) if name_box else ""
            last = group[-1][0]
            region_top = name_box[1] if name_box else first[1]
            region = (int(left) - 4, region_top - 4, int(last[0] + last[2] - left) + 8,
                      last[1] + last[3] - region_top + 8)
            crop_key = f"{page or 'p'}-r{row}c{col}"
            result.crops[crop_key] = imaging.crop(image, region)   # 確認画面用（商品名〜価格の部分）
            for (box, reading), lb in zip(group, labels):
                label = _nfkc(_ocr_box(image, lb, psm=7)[0]) if lb else ""
                cond = next((c for k, c in _LABEL.items() if k in label), Condition.UNKNOWN)
                obs = ctx.observation(
                    slot=f"{page or 'p'}-r{row}c{col}", row=row, col=col, page=page, table_type=table,
                    raw_name=raw_name, game_type="pokemon", product_type="box",
                    condition=cond, raw_condition=label, price=reading.price, price_text=reading.text,
                    price_kind=kind, conditions_note=note,
                    availability=reading.availability if reading.price is not None else Availability.UNDETERMINED,
                    ocr_text=reading.text,
                    confidence=reading.confidence, match_method="none", pop_date=result.pop_date)
                if reading.reason:
                    obs.pend(reading.reason)
                result.observations.append(obs)
        return result

    @staticmethod
    def _left_of(lines, box):
        """同じ高さで左にある文字の行（状態ラベル）。"""
        cy = box[1] + box[3] / 2
        cands = [l for l in lines if l[0] + l[2] <= box[0] + 2 and abs(l[1] + l[3] / 2 - cy) <= box[3] * 0.5
                 and box[0] - (l[0] + l[2]) <= box[2] * 1.2]
        return max(cands, key=lambda l: l[0]) if cands else None

    @staticmethod
    def _name_above(lines, first, left):
        """最初の価格行のすぐ上で、左端がそろう行（商品名）。"""
        cands = [l for l in lines if l[1] + l[3] <= first[1] and first[1] - (l[1] + l[3]) <= first[3] * 2.2
                 and abs(l[0] - left) <= first[3] * 1.2]
        return max(cands, key=lambda l: l[1]) if cands else None
