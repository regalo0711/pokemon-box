"""認識辞書の引き継ぎ（評価用辞書 → 運用辞書）と、Drive 保存データでの辞書・参照画像の保持。
実際の POP 画像・非公開データは使わない。"""
import contextlib
import importlib.util
import io
import shutil
import tempfile
import unittest
from pathlib import Path

from pokemon_box.sns_ocr import bootstrap
from pokemon_box.sns_ocr.dictionary import Dictionary
from pokemon_box.sns_ocr.state import pack, unpack

HAS_CV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None
GT = "初期登録（正解データ・目視 2026-12-19）"
IDS = {"p-brave", "p-symph"}
PNG = b"\x89PNG\r\n\x1a\nfake"


class CarryoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.src_root = self.tmp / "eval" / "dictionary"
        src = Dictionary(self.src_root, master_ids=IDS | {"p-gone"})
        src.add_alias(shop_id="maison", label="ブレイブ略", product_id="p-brave", source="img1 r1c1",
                      evidence="POPの表記（正解データ・目視）", reviewer=GT)
        self.revoked = src.add_alias(shop_id="maison", label="シンフォ誤", product_id="p-symph",
                                     kind="ocr_correction", source="img1 r1c2", evidence="OCR誤認識→正解（目視）",
                                     reviewer=GT)
        src.add_excluded(shop_id="maison", label="30th 9種セット", reason="9種まとめ商品", reviewer=GT)
        src.add_template(shop_id="bancho", name="grid (v1)", info={"grid": "4x4"}, reviewer=GT)
        src.add_alias(shop_id="maison", label="未確認の表記", product_id="p-brave", source="img2", reviewer="",
                      status="pending")
        src.add_alias(shop_id="maison", label="根拠なし表記", product_id="p-brave", source="img3", reviewer="誰か")
        src.add_alias(shop_id="maison", label="消えた商品", product_id="p-gone", source="img4",
                      evidence="POPの表記（正解データ・目視）", reviewer=GT)
        src.revoke(self.revoked, reviewer="確認者B", reason="誤登録")
        # 参照画像（cv2 なしで作る：切り出し画像のファイルと特徴量だけ）
        ref = {"kind": "reference", "shop_id": "bancho", "product_id": "p-brave", "source": "abc:img5 r1c1",
               "evidence": "正解データ（目視）：ブレイブ", "reviewer": GT, "vector": [0.1, 0.2, 0.3]}
        self.ref_id, _ = src.import_entry(ref, crop_png=PNG, provenance={"test": 1})
        self.src_version = src.version
        self.data = self.tmp / "ops" / "data"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed(self, master=IDS):
        dst = Dictionary(self.data / "dictionary", master_ids=master, autosave=False)
        return dst, bootstrap.seed(self.src_root, dst, seeded_by="管理者")

    def test_seeds_only_human_confirmed_entries_and_keeps_provenance(self):
        dst, rep = self._seed()
        self.assertEqual(dst.aliases("maison"), {"ブレイブ略": "p-brave"})     # 取り消し済み・未確認・根拠なしは使わない
        self.assertIn("30th9種セット", "".join(dst.excluded("maison")))
        self.assertEqual(len(dst.templates("bancho")), 1)
        skipped = dict(rep["skipped"])
        self.assertEqual(len(skipped), 3)                                     # pending・根拠なし・マスタに無い商品
        self.assertTrue(any("商品マスタに無い" in v for v in skipped.values()))
        ref = dst.entries(shop_id="bancho", status="approved")
        ref = next(e for e in ref if e["kind"] == "reference")
        self.assertEqual((ref["product_id"], ref["source"], ref["reviewer"]), ("p-brave", "abc:img5 r1c1", GT))
        self.assertEqual(ref["seeded_from"]["entry_id"], self.ref_id)
        self.assertEqual(ref["seeded_from"]["dictionary_version"], self.src_version)
        self.assertEqual(ref["seeded_from"]["seeded_by"], "管理者")
        self.assertEqual((self.data / "dictionary" / ref["crop_path"]).read_bytes(), PNG)
        revoked = [e for e in dst.entries(shop_id="maison", status="revoked")]
        self.assertEqual([e["label"] for e in revoked], ["シンフォ誤"])       # 取り消しも履歴として引き継ぐ
        self.assertEqual(revoked[0]["revoked_by"], "確認者B")

    def test_idempotent_and_never_resurrects_operational_revocations(self):
        dst, _ = self._seed()
        version = dst.version
        dst, rep = self._seed()
        self.assertEqual(dst.version, version)
        self.assertFalse(rep["added"])
        alias = next(e for e in dst.entries(shop_id="maison", status="approved") if e["label"] == "ブレイブ略")
        dst.revoke(alias["id"], reviewer="スタッフ", reason="誤り")
        dst.save()
        dst, _ = self._seed()
        self.assertEqual(dst.aliases("maison"), {})                           # 運用側の取り消しを復活させない

    def test_revocation_also_covers_an_earlier_same_label_in_the_source(self):
        src = Dictionary(self.src_root)
        src.add_alias(shop_id="maison", label="シンフォ誤", product_id="p-symph", kind="ocr_correction",
                      source="img9 r2c2", evidence="OCR誤認識→正解（目視）", reviewer=GT)   # 取り消しの後の再承認
        dst, _ = self._seed()
        self.assertEqual(dst.aliases("maison").get("シンフォ誤"), "p-symph")
        self.assertEqual(dst.aliases("maison"), {"ブレイブ略": "p-brave", "シンフォ誤": "p-symph"})

    def test_state_round_trip_keeps_dictionary_and_reference_crops(self):
        dst, _ = self._seed()
        (self.data / "parsed").mkdir()
        (self.data / "parsed" / "sha.v1.json").write_text("{}", encoding="utf-8")
        restored = self.tmp / "restored"
        unpack(pack(self.data), restored)
        again = Dictionary(restored / "dictionary")
        self.assertEqual(again.version, dst.version)
        for shop in ("maison", "bancho", "daruma_nagano"):
            self.assertEqual(again.digest(shop), dst.digest(shop))
        ref = next(e for e in again.entries(status="approved") if e["kind"] == "reference")
        self.assertEqual((restored / "dictionary" / ref["crop_path"]).read_bytes(), PNG)
        self.assertTrue((restored / "parsed" / "sha.v1.json").exists())

    def test_cli_dry_run_changes_nothing_and_seed_writes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            bootstrap.main(["seed", "--from", str(self.src_root), "--to", str(self.data), "--reviewer", "管理者",
                            "--dry-run"])
        self.assertFalse((self.data / "dictionary" / "dictionary.json").exists())
        packed = self.tmp / "state.tar.gz"
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            bootstrap.main(["seed", "--from", str(self.src_root), "--to", str(self.data), "--reviewer", "管理者",
                            "--pack", str(packed)])
            bootstrap.main(["revoke", "--to", str(self.data), "--entry", "maison-alias-00001", "--reviewer", "管理者",
                            "--reason", "試験"])
        self.assertTrue(packed.is_file())
        d = Dictionary(self.data / "dictionary")
        self.assertNotIn("ブレイブ略", d.aliases("maison"))
        self.assertIn("消えた商品", [e["label"] for e in d.entries()])     # --master なし：照合しない（注意を表示）

    def test_seed_requires_reviewer_and_source(self):
        dst = Dictionary(self.data / "dictionary", autosave=False)
        with self.assertRaises(ValueError):
            bootstrap.seed(self.src_root, dst, seeded_by=" ")
        with self.assertRaises(FileNotFoundError):
            bootstrap.seed(self.tmp / "none", dst, seeded_by="管理者")

    @unittest.skipUnless(HAS_CV, "cv2/numpy が無い環境")
    def test_seeded_references_load_for_matching(self):
        import cv2
        import numpy as np
        ok, buf = cv2.imencode(".png", np.full((20, 30, 3), 128, dtype=np.uint8))
        src = Dictionary(self.src_root)
        src.import_entry({"kind": "reference", "shop_id": "daruma_nagano", "product_id": "p-symph",
                          "source": "x:img r2c2", "evidence": "確認画面で承認", "reviewer": "スタッフ",
                          "vector": [1.0, 0.0]}, crop_png=buf.tobytes(), provenance={})
        dst, _ = self._seed()
        refs = dst.references("daruma_nagano")
        self.assertEqual(len(refs.entries), 1)
        self.assertIsNotNone(refs.entries[0].get("crop"))


if __name__ == "__main__":
    unittest.main()
