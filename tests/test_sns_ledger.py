"""処理済み台帳とエンジンの再処理規則（同じ画像を何度も解析しない）。"""
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pokemon_box.sns_ocr.ledger import FAILED, MAX_ATTEMPTS, PARSED, STOPPED, Ledger

HAS_CV = importlib.util.find_spec("cv2") is not None
HAS_TESS = bool(os.environ.get("SNS_OCR_TESSERACT") or shutil.which("tesseract"))


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = Ledger(self.tmp / "ledger.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_new_then_processed(self):
        self.assertEqual(self.ledger.should_parse("a", "v1"), (True, "新しい画像"))
        self.ledger.mark("a", status=PARSED, parser_version="v1")
        self.assertEqual(self.ledger.should_parse("a", "v1"), (False, "処理済み"))
        self.assertTrue(self.ledger.should_parse("a", "v2")[0])          # 読み取りの版が変われば再処理

    def test_failures_stop_after_the_cap_and_only_manual_retry_resets(self):
        for i in range(MAX_ATTEMPTS):
            row = self.ledger.fail("a", "OCR timeout")
        self.assertEqual(row["status"], STOPPED)
        self.assertFalse(self.ledger.should_parse("a", "v1")[0])          # 無限ループ防止
        self.assertTrue(self.ledger.should_parse("a", "v1", retry_failed=True)[0])
        self.assertEqual(self.ledger.get("a")["attempts"], 0)

    def test_failed_below_cap_is_retried_automatically(self):
        self.assertEqual(self.ledger.fail("a", "x")["status"], FAILED)
        self.assertEqual(self.ledger.should_parse("a", "v1"), (True, "失敗した画像の再処理"))

    def test_save_is_atomic_and_reloads(self):
        self.ledger.mark("a", status=PARSED, parser_version="v1", shop_id="bancho", dhash="01")
        self.ledger.save()
        again = Ledger(self.tmp / "ledger.json")
        self.assertEqual(again.get("a")["status"], PARSED)
        self.assertFalse((self.tmp / "ledger.tmp").exists())
        self.assertEqual(again.duplicates_of("bancho"), [("a", "", "01")])


class ApplyMetaTests(unittest.TestCase):
    def obs(self, game, ptype="box"):
        from pokemon_box.sns_ocr.models import SnsObservation
        return SnsObservation(shop_id="daruma_nagano", image_id="i", image_name="a.jpeg", slot="r1c1",
                              row=1, col=1, game_type=game, product_type=ptype)

    def test_shrink_text_does_not_set_one_piece_condition(self):
        from pokemon_box.models import Condition
        from pokemon_box.sns_ocr.engine import apply_meta
        from pokemon_box.sns_ocr.models import Review
        o = self.obs("one_piece")
        apply_meta(o, {"condition_hint": "sealed", "condition_text": "シュリンク付き"})
        self.assertEqual(o.condition, Condition.UNKNOWN)
        self.assertEqual(o.review, Review.PENDING)

    def test_matching_text_sets_condition_and_post_fields(self):
        from pokemon_box.models import Condition
        from pokemon_box.sns_ocr.engine import apply_meta
        o = self.obs("pokemon")
        apply_meta(o, {"condition_hint": "sealed", "condition_text": "シュリンク付き", "post_id": "9",
                       "conditions_note": "店頭限定"})
        self.assertEqual((o.condition, o.post_id, o.conditions_note), (Condition.SEALED, "9", "店頭限定"))
        p = self.obs("one_piece")
        apply_meta(p, {"condition_hint": "unopened", "condition_text": "テープ付き"})
        self.assertEqual(p.condition, Condition.UNOPENED)

    def test_excluded_stays_rejected(self):
        from pokemon_box.sns_ocr.models import Review
        o = self.obs("pokemon")
        o.review = Review.REJECTED
        o.pend("商品ID未確定")
        self.assertEqual(o.review, Review.REJECTED)


@unittest.skipUnless(HAS_CV and HAS_TESS, "OpenCV・Tesseract がある環境だけ")
class EngineReprocessTests(unittest.TestCase):
    def setUp(self):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.tmp = Path(tempfile.mkdtemp())
        self.master = self.tmp / "master.csv"
        self.master.write_text("商品ID,商品名,商品種別,発売日,別名・表記揺れ,ゲーム,区分,公式正式名称\n"
                               "p1,テスト,ポケカBOX,,テスト,pokemon,box,\n", encoding="utf-8")
        img = np.full((1300, 1050, 3), 250, np.uint8)
        cv2.rectangle(img, (0, 0), (1050, 150), (30, 30, 120), -1)
        cv2.rectangle(img, (50, 260), (310, 520), (90, 120, 60), -1)
        cv2.rectangle(img, (20, 540), (340, 580), (0, 230, 250), -1)
        cv2.putText(img, "Y8,000", (80, 573), cv2.FONT_HERSHEY_DUPLEX, 1.1, (30, 30, 220), 2)
        self.img = img

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, img=None):
        path = self.tmp / name
        self.cv2.imwrite(str(path), self.img if img is None else img)
        return path

    def run_store(self, images, **kw):
        from pokemon_box.sns_ocr.engine import run_store
        return run_store("bancho", images, master_path=self.master, data_dir=self.tmp / "data", **kw)

    def test_second_run_reads_nothing_again(self):
        a = self.write("a.jpeg")
        self.run_store([a])
        with mock.patch("pokemon_box.sns_ocr.engine._parse", side_effect=AssertionError("再OCRした")):
            out = self.run_store([a])
        self.assertTrue(out["images"][0]["cached"])

    def test_duplicate_detected_across_runs(self):
        self.run_store([self.write("a.jpeg")])
        b = self.write("b.jpeg", self.cv2.resize(self.img, None, fx=0.7, fy=0.7))
        out = self.run_store([b])
        self.assertIn("重複画像", out["images"][0]["status"])
        out = self.run_store([b])                                          # 次回も読まない
        self.assertIn("重複画像", out["images"][0]["status"])

    def test_price_change_only_is_not_a_duplicate(self):
        self.run_store([self.write("a.jpeg")])
        changed = self.img.copy()
        self.cv2.rectangle(changed, (20, 540), (340, 580), (0, 230, 250), -1)
        self.cv2.putText(changed, "Y9,500", (80, 573), self.cv2.FONT_HERSHEY_DUPLEX, 1.1, (30, 30, 220), 2)
        out = self.run_store([self.write("b.jpeg", changed)])
        self.assertEqual(out["images"][0]["status"], "ok")      # 見た目が近くても価格が違えば新しい POP

    def test_resume_after_time_limit(self):
        a = self.write("a.jpeg")
        other = self.img.copy()
        self.cv2.rectangle(other, (20, 540), (340, 580), (0, 230, 250), -1)
        self.cv2.putText(other, "Y7,200", (80, 573), self.cv2.FONT_HERSHEY_DUPLEX, 1.1, (30, 30, 220), 2)
        b = self.write("b.jpeg", other)
        first = self.run_store([a, b], timeout_seconds=1e-9)
        self.assertEqual({r["status"] for r in first["images"]}, {"未処理（時間上限）"})
        second = self.run_store([a, b])
        self.assertEqual([r["status"] for r in second["images"]], ["ok", "ok"])

    def test_failed_image_retried_then_stopped(self):
        bad = self.tmp / "bad.jpeg"
        bad.write_bytes(b"broken")
        for _ in range(3):
            out = self.run_store([bad])
        self.assertIn("試行3回", out["images"][0]["status"])
        out = self.run_store([bad])
        self.assertIn("停止", out["images"][0]["status"])                   # 上限後は自動で再試行しない

    def test_post_meta_added_later_needs_no_ocr(self):
        a = self.write("a.jpeg")
        self.run_store([a])
        meta = {"a.jpeg": {"posted_at": "2026-12-19T12:40:00+09:00", "post_id": "123",
                           "source_url": "https://x.com/s/status/123", "condition_hint": "sealed",
                           "condition_text": "シュリンク付き"}}
        with mock.patch("pokemon_box.sns_ocr.engine._parse", side_effect=AssertionError("再OCRした")):
            out = self.run_store([a], meta=meta)
        self.assertTrue(all(o.post_id == "123" for o in out["observations"]))


if __name__ == "__main__":
    unittest.main()
