"""価格欄（1つの価格だけを含む矩形）の読み取り。全店舗共通。

文字と背景を色で分け、文字だけの白黒画像にしてから2通りの条件で数字OCRし、両方が一致した
ときだけ価格とする（一致しなければ確認待ち）。数字がなく記号だけの場合は「―」（横棒）と
それ以外（〆・× など）を区別し、どちらも0円にはしない。"""
from dataclasses import dataclass

from . import ocr
from .models import Availability


@dataclass
class CellReading:
    price: int | None
    availability: Availability
    text: str            # OCR が読んだ文字列（2回分を「｜」で連結）
    confidence: float
    reason: str = ""     # 確認待ちの理由
    mark: str = ""       # 数字なしの記号：dash | mark | ""


def _cv():
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    return cv2, np


def text_mask(cell, background_mask=None, *, text_mask=None, trim: float = 0.06):
    """文字の画素=255。background_mask（背景=255）の反転、または text_mask をそのまま使う。"""
    cv2, np = _cv()
    mask = text_mask if text_mask is not None else cv2.bitwise_not(background_mask)
    h, w = mask.shape[:2]
    ty, tx = int(h * trim), int(w * trim * 0.5)
    inner = np.zeros_like(mask)
    inner[ty:h - ty, tx:w - tx] = mask[ty:h - ty, tx:w - tx]
    inner = cv2.morphologyEx(inner, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    return inner


def glyphs(mask):
    """連結成分 (x, y, w, h)。ごく小さなノイズは除く。"""
    cv2, _ = _cv()
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    return sorted((int(x), int(y), int(w), int(h)) for x, y, w, h, area in stats[1:] if area >= 8)


def price_run(gl, maxh):
    """右端から、文字間の隙間が小さい範囲だけを価格の文字列とする（左の「シュリンクなし」等を除く）。"""
    big = sorted((g for g in gl if g[3] >= 0.8 * maxh), key=lambda g: g[0])
    run = big[-1:]
    for g in reversed(big[:-1]):
        if run[0][0] - (g[0] + g[2]) <= 0.9 * maxh:
            run.insert(0, g)
        else:
            break
    return run


def erase_glyph(mask, glyph):
    """連結成分 glyph（外接矩形）だけを消した複製。斜体の「¥」は右端が隣の数字の矩形に入り込み、
    切り出すと残った線が「1」と読まれる（例 12,500 → 112,500）ため、数字を読む前に使う。"""
    cv2, _ = _cv()
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    out = mask.copy()
    for i in range(1, n):
        if tuple(int(v) for v in stats[i][:4]) == tuple(glyph):
            out[labels == i] = 0
    return out


def broken_lead(gl, run, maxh) -> bool:
    """「¥」と先頭の数字の間に、数字の列に入らなかった大きめの破片があるか。先頭の数字が途中で切れて
    読み飛ばされ、桁の足りない価格になる（例 22,000 → 2,000）のを見つける。カンマの高さは対象外。"""
    lead, first = run[0], run[1]
    return any(g not in run and g[3] >= 0.4 * maxh and lead[0] + lead[2] - 2 <= g[0] and g[0] + g[2] <= first[0] + 2
               for g in gl)


def _render(mask, box, scale: float, pad: int):
    cv2, np = _cv()
    x0, y0, x1, y1 = box
    crop = mask[y0:y1, x0:x1]
    crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    crop = cv2.copyMakeBorder(255 - crop, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
    _, crop = cv2.threshold(crop, 128, 255, cv2.THRESH_BINARY)
    return cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR)


def read_cell(mask, *, currency_prefix: bool = True) -> CellReading:
    """mask: text_mask() の結果。currency_prefix=True なら先頭の「¥」を数字OCRの前に除く。

    「¥」を消した画像の2回読みが一致しなければ、消さない画像でも2回読む。どちらの場合も
    2回の一致がなければ価格にしない（確認待ち）。"""
    reading = _read(mask, currency_prefix=currency_prefix, erase=currency_prefix)
    if currency_prefix and reading.reason:
        plain = _read(mask, currency_prefix=True, erase=False)
        if plain.price is not None and not plain.reason:
            return plain
    return reading


def _read(mask, *, currency_prefix: bool, erase: bool) -> CellReading:
    gl = glyphs(mask)
    if not gl:
        return CellReading(None, Availability.NO_PRICE, "", 1.0)
    H, W = mask.shape[:2]
    maxh = max(g[3] for g in gl)
    if maxh < H * 0.18:
        if any(g[2] >= g[3] * 2.5 and g[2] >= W * 0.05 for g in gl):
            return CellReading(None, Availability.NO_PRICE, "―", 0.9, mark="dash")
        return CellReading(None, Availability.NO_PRICE, "", 0.9)
    run = price_run(gl, maxh)
    if len(run) <= 2:
        # 数字列ではない記号だけ（〆・× など）：停止扱い。0円にはしない
        return CellReading(None, Availability.STOPPED, "記号", 0.8, mark="mark")
    digits = run[1:] if currency_prefix else run
    broken = currency_prefix and broken_lead(gl, run, maxh)
    x0 = digits[0][0]
    x1 = max(g[0] + g[2] for g in run)
    near = [g for g in gl if g[0] >= run[0][0] - 2]
    y0 = min(g[1] for g in near)
    y1 = max(g[1] + g[3] for g in near)
    if erase:
        mask = erase_glyph(mask, run[0])
    texts, confs, values = [], [], []
    for scale, psm in ((48 / max(1, y1 - y0), 7), (64 / max(1, y1 - y0), 8)):
        image = _render(mask, (max(0, x0 - 2), max(0, y0 - 2), x1 + 2, y1 + 2), scale, 24)
        text, conf = ocr.run_tesseract(image, lang="eng", psm=psm, whitelist="0123456789,.")
        price, avail, reason = ocr.parse_price(text)
        texts.append(text)
        confs.append(conf)
        values.append((price, avail, reason))
    (p1, a1, r1), (p2, a2, r2) = values
    joined = "｜".join(texts)
    if broken:
        return CellReading(p1 if p1 is not None else p2, Availability.UNDETERMINED, joined, min(confs) * 0.5,
                           reason=f"先頭の数字が欠けている可能性（{joined}）")
    if p1 is not None and p1 == p2 and not r1:
        # 条件の違う2回の読みが一致したことを信頼度の根拠にする（Tesseract の文字信頼度は
        # 数字だけの行では較正されておらず、正しい読みでも低く出るため補助にとどめる）
        return CellReading(p1, Availability.AVAILABLE, joined, max(0.85, min(confs)))
    reason = r1 or r2 or (f"2回のOCRが不一致（{texts[0]}／{texts[1]}）" if p1 != p2 else "価格を読めない")
    best = p1 if p1 is not None else p2
    return CellReading(best, Availability.AVAILABLE if best is not None else Availability.UNDETERMINED,
                       joined, min(confs) * 0.5, reason=reason)
