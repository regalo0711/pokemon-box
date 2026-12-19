"""確認・承認機能（sns_ocr.review）の試験。標準ライブラリのみ（OpenCV 不要）。"""
import csv
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pokemon_box.models import Condition
from pokemon_box.sns_ocr import review
from pokemon_box.sns_ocr.models import Availability, PriceKind, Review, SnsObservation

MASTER = {"P001": "ポケモンカード 拡張パック A", "P002": "ポケモンカード 拡張パック B",
          "OP01": "ワンピースカード ROMANCE DAWN"}


class FakeDictionary:
    def __init__(self):
        self.calls = []
        self.revoked = []
        self.saved = 0
        self.version = "v0"

    def _add(self, _kind, **kw):
        eid = f"e{len(self.calls) + 1}"
        self.calls.append((_kind, eid, kw))
        self.version = f"v{len(self.calls)}"
        return eid

    def add_reference(self, **kw):
        return self._add("reference", **kw)

    def add_alias(self, **kw):
        return self._add("alias", **kw)

    def add_excluded(self, **kw):
        return self._add("excluded", **kw)

    def revoke(self, entry_id, *, reviewer, reason):
        self.revoked.append((entry_id, reviewer, reason))

    def save(self):
        self.saved += 1

    def kinds(self):
        return [c[0] for c in self.calls]


def obs(**kw) -> SnsObservation:
    base = dict(shop_id="bancho", image_id="img0001", image_name="bancho_1.jpg", slot="r1c1", row=1, col=1,
                raw_name="", condition=Condition.SEALED, price=12000, price_text="12,000",
                availability=Availability.AVAILABLE, pop_date="2026-12-18", crop_path="crops/b1.png",
                match_method="none", candidates="P001:0.81|P002:0.40",
                review=Review.PENDING, review_reasons=["商品ID未確定"])
    base.update(kw)
    return SnsObservation(**base)


class ReviewTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "data"
        (self.data / "crops").mkdir(parents=True)
        for name in ("b1.png", "b2.png", "d1.png", "m1.png"):
            (self.data / "crops" / name).write_bytes(b"\x89PNG fake")
        self.out = self.tmp / "out"
        self.approved = self.data / "approved"
        self.dictionary = FakeDictionary()
        # 特徴量の計算（OpenCV）を偽物に差し替える
        patcher = mock.patch.object(review, "_compute_reference", lambda p: ("IMG:" + p.name, [0.1, 0.2]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def observations(self):
        return [
            obs(),  # 番長：商品ID未確定
            obs(slot="r1c2", col=2, crop_path="crops/b2.png", condition=Condition.UNSEALED, price=9000,
                price_text="9,000"),
            obs(shop_id="daruma_nagano", image_id="img0002", image_name="d.jpg", slot="r2c1",
                crop_path="crops/d1.png", product_id="P002", product_name=MASTER["P002"],
                condition=Condition.UNKNOWN, match_method="image",
                review_reasons=["商品状態が未確定（unknown）"]),
            obs(shop_id="maison", image_id="img0003", image_name="m.jpg", slot="p1-3", crop_path="crops/m1.png",
                raw_name="拡張パックＡ", match_method="name", candidates="P001:name",
                review_reasons=["商品ID未確定"]),
            obs(shop_id="maison", image_id="img0003", image_name="m.jpg", slot="p1-9", crop_path="",
                raw_name="9種まとめ <script>alert(1)</script>", product_id="", match_method="none",
                review_reasons=["商品ID未確定"]),
            obs(shop_id="bancho", image_id="img0004", slot="r3c3", availability=Availability.STOPPED,
                price=None, price_text="×", product_id="OP01", condition=Condition.SEALED,
                review_reasons=["停止の記号（自動反映しない）"]),
            obs(image_id="img0005", slot="r9c9", product_id="P001", review=Review.AUTO, review_reasons=[]),
            obs(image_id="img0006", slot="r9c8", review=Review.REJECTED, review_reasons=["古いPOP"]),
        ]

    def export(self, observations=None, **kw):
        observations = observations or self.observations()
        csv_path, html_path = review.export_queue(observations, data_dir=self.data, out_dir=self.out,
                                                  master=MASTER, shop_labels={}, **kw)
        return observations, csv_path, html_path

    @staticmethod
    def read_rows(csv_path):
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    @staticmethod
    def write_rows(csv_path, rows):
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=review.HEADER)
            w.writeheader()
            w.writerows(rows)

    def fill(self, csv_path, edits: dict):
        """edits: {(shop_id, slot): {列: 値}}。確認IDは shop|image|slot|… で始まる。"""
        rows = self.read_rows(csv_path)
        for r in rows:
            shop, _, slot = r["確認ID"].split("|")[:3]
            r.update(edits.get((shop, slot), {}))
        self.write_rows(csv_path, rows)

    def apply(self, csv_path, observations):
        by_id = review.assign_ids(observations)
        decisions, errors = review.load_decisions(csv_path, master_ids=set(MASTER), known_ids=set(by_id))
        summary = review.apply_decisions(decisions, by_id, dictionary=self.dictionary,
                                         approved_path=self.approved, master=MASTER, data_dir=self.data,
                                         now="2026-12-19T10:00:00")
        return decisions, errors, summary

    def approved_records(self, shop):
        path = self.approved / f"{shop}.jsonl"
        if not path.is_file():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class ExportTest(ReviewTestBase):
    def test_csv_has_bom_columns_and_only_pending(self):
        _, csv_path, _ = self.export()
        self.assertTrue(csv_path.read_bytes().startswith(b"\xef\xbb\xbf"))
        rows = self.read_rows(csv_path)
        self.assertEqual(list(rows[0].keys()), review.HEADER)
        self.assertEqual(len(rows), 6)  # 自動採用・不採用は出さない
        self.assertTrue(all(r["区分"] == "確認待ち" for r in rows))
        b1 = next(r for r in rows if r["確認ID"].startswith("bancho|img0001|r1c1"))
        self.assertEqual(b1["確認ID"], "bancho|img0001|r1c1|normal|sealed")
        self.assertEqual(b1["店舗"], "買取番長")
        self.assertEqual(b1["認識価格"], "12,000")
        self.assertIn("P001 ポケモンカード 拡張パック A（0.81）", b1["候補（マスタ）"])
        self.assertTrue((self.out / b1["切り出し画像"]).is_file())
        self.assertEqual(b1["判定"], "")
        stop = next(r for r in rows if r["位置"] == "r3c3")
        self.assertIn("買取停止", stop["認識価格"])

    def test_include_auto_flags_auto_rows(self):
        _, csv_path, _ = self.export(include_auto=True)
        rows = self.read_rows(csv_path)
        auto = [r for r in rows if r["区分"] == "自動採用"]
        self.assertEqual(len(auto), 1)
        self.assertEqual(auto[0]["判定"], "")  # 承認は担当者が入れる（確認者なしの承認を作らない）

    def test_html_escapes_text_and_links_crops(self):
        _, _, html_path = self.export()
        text = html_path.read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
        self.assertIn('<img src="crops/', text)
        self.assertIn("review.csv", text)

    def test_ids_are_unique_and_stable(self):
        a = self.observations()
        b = list(reversed(self.observations()))
        self.assertEqual(set(review.assign_ids(a)), set(review.assign_ids(b)))
        dup = [obs(), obs(raw_name="x")]
        self.assertEqual(len(review.assign_ids(dup)), 2)

    def test_load_observations_roundtrip(self):
        observations = self.observations()
        path = self.tmp / "observations.json"
        path.write_text(json.dumps([dataclasses.asdict(o) for o in observations], ensure_ascii=False,
                                   default=str), encoding="utf-8")
        back = review.load_observations(path)
        self.assertEqual(back[2].condition, Condition.UNKNOWN)
        self.assertIsInstance(back[5].availability, Availability)
        self.assertEqual(back[0].price_kind, PriceKind.NORMAL)
        self.assertEqual([dataclasses.asdict(o) for o in back], [dataclasses.asdict(o) for o in observations])


class DecisionTest(ReviewTestBase):
    def test_validation_errors(self):
        observations, csv_path, _ = self.export()
        rows = self.read_rows(csv_path)
        rows[0].update(判定="OK", 確認者="山田")
        rows[1].update(判定="承認")  # 確認者なし
        rows[2].update(判定="商品修正", 修正商品ID="NOPE", 確認者="山田")
        rows[3].update(判定="価格修正", 修正価格="12", 確認者="山田")
        rows[4].update(判定="状態修正", 修正状態="きれい", 確認者="山田")
        rows[5].update(判定="価格修正", 確認者="山田")
        rows.append({**rows[0], "確認ID": "bancho|zzz|r0|normal|sealed", "判定": "承認", "確認者": "山田"})
        self.write_rows(csv_path, rows)
        decisions, errors, summary = self.apply(csv_path, observations)
        self.assertEqual(decisions, [])
        self.assertEqual(len(errors), 7)
        self.assertEqual(summary["approved"], 0)
        self.assertEqual(self.dictionary.calls, [])
        joined = "\n".join(errors)
        for word in ("使えない", "確認者が空", "商品マスタに無い", "100〜10,000,000", "修正状態", "修正価格が必要",
                     "処理結果に無い"):
            self.assertIn(word, joined)

    def test_price_and_condition_parsing(self):
        self.assertEqual(review.parse_price("¥12,000"), 12000)
        self.assertEqual(review.parse_price("１２０００円"), 12000)
        self.assertIsNone(review.parse_price("99"))
        self.assertIsNone(review.parse_price("10,000,001"))
        self.assertIsNone(review.parse_price("12.5"))
        _, csv_path, _ = self.export()
        rows = self.read_rows(csv_path)
        rows[0].update(判定="状態修正", 修正状態="シュリンクなし", 確認者="A")
        rows[1].update(判定="状態修正", 修正状態="Tape_Cut", 確認者="A")
        self.write_rows(csv_path, rows)
        decisions, errors = review.load_decisions(csv_path, master_ids=set(MASTER))
        self.assertEqual(errors, [])
        self.assertEqual([d.condition for d in decisions], [Condition.UNSEALED, Condition.TAPE_CUT])

    def test_every_operation(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {
            ("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"},
            ("bancho", "r1c2"): {"判定": "保留", "確認者": "山田"},
            ("daruma_nagano", "r2c1"): {"判定": "状態修正", "修正状態": "シュリンクあり", "確認者": "鈴木"},
            ("maison", "p1-3"): {"判定": "価格修正", "修正商品ID": "P001", "修正価格": "¥13,500", "確認者": "鈴木"},
            ("maison", "p1-9"): {"判定": "対象外", "確認者": "鈴木", "メモ": "9種まとめ（店舗独自）"},
            ("bancho", "r3c3"): {"判定": "承認", "確認者": "山田"},
        })
        decisions, errors, s = self.apply(csv_path, observations)
        self.assertEqual(errors, [])
        self.assertEqual(s["errors"], [])
        self.assertEqual((s["approved"], s["excluded"], s["held"]), (4, 1, 1))
        bancho = {r["slot"]: r for r in self.approved_records("bancho")}
        self.assertEqual(bancho["r1c1"]["product_id"], "P001")
        self.assertEqual(bancho["r1c1"]["product_name"], MASTER["P001"])
        self.assertEqual(bancho["r1c1"]["price"], 12000)
        self.assertEqual(bancho["r1c1"]["review"], "auto")
        self.assertEqual(bancho["r1c1"]["approved_by"], "山田")
        self.assertEqual(bancho["r1c1"]["approved_at"], "2026-12-19T10:00:00")
        self.assertIn("承認（確認者 山田）", bancho["r1c1"]["review_reasons"])
        self.assertNotIn("r1c2", bancho)  # 保留は出力しない
        # 停止の記号を明示的に承認：価格は None のまま、停止として残す
        self.assertIsNone(bancho["r3c3"]["price"])
        self.assertEqual(bancho["r3c3"]["availability"], "stopped")
        daruma = self.approved_records("daruma_nagano")
        self.assertEqual(daruma[0]["condition"], "sealed")
        maison = self.approved_records("maison")
        self.assertEqual(len(maison), 1)  # 対象外は価格を出さない
        self.assertEqual(maison[0]["price"], 13500)
        # 辞書：番長・だるまは参照画像、メゾンは OCR 修正の別名、9種まとめは対象外
        kinds = sorted(self.dictionary.kinds())
        self.assertEqual(kinds, ["alias", "excluded", "reference", "reference", "reference"])
        alias = next(c[2] for c in self.dictionary.calls if c[0] == "alias")
        self.assertEqual((alias["label"], alias["product_id"], alias["kind"]), ("拡張パックＡ", "P001", "ocr_correction"))
        ref = next(c[2] for c in self.dictionary.calls if c[0] == "reference" and c[2]["product_id"] == "P001")
        self.assertEqual((ref["shop_id"], ref["evidence"], ref["reviewer"]), ("bancho", "確認画面で承認", "山田"))
        self.assertEqual(ref["vector"], [0.1, 0.2])
        self.assertNotIn("price", ref)
        excl = next(c[2] for c in self.dictionary.calls if c[0] == "excluded")
        self.assertEqual(excl["reason"], "9種まとめ（店舗独自）")
        self.assertEqual(self.dictionary.saved, 1)
        # 元の観測は変更しない
        self.assertEqual(observations[0].product_id, "")
        self.assertEqual(observations[0].review, Review.PENDING)

    def test_refuses_unknown_condition_and_missing_product(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {
            ("daruma_nagano", "r2c1"): {"判定": "承認", "確認者": "鈴木"},   # 状態 unknown
            ("bancho", "r1c1"): {"判定": "承認", "確認者": "鈴木"},          # 商品ID なし
            ("bancho", "r1c2"): {"判定": "状態修正", "修正状態": "unknown", "修正商品ID": "P002",
                                 "確認者": "鈴木"},
        })
        _, errors, s = self.apply(csv_path, observations)
        self.assertEqual(errors, [])
        self.assertEqual(s["approved"], 0)
        self.assertEqual(len(s["errors"]), 3)
        self.assertTrue(all("承認できない理由" in e for e in s["errors"]))
        self.assertIn("unknown", "".join(s["errors"]))
        self.assertEqual(self.dictionary.calls, [])
        self.assertFalse((self.approved.with_suffix(".log")).exists())  # 未反映のまま（次回も確認待ち）

    def test_idempotent_and_changed_decision_revokes(self):
        observations, csv_path, _ = self.export()
        edits = {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"},
                 ("maison", "p1-9"): {"判定": "対象外", "確認者": "山田"}}
        self.fill(csv_path, edits)
        self.apply(csv_path, observations)
        calls, records = len(self.dictionary.calls), len(self.approved_records("bancho"))
        _, _, s2 = self.apply(csv_path, observations)
        self.assertEqual((s2["approved"], s2["excluded"], s2["skipped"]), (0, 0, 2))
        self.assertEqual(len(self.dictionary.calls), calls)
        self.assertEqual(len(self.approved_records("bancho")), records)
        # 確認者・メモだけ変えても重複しない
        self.fill(csv_path, {("bancho", "r1c1"): {"確認者": "鈴木", "メモ": "再確認"}})
        _, _, s3 = self.apply(csv_path, observations)
        self.assertEqual(s3["skipped"], 2)
        # 判定を変える → 前回の辞書登録を取り消し、承認の撤回を記録してから反映
        self.fill(csv_path, {("bancho", "r1c1"): {"修正商品ID": "P002"}})
        _, _, s4 = self.apply(csv_path, observations)
        self.assertEqual((s4["approved"], s4["revoked"]), (1, 1))
        self.assertEqual(self.dictionary.revoked[0][0], "e1")
        recs = self.approved_records("bancho")
        self.assertTrue(recs[-2]["withdrawn"])
        self.assertEqual(recs[-1]["product_id"], "P002")

    def test_past_approved_price_not_reused(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"}})
        self.apply(csv_path, observations)
        # 次の日の POP：同じ商品だが価格が読めなかった
        newer = [obs(image_id="img0099", image_name="bancho_2.jpg", pop_date="2026-12-19", price=None,
                     price_text="", availability=Availability.UNDETERMINED, product_id="P001",
                     match_method="dictionary", review_reasons=["価格を確定できない"])]
        out2 = self.tmp / "out2"
        csv2, _ = review.export_queue(newer, data_dir=self.data, out_dir=out2, master=MASTER)
        row = self.read_rows(csv2)[0]
        self.assertNotIn("12,000", row["認識価格"])  # 過去の承認価格を表示・補完しない
        self.fill(csv2, {("bancho", "r1c1"): {"判定": "承認", "確認者": "山田"}})
        _, errors, s = self.apply(csv2, newer)
        self.assertEqual(errors, [])
        self.assertEqual(s["approved"], 0)
        self.assertIn("価格が無い", s["errors"][0])
        # 新しい POP の価格を明示すれば、その価格だけが承認される
        self.fill(csv2, {("bancho", "r1c1"): {"判定": "価格修正", "修正価格": "11000"}})
        _, _, s = self.apply(csv2, newer)
        self.assertEqual(s["approved"], 1)
        rec = [r for r in self.approved_records("bancho") if r.get("image_id") == "img0099"]
        self.assertEqual(rec[-1]["price"], 11000)
        self.assertEqual(rec[-1]["pop_date"], "2026-12-19")

    def test_no_vector_means_no_reference(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"}})
        with mock.patch.object(review, "_compute_reference", lambda p: None):
            _, _, s = self.apply(csv_path, observations)
        self.assertEqual((s["approved"], s["references"]), (1, 0))
        self.assertEqual(self.dictionary.calls, [])

    def test_cp932_csv_is_accepted(self):
        observations, csv_path, _ = self.export()
        rows = self.read_rows(csv_path)
        rows[0].update(判定="保留", 確認者="山田")
        with csv_path.open("w", encoding="cp932", newline="") as f:
            w = csv.DictWriter(f, fieldnames=review.HEADER)
            w.writeheader()
            w.writerows(rows)
        decisions, errors = review.load_decisions(csv_path, master_ids=set(MASTER))
        self.assertEqual((len(decisions), errors), (1, []))


class CancelAndRecheckTest(ReviewTestBase):
    """承認取消・要再確認（第4段階）。"""

    def load_approved(self):
        from pokemon_box.sns_ocr import export
        return export.load_approved(self.data)

    def test_cancel_withdraws_price_and_revokes_dictionary_then_reapprove(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"}})
        self.apply(csv_path, observations)
        self.assertEqual([o.product_id for o in self.load_approved()], ["P001"])
        # 承認取消：撤回の記録 → load_approved が落とす。その承認の辞書登録も取り消す
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "承認取消", "確認者": "鈴木", "メモ": "別商品だった"}})
        _, errors, s = self.apply(csv_path, observations)
        self.assertEqual((errors, s["errors"]), ([], []))
        self.assertEqual((s["cancelled"], s["revoked"], s["approved"]), (1, 1, 0))
        self.assertEqual(self.dictionary.revoked[0][:2], ("e1", "鈴木"))
        self.assertIn("承認取消", self.dictionary.revoked[0][2])
        recs = self.approved_records("bancho")
        self.assertTrue(recs[-1]["withdrawn"])
        self.assertEqual(self.load_approved(), [])
        self.assertEqual(s["results"][next(iter(s["results"]))], "cancelled")
        # 同じ承認取消の再取り込みは何もしない
        _, _, s2 = self.apply(csv_path, observations)
        self.assertEqual((s2["skipped"], s2["revoked"]), (1, 0))
        self.assertEqual(len(self.approved_records("bancho")), len(recs))
        # 改めて承認できる（新しい辞書登録）
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P002", "確認者": "鈴木"}})
        _, _, s3 = self.apply(csv_path, observations)
        self.assertEqual((s3["approved"], s3["revoked"]), (1, 0))
        self.assertEqual([o.product_id for o in self.load_approved()], ["P002"])
        self.assertEqual(len(self.dictionary.calls), 2)

    def test_reapprove_same_content_after_cancel_with_real_dictionary(self):
        from pokemon_box.sns_ocr.dictionary import Dictionary
        from pokemon_box.sns_ocr.matching import label_key
        self.dictionary = Dictionary(self.tmp / "dictionary")
        observations, csv_path, _ = self.export()
        approve = {"判定": "価格修正", "修正商品ID": "P001", "修正価格": "13500", "確認者": "山田"}
        self.fill(csv_path, {("maison", "p1-3"): approve})
        self.apply(csv_path, observations)
        key = label_key("拡張パックＡ")
        self.assertEqual(self.dictionary.aliases("maison"), {key: "P001"})
        self.fill(csv_path, {("maison", "p1-3"): {"判定": "承認取消"}})
        _, _, s = self.apply(csv_path, observations)
        self.assertEqual(s["cancelled"], 1)
        self.assertEqual(self.dictionary.aliases("maison"), {})
        self.assertEqual(self.load_approved(), [])
        # 同じ内容で再承認：取り消し済みの登録を復活させず、新しい登録で有効になる
        self.fill(csv_path, {("maison", "p1-3"): approve})
        _, _, s = self.apply(csv_path, observations)
        self.assertEqual(s["approved"], 1)
        self.assertEqual(self.dictionary.aliases("maison"), {key: "P001"})
        statuses = sorted(e["status"] for e in self.dictionary.entries("maison"))
        self.assertEqual(statuses, ["approved", "revoked"])
        self.assertEqual([o.price for o in self.load_approved()], [13500])

    def test_cancel_exclusion_and_cancel_without_approval(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {("maison", "p1-9"): {"判定": "対象外", "確認者": "山田"},
                             ("bancho", "r1c2"): {"判定": "承認取消", "確認者": "山田"}})
        _, _, s = self.apply(csv_path, observations)
        self.assertEqual(s["excluded"], 1)
        self.assertEqual(len(s["errors"]), 1)
        self.assertIn("取り消す承認", s["errors"][0])
        self.fill(csv_path, {("maison", "p1-9"): {"判定": "承認取消"}})
        _, _, s = self.apply(csv_path, observations)
        self.assertEqual((s["cancelled"], s["revoked"]), (1, 1))
        self.assertEqual(self.approved_records("maison"), [])     # 対象外は価格の記録が無い

    def test_cancel_uses_saved_observation_when_not_in_latest_run(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"}})
        decisions, _, _ = self.apply(csv_path, observations)
        rid = decisions[0].review_id
        cancel = review.Decision(rid, review.CANCEL, "鈴木")
        s = review.apply_decisions([cancel], {}, dictionary=self.dictionary, approved_path=self.approved,
                                   master=MASTER, data_dir=self.data, now="2026-12-19T11:00:00")
        self.assertEqual((s["cancelled"], s["errors"]), (1, []))
        self.assertEqual(self.load_approved(), [])
        state = review.applied_state(self.approved.with_suffix(".log"))
        self.assertEqual(state[rid]["action"], review.CANCEL)
        self.assertEqual(review.decided_ids(self.approved.with_suffix(".log")), set())

    def test_recheck_is_not_applied_and_withdraws_an_approval(self):
        observations, csv_path, _ = self.export()
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "要再確認", "確認者": "山田"},
                             ("bancho", "r3c3"): {"判定": "承認", "確認者": "山田"}})
        _, errors, s = self.apply(csv_path, observations)
        self.assertEqual((errors, s["recheck"], s["approved"]), ([], 1, 1))
        self.assertEqual([r["slot"] for r in self.approved_records("bancho")], ["r3c3"])
        log = review.applied_state(self.approved.with_suffix(".log"))
        self.assertEqual(len(log), 1)                        # 要再確認だけの行は記録しない（確認待ちのまま）
        # 反映済みの承認を「要再確認」にすると、価格は比較対象から外す（別の担当者が判定し直す）
        self.fill(csv_path, {("bancho", "r3c3"): {"判定": "要再確認"}})
        _, _, s = self.apply(csv_path, observations)
        self.assertEqual(s["recheck"], 2)                    # r1c1 は記録が無いので毎回「再確認待ち」
        self.assertTrue(self.approved_records("bancho")[-1]["withdrawn"])
        self.assertEqual(review.decided_ids(self.approved.with_suffix(".log")), set())

    def test_recent_applied_window(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 19, 12, tzinfo=timezone(timedelta(hours=9)))
        state = {"a": {"action": "承認", "applied_at": "2026-12-15T10:00:00+09:00"},
                 "b": {"action": "対象外", "applied_at": "2026-12-01T10:00:00+09:00"},
                 "c": {"action": "保留", "applied_at": "2026-12-19T10:00:00+09:00"},
                 "d": {"action": "承認取消", "applied_at": "2026-12-19T10:00:00+09:00"},
                 "e": {"action": "価格修正", "applied_at": "2026-12-19T10:00:00"}}
        self.assertEqual(set(review.recent_applied(state, now)), {"a", "e"})


class AutoOverrideTest(ReviewTestBase):
    """自動採用の価格にも 承認取消・対象外・要再確認（第5段階）。"""

    def auto(self, **kw):
        base = dict(image_id="a" * 16, slot="r9c9", product_id="P001", product_name=MASTER["P001"],
                    review=Review.AUTO, review_reasons=[], posted_at="2026-12-19T09:00:00+09:00")
        base.update(kw)
        return obs(**base)

    def write_run(self, name, observations):
        run = self.data / "runs" / name
        run.mkdir(parents=True, exist_ok=True)
        (run / "observations.json").write_text(json.dumps(
            [dataclasses.asdict(o) for o in observations], ensure_ascii=False, default=str), encoding="utf-8")
        return review.assign_ids(observations)

    def decide(self, by_id, rid, action, **kw):
        d = review.Decision(rid, action, kw.pop("reviewer", "鈴木"), **kw)
        return review.apply_decisions([d], by_id, dictionary=self.dictionary, approved_path=self.approved,
                                      master=MASTER, data_dir=self.data, now="2026-12-19T11:00:00")

    def prices(self):
        from pokemon_box.sns_ocr import export
        return sorted((o.image_id[:1], o.price) for o in export.load_approved(self.data))

    def test_cancel_auto_survives_reprocessing_new_image_used_reapprove_restores(self):
        by_id = self.write_run("20261219-100000", [self.auto()])
        rid = next(iter(by_id))
        self.assertEqual(self.prices(), [("a", 12000)])
        s = self.decide(by_id, rid, review.CANCEL, memo="読み違い")
        self.assertEqual((s["cancelled"], s["errors"], s["results"][rid]), (1, [], "cancelled"))
        self.assertEqual(self.prices(), [])                                  # 現在価格から外れる
        self.assertEqual((self.dictionary.calls, self.dictionary.revoked), ([], []))   # 辞書は変えない
        self.assertEqual(self.approved_records("bancho")[-1]["auto_override"], review.CANCEL)
        # 同じ画像（同じ sha → 同じ確認ID）を読み直しても復活しない
        self.assertEqual(set(self.write_run("20261219-110000", [self.auto()])), {rid})
        self.assertEqual(self.prices(), [])
        # 新しい画像（別の sha）の同じ商品の自動採用は使う
        self.write_run("20261219-120000", [self.auto(), self.auto(image_id="b" * 16, price=12500)])
        self.assertEqual(self.prices(), [("b", 12500)])
        # 同じ行を改めて承認すると戻る（承認した観測として）
        s = self.decide(by_id, rid, review.APPROVE)
        self.assertEqual((s["approved"], s["errors"]), (1, []))
        self.assertEqual(self.prices(), [("a", 12000), ("b", 12500)])
        self.assertEqual(review.applied_state(self.approved.with_suffix(".log"))[rid]["action"], review.APPROVE)

    def test_recheck_and_exclude_stop_auto_price_hold_does_not(self):
        autos = [self.auto(slot="r1c1"), self.auto(slot="r1c2", price=9000), self.auto(slot="r1c3", price=8000)]
        by_id = self.write_run("20261219-100000", autos)
        rid = {o.slot: r for r, o in by_id.items()}
        s = review.apply_decisions(
            [review.Decision(rid["r1c1"], review.RECHECK, "山田"), review.Decision(rid["r1c2"], review.EXCLUDE, "山田"),
             review.Decision(rid["r1c3"], review.HOLD, "山田")],
            by_id, dictionary=self.dictionary, approved_path=self.approved, master=MASTER, data_dir=self.data,
            now="2026-12-19T11:00:00")
        self.assertEqual((s["recheck"], s["excluded"], s["held"], s["errors"]), (1, 1, 1, []))
        self.assertEqual(self.prices(), [("a", 8000)])                      # 保留は価格を止めない
        log = review.applied_state(self.approved.with_suffix(".log"))
        self.assertEqual(log[rid["r1c1"]]["action"], review.RECHECK)        # 自動採用の要再確認は記録する
        self.assertNotIn(rid["r1c3"], log)
        self.assertEqual(self.dictionary.kinds(), ["excluded"])             # 対象外はその判定の登録だけ
        # 対象外を承認取消：その判定の辞書登録は取り消すが、価格は止めたまま（戻すには承認）
        s = self.decide(by_id, rid["r1c2"], review.CANCEL)
        self.assertEqual((s["cancelled"], s["revoked"]), (1, 1))
        self.assertEqual(self.prices(), [("a", 8000)])
        # 要再確認の行を別の担当者が承認すると戻る
        self.decide(by_id, rid["r1c1"], review.APPROVE)
        self.assertEqual(self.prices(), [("a", 8000), ("a", 12000)])

    def test_cancel_on_approved_auto_row_and_pending_rule_unchanged(self):
        by_id = self.write_run("20261219-100000", [self.auto(), obs(slot="r2c2")])
        rid = {o.slot: r for r, o in by_id.items()}
        self.decide(by_id, rid["r9c9"], review.FIX_PRICE, price=13000)
        self.assertEqual(self.prices(), [("a", 13000)])
        s = self.decide(by_id, rid["r9c9"], review.CANCEL)
        self.assertEqual(s["cancelled"], 1)
        self.assertEqual(self.prices(), [])                                  # 自動採用の 12000 も戻らない
        recs = [r for r in self.approved_records("bancho") if r.get("withdrawn")]
        self.assertEqual(len(recs), 1)                                       # 撤回の記録は1回
        s = self.decide(by_id, rid["r2c2"], review.CANCEL)                   # 確認待ちの行は従来どおり
        self.assertIn("取り消す承認", s["errors"][0])


class CliTest(ReviewTestBase):
    def test_export_and_apply_commands(self):
        run = self.data / "runs" / "20261219-100000"
        run.mkdir(parents=True)
        (run / "observations.json").write_text(json.dumps(
            [dataclasses.asdict(o) for o in self.observations()], ensure_ascii=False, default=str), encoding="utf-8")
        master = self.tmp / "master.csv"
        with master.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["商品ID", "商品名", "商品種別", "発売日", "別名・表記揺れ", "ゲーム", "区分"])
            for pid, name in MASTER.items():
                w.writerow([pid, name, "BOX", "", "", "pokemon", "box"])
        with mock.patch("sys.stdout"):
            rc = review.main(["export", "--data", str(self.data), "--run", "latest", "--out", str(self.out),
                              "--master", str(master)])
        self.assertEqual(rc, 0)
        csv_path = self.out / "review.csv"
        self.fill(csv_path, {("bancho", "r1c1"): {"判定": "商品修正", "修正商品ID": "P001", "確認者": "山田"}})
        fake = FakeDictionary()
        with mock.patch.object(review, "_open_dictionary", lambda d: fake), mock.patch("sys.stdout"):
            rc = review.main(["apply", "--data", str(self.data), "--csv", str(csv_path), "--master", str(master)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.approved_records("bancho")), 1)
        self.assertTrue((self.data / "approved.log").is_file())
        self.assertEqual(fake.kinds(), ["reference"])


if __name__ == "__main__":
    unittest.main()
