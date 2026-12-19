"""第2段階の独立レビュー（担当E）で見つかった反例の回帰試験。データはすべて架空。"""
import csv
import json
import shutil
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from pokemon_box.models import Condition
from pokemon_box.sns_ocr.models import Availability, PriceKind, Review, SnsObservation
from pokemon_box.sns_ocr.posts import extract


def obs(**kw) -> SnsObservation:
    base = dict(shop_id="daruma_nagano", image_id="a" * 16, image_name="a.jpeg", slot="r1c1", row=1, col=1,
                product_id="p1", product_name="テストBOX", game_type="pokemon", product_type="box",
                condition=Condition.SEALED, price=5000, availability=Availability.AVAILABLE,
                review=Review.AUTO, posted_at="2026-12-19T09:00:00+09:00")
    base.update(kw)
    return SnsObservation(**base)


class DeductionTextTests(unittest.TestCase):
    def test_deduction_and_both_accepted_sentences_do_not_set_condition(self):
        for text in ("本日の買取価格です！シュリンクなしの場合は-1000円", "シュリンク無しは500円引き",
                     "※シュリンクなしは-2000円", "シュリンクなしでも買取OK", "シュリンクあり・なし同額",
                     "シュリンク有り/無し両方買取", "テープ付き、テープカット両方買取中"):
            with self.subTest(text=text):
                self.assertEqual(extract(text, shop_id="daruma_nagano")["condition_hint"], "")

    def test_plain_statements_still_work(self):
        self.assertEqual(extract("価格は全てシュリンク有りの場合となります", shop_id="x")["condition_hint"], "sealed")
        self.assertEqual(extract("シュリンク付きの価格です、シュリンクなしは減額", shop_id="x")["condition_hint"],
                         "sealed")


class TimeComparisonTests(unittest.TestCase):
    def test_resolve_compares_instants_not_strings(self):
        from pokemon_box.sns_ocr.resolve import resolve
        early = obs(posted_at="2026-12-19T09:30:00+09:00", price=5000, image_id="b" * 16)
        late = obs(posted_at="2026-12-19T01:00:00+00:00", price=6000)          # = 10:00 JST
        result = resolve([early, late])
        self.assertEqual(next(iter(result.values())).price, 6000)

    def test_posts_csv_edited_by_hand_is_validated(self):
        from pokemon_box.sns_ocr.engine import apply_meta
        from pokemon_box.sns_ocr.posts import meta_map
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "a.jpeg").write_bytes(b"x")
            (tmp / "posts.csv").write_text("image,post_url,post_id,posted_at,post_text\n"
                                           "a.jpeg,https://x.com/s/status/1,1,2026-12-19,本文\n", encoding="utf-8")
            meta = meta_map(tmp)["a.jpeg"]
            self.assertEqual(meta["posted_at"], "")
            o = obs(posted_at="")
            apply_meta(o, meta)
            self.assertEqual(o.review, Review.PENDING)
        finally:
            shutil.rmtree(tmp)


class ApprovedSupersededTests(unittest.TestCase):
    def test_newer_pending_post_removes_older_approved_price(self):
        from pokemon_box.sns_ocr.export import load_approved
        tmp = Path(tempfile.mkdtemp())
        try:
            old = obs(price=5000)
            (tmp / "approved").mkdir()
            rec = {**json.loads(json.dumps(asdict(old), default=str)), "review_id": "r-old", "approved_by": "t"}
            (tmp / "approved" / "daruma_nagano.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n",
                                                                  encoding="utf-8")
            new = obs(price=7000, review=Review.PENDING, image_id="c" * 16,
                      posted_at="2026-12-19T15:00:00+09:00")
            run = tmp / "runs" / "20261219-150000"
            run.mkdir(parents=True)
            (run / "observations.json").write_text(json.dumps([asdict(new)], default=str), encoding="utf-8")
            self.assertEqual([o.price for o in load_approved(tmp)], [])
        finally:
            shutil.rmtree(tmp)


class CsvAndAliasTests(unittest.TestCase):
    def test_formula_cells_are_neutralised(self):
        from pokemon_box.sns_ocr.review import csv_safe
        for text in ('=HYPERLINK("http://e","x")', "+cmd", "@SUM(1)", "-1"):
            self.assertTrue(csv_safe(text).startswith("'"))
        self.assertEqual(csv_safe("ポケモン"), "ポケモン")
        self.assertEqual(csv_safe(5000), 5000)

    def test_generic_alias_from_review_is_not_registered(self):
        from pokemon_box.sns_ocr.review import alias_conflict
        master = {"p1": "ポケモンA BOX", "p2": "ポケモンB BOX"}
        self.assertTrue(alias_conflict("ポケモンB BOX", "p1", master))      # 他商品の正式名
        self.assertTrue(alias_conflict("BOX", "p1", master))                # 短すぎる
        self.assertEqual(alias_conflict("ポケモンAボックス", "p1", {"p1": "ポケモンA ボックス", "p2": "ドラゴン"}), "")

    def test_rejected_observation_cannot_be_approved(self):
        from pokemon_box.sns_ocr.review import Decision, apply_decisions
        o = obs(review=Review.REJECTED, review_reasons=["古いPOP（新しい掲載あり）"])
        tmp = Path(tempfile.mkdtemp())
        try:
            fields = Decision.__dataclass_fields__
            kw = {k: "" for k in fields}
            kw.update(review_id="r1", action="承認", reviewer="t", product_id="", price=None, condition=None)
            d = Decision(**{k: v for k, v in kw.items() if k in fields})
            summary = apply_decisions([d], {"r1": o}, dictionary=None, approved_path=tmp / "approved")
            self.assertEqual(summary["approved"], 0)
            self.assertTrue(summary["errors"])
        finally:
            shutil.rmtree(tmp)


class TimeLimitTests(unittest.TestCase):
    def test_zero_remaining_means_stop_not_unlimited(self):
        import inspect
        from pokemon_box.sns_ocr import engine
        self.assertIn("timeout_seconds is not None", inspect.getsource(engine.run_store))


if __name__ == "__main__":
    unittest.main()


class SamePostTimeTests(unittest.TestCase):
    """第4段階 実機試験：同じ時刻にまとめて投稿された複数日の POP は、POP の日付が新しい方を採用する。"""

    def test_newer_pop_date_wins_when_post_times_are_equal(self):
        from pokemon_box.models import Condition
        from pokemon_box.sns_ocr.models import Review
        from pokemon_box.sns_ocr.resolve import resolve
        from test_sns_export import obs
        old = obs("maison", "x商品", Condition.SEALED, 5000, posted="2026-12-19T12:00:00+09:00", review=Review.AUTO)
        new = obs("maison", "x商品", Condition.SEALED, 5500, posted="2026-12-19T12:00:00+09:00", review=Review.AUTO)
        old.pop_date, new.pop_date = "2026-12-17", "2026-12-19"
        result = resolve([old, new])
        self.assertEqual([o.price for o in result.values()], [5500])
        self.assertEqual(old.review, Review.REJECTED)
