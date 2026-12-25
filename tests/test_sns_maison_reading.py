"""メゾンの読み取り改善：斜体の「¥」の写り込みの除去と、商品名の読み直し。"""
import importlib.util
import unittest
from unittest import mock

HAS_CV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None


class FakeMatcher:
    """match_name は完全一致だけ。candidates_for_name は渡された候補を返す。"""

    def __init__(self, names, near):
        self.names, self.near = names, near

    def match_name(self, raw, *, game=""):
        pid = self.names.get(raw, "")
        return pid, "name" if pid else "none", ""

    def candidates_for_name(self, raw, k=3):
        return self.near[:k]


class ReadNameTests(unittest.TestCase):
    def read(self, texts, matcher):
        from pokemon_box.sns_ocr.stores import maison
        with mock.patch.object(maison, "_ocr_box", side_effect=[(t, 0.9) for t in texts]) as m:
            return maison.read_name(None, None, matcher), m.call_count

    def test_first_match_is_not_reread(self):
        self.assertEqual(self.read(["アビスアイ"], FakeMatcher({"アビスアイ": "p1"}, [])), ("アビスアイ", 1))

    def test_reread_accepts_nearest_candidate(self):
        m = FakeMatcher({"アビスアイ": "p1"}, [("p1", 0.80), ("p2", 0.36)])
        self.assertEqual(self.read(["アピスアイ", "アピスアイ", "アビスアイ"], m), ("アビスアイ", 3))

    def test_reread_of_another_product_is_refused(self):
        m = FakeMatcher({"ロストアビス": "p2"}, [("p1", 0.80), ("p2", 0.36)])
        self.assertEqual(self.read(["アピスアイ", "ロストアビス", "", ""], m)[0], "アピスアイ")

    def test_close_candidates_are_left_for_review(self):
        m = FakeMatcher({"ブラックボルト": "p1"}, [("p1", 0.90), ("p2", 0.85)])
        self.assertEqual(self.read(["ブラックボルトD"], m), ("ブラックボルトD", 1))


@unittest.skipUnless(HAS_CV, "OpenCV が無い環境")
class CurrencyMarkTests(unittest.TestCase):
    def mask(self):
        import numpy as np
        m = np.zeros((40, 200), np.uint8)
        for i in range(30):                       # 斜めの「¥」の代わり：右上が隣の数字の範囲に入る
            m[35 - i, 5 + i:12 + i] = 255
        for x in (32, 60, 88, 116):               # 数字の代わり
            m[12 if x == 32 else 6:36, x:x + 14] = 255
        return m

    def test_erase_removes_only_the_mark(self):
        from pokemon_box.sns_ocr import pricecell
        m = self.mask()
        gl = pricecell.glyphs(m)
        out = pricecell.erase_glyph(m, gl[0])
        self.assertEqual(pricecell.glyphs(out), gl[1:])

    def test_disagreeing_reads_stay_pending(self):
        from pokemon_box.sns_ocr import ocr, pricecell
        with mock.patch.object(ocr, "run_tesseract", side_effect=[("112,500", .9), ("12,500", .9)] * 2):
            self.assertTrue(pricecell.read_cell(self.mask()).reason)

    def test_falls_back_to_the_unerased_image(self):
        from pokemon_box.sns_ocr import ocr, pricecell
        reads = [("5,300", .9), (",300", .9), ("5,300", .9), ("5,300", .9)]
        with mock.patch.object(ocr, "run_tesseract", side_effect=reads):
            r = pricecell.read_cell(self.mask())
        self.assertEqual((r.price, r.reason), (5300, ""))


if __name__ == "__main__":
    unittest.main()
