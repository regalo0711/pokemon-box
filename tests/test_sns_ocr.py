"""SNS POP 画像認識（実証段階）の試験。

標準ライブラリだけで動く試験（価格文字列の解釈・安全装置・有効価格の決定・商品マスタ照合・
正式ルートからの分離）と、OpenCV・Tesseract がある環境でだけ動く画像の試験（合成画像による
異常系・反証）に分ける。実際のPOP画像・正解データは非公開フォルダにあり、ここでは使わない。"""
import ast
import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from pokemon_box.models import Condition
from pokemon_box.sns_ocr import safety
from pokemon_box.sns_ocr.matching import Matcher, MasterItem, ReferenceIndex
from pokemon_box.sns_ocr.models import Availability, PriceKind, Review, SnsObservation
from pokemon_box.sns_ocr.ocr import parse_price
from pokemon_box.sns_ocr.registry import STORES, parser_for
from pokemon_box.sns_ocr.resolve import resolve

ROOT = Path(__file__).resolve().parents[1]
HAS_CV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None
HAS_TESS = bool(os.environ.get("SNS_OCR_TESSERACT") or shutil.which("tesseract"))


def obs(**kw):
    base = dict(shop_id="bancho", image_id="i1", image_name="a.jpeg", slot="r1c1", row=1, col=1,
                product_id="p1", game_type="pokemon", product_type="box", condition=Condition.SEALED,
                price=10000, price_kind=PriceKind.NORMAL, availability=Availability.AVAILABLE,
                confidence=0.9, pop_date="2026-12-19")
    base.update(kw)
    return SnsObservation(**base)


class PriceTextTests(unittest.TestCase):
    def test_marks_are_never_zero_yen(self):
        for text, state in (("×", Availability.STOPPED), ("〆買取停止", Availability.STOPPED),
                            ("―", Availability.UNDETERMINED), ("ー", Availability.UNDETERMINED),
                            ("", Availability.NO_PRICE)):
            price, avail, _ = parse_price(text)
            self.assertIsNone(price, text)
            self.assertEqual(avail, state, text)

    def test_digit_grouping_must_be_consistent(self):
        self.assertEqual(parse_price("¥12,500")[0], 12500)
        self.assertEqual(parse_price("12.500")[0], 12500)       # 「,」を「.」と読む誤りは許す
        for broken in ("12,50", "1,2500", "125,00"):
            price, avail, reason = parse_price(broken)
            self.assertIsNone(price, broken)
            self.assertIn("桁区切り", reason)

    def test_out_of_range_and_odd_last_digit(self):
        self.assertIsNone(parse_price("7")[0])                  # ¥ を 7 と読んだ欠片
        self.assertIsNone(parse_price("12,000,000")[0])         # 安全上限 1,000万円を超える
        price, _, reason = parse_price("12,507")
        self.assertEqual(price, 12507)
        self.assertIn("1の位", reason)                          # 桁の誤認識の疑い → 確認待ち


class SafetyTests(unittest.TestCase):
    def check(self, o):
        safety.basic_checks(o)
        safety.finalize(o)
        return o

    def test_clean_observation_is_auto(self):
        self.assertEqual(self.check(obs()).review, Review.AUTO)

    def test_each_doubt_makes_it_pending(self):
        cases = {"商品ID未確定": dict(product_id=""), "商品状態が未確定": dict(condition=Condition.UNKNOWN),
                 "認識信頼度が低い": dict(confidence=0.4), "掲載日・投稿日時が不明": dict(pop_date="")}
        for reason, kw in cases.items():
            o = self.check(obs(**kw))
            self.assertEqual(o.review, Review.PENDING, reason)
            self.assertTrue(any(r.startswith(reason) for r in o.review_reasons), o.review_reasons)

    def test_stop_marks_are_never_auto(self):
        for state in (Availability.STOPPED, Availability.NO_PRICE, Availability.UNDETERMINED):
            o = self.check(obs(price=None, availability=state))
            self.assertEqual(o.review, Review.PENDING, state)

    def test_shrink_reversal_is_caught(self):
        a = obs(condition=Condition.SEALED, price=5000)
        b = obs(condition=Condition.UNSEALED, price=6000)
        safety.cross_checks([a, b])
        self.assertIn("シュリンクあり＜なし（状態の逆転の疑い）", a.review_reasons)
        self.assertIn("シュリンクあり＜なし（状態の逆転の疑い）", b.review_reasons)

    def test_carton_not_above_box_is_caught(self):
        box = obs(game_type="one_piece", condition=Condition.UNOPENED, price=20000)
        carton = obs(game_type="one_piece", condition=Condition.UNOPENED, product_type="carton",
                     price_kind=PriceKind.CARTON, price=18000)
        safety.cross_checks([box, carton])
        self.assertTrue(carton.review_reasons and box.review_reasons)

    def test_price_jump_and_count_drop(self):
        o = obs(price=30000)
        safety.jump_check(o, 10000)
        self.assertTrue(o.review_reasons)
        self.assertTrue(safety.count_drop(80, 30))
        self.assertEqual(safety.count_drop(80, 70), "")


class ResolveTests(unittest.TestCase):
    def auto(self, **kw):
        o = obs(**kw)
        safety.basic_checks(o)
        safety.finalize(o)
        return o

    def test_highest_price_is_not_simply_taken(self):
        old = self.auto(pop_date="2026-12-17", price=20000)
        new = self.auto(pop_date="2026-12-19", price=15000)
        eff = resolve([old, new])
        self.assertEqual(list(eff.values())[0].price, 15000)
        self.assertEqual(old.review, Review.REJECTED)

    def test_old_pop_does_not_overwrite_newer_effective_price(self):
        o = self.auto(pop_date="2026-12-17")
        key = ("bancho", "p1", "pokemon", "sealed", "normal", "")
        eff = resolve([o], current={key: {"when": "2026-12-19", "price": 9000}})
        self.assertEqual(eff, {})
        self.assertIn("古いPOP（前回の有効価格より古い）", o.review_reasons)

    def test_same_day_conflict_without_correction_order_is_pending(self):
        a = self.auto(price=15000, image_id="i1")
        b = self.auto(price=16000, image_id="i2")
        self.assertEqual(resolve([a, b]), {})
        self.assertEqual({a.review, b.review}, {Review.PENDING})

    def test_correction_post_wins_when_post_times_differ(self):
        a = self.auto(price=15000, posted_at="2026-12-19T12:00", image_id="i1")
        b = self.auto(price=16000, posted_at="2026-12-19T12:40", image_id="i2")
        eff = resolve([a, b])      # 同じ日の訂正：投稿日時の新しい方だけが有効
        self.assertEqual([o.price for o in eff.values()], [16000])
        self.assertEqual(a.review, Review.REJECTED)

    def test_duplicate_same_price_is_kept_once(self):
        a = self.auto(image_id="i1")
        b = self.auto(image_id="i2")
        eff = resolve([a, b])
        self.assertEqual(len(eff), 1)
        self.assertEqual(sorted(str(o.review) for o in (a, b)), ["auto", "rejected"])

    def test_store_only_and_carton_are_separate_keys(self):
        normal = self.auto(price=13000)
        shop = self.auto(price=14000, price_kind=PriceKind.STORE_ONLY, conditions_note="店頭限定")
        eff = resolve([normal, shop])
        self.assertEqual(sorted(o.price for o in eff.values()), [13000, 14000])


class MatcherTests(unittest.TestCase):
    def setUp(self):
        self.m = Matcher([MasterItem("p1", "ホワイトフレア", ("ホワイトフレア",), "pokemon", "box"),
                          MasterItem("p2", "ホワイトフレアDX", ("ホワイトフレア DX",), "pokemon", "box"),
                          MasterItem("p3", "30th CELEBRATION", ("30th CELEBRATION",), "pokemon", "box")])

    def test_exact_name(self):
        self.assertEqual(self.m.match_name("ホワイトフレア")[0], "p1")

    def test_truncated_or_unknown_names_are_not_linked(self):
        self.assertEqual(self.m.match_name("※ポケセン段ボール未開封 …")[0], "")
        self.assertEqual(self.m.match_name("")[0], "")

    def test_reference_needs_an_approver(self):
        with self.assertRaises(ValueError):
            ReferenceIndex().add("bancho", "p1", [0.1], source="x", approved_by="")


class StructureTests(unittest.TestCase):
    def test_every_store_is_registered_and_loadable(self):
        if not HAS_CV:
            self.skipTest("OpenCV なし")
        for shop in STORES:
            p = parser_for(shop)
            self.assertEqual(p.shop_id, shop)
            self.assertTrue(p.version)

    def test_unknown_store_is_refused(self):
        with self.assertRaises(KeyError):
            parser_for("lounge")

    def test_official_route_never_imports_sns_ocr(self):
        for path in (ROOT / "src" / "pokemon_box").glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [getattr(node, "module", None) or ""] + [a.name for a in node.names]
                    self.assertFalse(any("sns_ocr" in n for n in names), path.name)
        for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
            if wf.name == "sns-ocr.yml":      # SNS 専用のワークフロー（既存の定期更新とは別）
                text = wf.read_text(encoding="utf-8")
                # 第6段階：毎時の定期実行。既存の定期更新を待機中に取り消さないよう gate が先に確認する
                self.assertIn("cron: '37 * * * *'", text)
                self.assertIn("needs: gate", text)
                self.assertIn("sheets-test.yml", text)
                self.assertIn("group: pokemon-box-official-sheet", text)
                self.assertIn("cancel-in-progress: false", text)
                # 本番は本番用フォルダ、検証は検証用フォルダと一時コピー（test_target）
                self.assertIn("vars.SNS_PROD_DRIVE_FOLDER_ID || vars.SNS_DRIVE_FOLDER_ID", text)
                self.assertIn("python3 -m pokemon_box.test_target", text)
                self.assertNotIn("HISTORY_SPREADSHEETS }}\n          SNS", text)
                continue
            self.assertNotIn("sns_ocr", wf.read_text(encoding="utf-8"), wf.name)

    def test_shops_stay_without_collectors(self):
        from pokemon_box.shops import SHOPS
        by_id = {s.shop_id: s for s in SHOPS}
        for shop in ("maison", "bancho", "daruma_nagano"):
            self.assertIsNone(by_id[shop].collector, shop)


@unittest.skipUnless(HAS_CV and HAS_TESS, "OpenCV・Tesseract がある環境だけ")
class SyntheticImageTests(unittest.TestCase):
    """合成画像による異常系。実際のPOPは使わない。"""

    def setUp(self):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.tmp = Path(tempfile.mkdtemp())
        self.master = self.tmp / "master.csv"
        self.master.write_text("商品ID,商品名,商品種別,発売日,別名・表記揺れ,ゲーム,区分,公式正式名称\n"
                               "p1,テスト,ポケカBOX,,テスト,pokemon,box,\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bancho_like(self, prices, *, legend=True):
        """番長風：白地に商品（灰色の四角）＋黄帯（赤字）＋赤帯（白字）。"""
        cv2, np = self.cv2, self.np
        img = np.full((1300, 1050, 3), 250, np.uint8)
        cv2.rectangle(img, (0, 0), (1050, 150), (30, 30, 120), -1)
        if legend:
            cv2.rectangle(img, (0, 150), (1050, 200), (235, 245, 250), -1)
        for i, (top, bottom) in enumerate(prices):
            x = 20 + i * 340
            cv2.rectangle(img, (x + 30, 260), (x + 290, 520), (90 + i * 40, 120, 60), -1)
            cv2.rectangle(img, (x, 540), (x + 320, 580), (0, 230, 250), -1)
            cv2.putText(img, top, (x + 60, 573), cv2.FONT_HERSHEY_DUPLEX, 1.1, (30, 30, 220), 2)
            if bottom is not None:
                cv2.rectangle(img, (x, 584), (x + 320, 624), (40, 40, 215), -1)
                cv2.putText(img, bottom, (x + 60, 617), cv2.FONT_HERSHEY_DUPLEX, 1.1, (255, 255, 255), 2)
        cv2.rectangle(img, (0, 1210), (1050, 1300), (30, 30, 120), -1)
        return img

    def run_engine(self, images, **kw):
        from pokemon_box.sns_ocr.engine import run_store
        return run_store("bancho", images, master_path=self.master, data_dir=self.tmp / "data", **kw)

    def test_corrupt_image_fails_alone(self):
        good = self.tmp / "good.jpeg"
        self.cv2.imwrite(str(good), self.bancho_like([("Y8,000", "Y6,500")]))
        bad = self.tmp / "bad.jpeg"
        bad.write_bytes(b"not an image")
        out = self.run_engine([good, bad], use_cache=False)
        status = {r["image"]: r["status"] for r in out["images"]}
        self.assertTrue(status["bad.jpeg"].startswith("失敗"))
        self.assertEqual(status["good.jpeg"], "ok")

    def test_reencoded_duplicate_is_not_counted_twice(self):
        img = self.bancho_like([("Y8,000", "Y6,500")])
        a, b = self.tmp / "a.jpeg", self.tmp / "b.jpeg"
        self.cv2.imwrite(str(a), img)
        self.cv2.imwrite(str(b), self.cv2.resize(img, None, fx=0.8, fy=0.8), [self.cv2.IMWRITE_JPEG_QUALITY, 60])
        out = self.run_engine([a, b], use_cache=False)
        self.assertTrue(any("重複画像" in r["status"] for r in out["images"]))

    def test_cache_skips_second_parse_and_unknown_products_stay_pending(self):
        a = self.tmp / "a.jpeg"
        self.cv2.imwrite(str(a), self.bancho_like([("Y8,000", "Y6,500"), ("Y9,000", None)]))
        first = self.run_engine([a])
        second = self.run_engine([a])
        self.assertTrue(second["images"][0]["cached"])
        self.assertEqual(len(first["observations"]), len(second["observations"]))
        # 参照画像が無い＝商品を特定できないので、価格が読めても自動採用しない
        self.assertTrue(all(o.review != Review.AUTO for o in second["observations"]))

    def test_time_limit_leaves_the_rest_for_next_run(self):
        a = self.tmp / "a.jpeg"
        self.cv2.imwrite(str(a), self.bancho_like([("Y8,000", "Y6,500")]))
        b = self.tmp / "b.jpeg"
        self.cv2.imwrite(str(b), self.bancho_like([("Y7,000", "Y5,500")]))
        out = self.run_engine([a, b], use_cache=False, timeout_seconds=1e-9)
        self.assertTrue(any(r["status"] == "未処理（時間上限）" for r in out["images"]))

    def test_layout_change_is_flagged(self):
        """価格帯の無いデザイン（デザイン変更）→ レイアウト不一致として何も採用しない。"""
        img = self.np.full((1300, 1050, 3), 250, self.np.uint8)
        a = self.tmp / "plain.jpeg"
        self.cv2.imwrite(str(a), img)
        out = self.run_engine([a], use_cache=False)
        self.assertEqual(out["observations"], [])
        self.assertEqual(out["effective"], {})


if __name__ == "__main__":
    unittest.main()
