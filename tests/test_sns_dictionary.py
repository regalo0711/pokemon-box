"""認識辞書（sns_ocr.dictionary）と照合順（matching）の試験。実際の POP 画像は使わない。"""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from pokemon_box.sns_ocr.dictionary import Dictionary
from pokemon_box.sns_ocr.matching import Matcher, MasterItem, ReferenceIndex, label_key

HAS_CV = importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None

MASTER = [
    MasterItem("p-brave", "メガブレイブ", (), "pokemon", "box"),
    MasterItem("p-symph", "メガシンフォニア", (), "pokemon", "box"),
    MasterItem("p-30th", "30th CELEBRATION", ("30th CELEBRATION BOX",), "pokemon", "box"),
    MasterItem("op-01", "ROMANCE DAWN", (), "one_piece", "box"),
]
IDS = {it.product_id for it in MASTER}
R = "確認者A"


class DictionaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "dict"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_load_version(self):
        d = Dictionary(self.root, master_ids=IDS)
        self.assertEqual(d.version, 0)
        a = d.add_alias(shop_id="maison", label="メガプレイブ", product_id="p-brave", kind="ocr_correction",
                        source="img r1c1", evidence="OCR誤認識→正解（目視）", reviewer=R)
        d.add_excluded(shop_id="maison", label="30thカードセット 9種セッ…", reason="9種まとめ商品", reviewer=R)
        d.add_template(shop_id="maison", name="4x4", info={"grid": "4x4"}, reviewer=R)
        self.assertEqual(d.version, 3)
        d2 = Dictionary(self.root, master_ids=IDS)
        self.assertEqual(d2.version, 3)
        e = next(x for x in d2.entries() if x["id"] == a)
        for k in ("id", "kind", "shop_id", "product_id", "official_name", "label", "crop_path", "vector", "source",
                  "evidence", "reviewer", "status", "registered_at", "version_added", "revoked_at"):
            self.assertIn(k, e)
        self.assertTrue(e["registered_at"].endswith("+09:00"))
        self.assertEqual(e["version_added"], 1)
        data = json.loads((self.root / "dictionary.json").read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 3)
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_idempotent(self):
        d = Dictionary(self.root, master_ids=IDS)
        kw = dict(shop_id="maison", label="30th CELEBRATION エーフ…", product_id="p-30th", source="s", reviewer=R)
        a = d.add_alias(**kw)
        v = d.version
        self.assertEqual(d.add_alias(**kw), a)
        self.assertEqual(d.version, v)
        self.assertEqual(len(d.entries()), 1)

    def test_refusals(self):
        d = Dictionary(self.root, master_ids=IDS)
        with self.assertRaises(ValueError):
            d.add_alias(shop_id="maison", label="メガプレイブ", product_id="p-brave", reviewer="")
        with self.assertRaises(ValueError):
            d.add_alias(shop_id="maison", label="なにか", product_id="unknown-id", reviewer=R)
        with self.assertRaises(ValueError):
            d.add_excluded(shop_id="maison", label="9種", reason="x", reviewer=" ")
        with self.assertRaises(ValueError):
            d.add_reference(shop_id="bancho", product_id="p-brave", crop=None, vector=[1.0], source="s",
                            evidence="e", reviewer=R)
        # 確認待ち（pending）は確認者なしでも記録できるが、照合には使わない
        d.add_alias(shop_id="maison", label="メガシンフオニア", product_id="p-symph", reviewer="", status="pending")
        self.assertEqual(d.aliases("maison"), {})
        self.assertEqual(d.version, 1)

    def test_inside_repo_refused(self):
        repo = Path(__file__).resolve().parents[1]
        with self.assertRaises(ValueError):
            Dictionary(repo / "tmp_dictionary_should_not_exist")
        self.assertFalse((repo / "tmp_dictionary_should_not_exist").exists())

    def test_revoke_and_digest(self):
        d = Dictionary(self.root, master_ids=IDS)
        empty = d.digest("maison")
        a = d.add_alias(shop_id="maison", label="メガプレイブ", product_id="p-brave", kind="ocr_correction",
                        reviewer=R)
        after = d.digest("maison")
        self.assertNotEqual(empty, after)
        other = d.digest("bancho")
        self.assertEqual(Dictionary(self.root).digest("maison"), after)   # 保存・再読込で安定
        self.assertEqual(d.aliases("maison"), {label_key("メガプレイブ"): "p-brave"})
        d.revoke(a, reviewer=R, reason="誤登録")
        self.assertEqual(d.aliases("maison"), {})
        self.assertEqual(d.digest("maison"), empty)
        self.assertEqual(d.digest("bancho"), other)
        e = d.entries(status="revoked")[0]
        self.assertEqual((e["revoke_reason"], e["revoked_by"]), ("誤登録", R))
        self.assertTrue(e["revoked_at"])
        # 取り消した内容は再登録（初期登録の再実行など）で復活しない
        d.add_alias(shop_id="maison", label="メガプレイブ", product_id="p-brave", kind="ocr_correction", reviewer=R)
        self.assertEqual(d.aliases("maison"), {})
        with self.assertRaises(ValueError):
            d.revoke(a, reviewer="", reason="x")

    def test_alias_conflict_and_excluded(self):
        d = Dictionary(self.root, master_ids=IDS)
        d.add_alias(shop_id="maison", label="メガ", product_id="p-brave", source="1", reviewer=R)
        d.add_alias(shop_id="maison", label="メガ", product_id="p-symph", source="2", reviewer=R)
        d.add_alias(shop_id="maison", label="30th CELEBRATION BOX", product_id="p-30th", reviewer=R)
        self.assertEqual(d.aliases("maison"), {"30thcelebrationbox": "p-30th"})   # 同じ表記で別商品 → 使わない
        self.assertEqual(d.aliases("bancho"), {})
        d.add_excluded(shop_id="maison", label="※ポケセン段ボール未開封 …", reason="9種まとめ商品", reviewer=R)
        self.assertEqual(d.excluded("maison"), {"※ポケセン段ボール未開封": "9種まとめ商品"})
        self.assertEqual(d.entries(shop_id="maison", status="approved")[0]["shop_id"], "maison")

    def test_revoking_a_label_revokes_its_earlier_duplicates(self):
        d = Dictionary(self.root, master_ids=IDS)
        a = d.add_alias(shop_id="maison", label="ブレイブ", product_id="p-brave", source="img1", reviewer=R)
        d.add_alias(shop_id="maison", label="ブレイブ", product_id="p-brave", source="img2", reviewer=R)
        d.add_alias(shop_id="maison", label="ブレイブ", product_id="p-brave", kind="ocr_correction",
                    source="img3", reviewer=R)
        d.add_alias(shop_id="maison", label="シンフォ", product_id="p-symph", reviewer=R)
        x = d.add_excluded(shop_id="maison", label="9種セット まとめ", reason="9種", reviewer=R, source="img1")
        d.add_excluded(shop_id="maison", label="9種セット まとめ", reason="9種", reviewer=R, source="img2")
        d.revoke(a, reviewer=R, reason="誤登録")
        d.revoke(x, reviewer=R, reason="誤登録")
        self.assertEqual(d.aliases("maison"), {label_key("シンフォ"): "p-symph"})
        self.assertEqual(d.excluded("maison"), {})
        self.assertEqual(Dictionary(self.root).aliases("maison"), {label_key("シンフォ"): "p-symph"})
        # 取り消しの後に改めて承認した登録は有効
        d.add_alias(shop_id="maison", label="ブレイブ", product_id="p-brave", source="img9", reviewer=R)
        self.assertEqual(d.aliases("maison")[label_key("ブレイブ")], "p-brave")
        # 別の商品への同じ表記は、取り消した対応に巻き込まれない
        d2 = Dictionary(Path(self.tmp.name) / "d2", master_ids=IDS)
        b = d2.add_alias(shop_id="maison", label="メガ", product_id="p-brave", source="1", reviewer=R)
        d2.revoke(b, reviewer=R, reason="誤登録")
        d2.add_alias(shop_id="maison", label="メガ", product_id="p-symph", source="2", reviewer=R)
        self.assertEqual(d2.aliases("maison"), {"メガ": "p-symph"})

    @unittest.skipUnless(HAS_CV, "cv2/numpy が無い環境")
    def test_reference_roundtrip(self):
        import numpy as np
        d = Dictionary(self.root, master_ids=IDS)
        crop = np.zeros((40, 30, 3), np.uint8)
        crop[5:20, 5:25] = (0, 0, 255)
        vec = np.linspace(0, 1, 8).astype(np.float32)
        a = d.add_reference(shop_id="bancho", product_id="p-brave", crop=crop, vector=vec, source="sha:img r1c1",
                            evidence="目視", reviewer=R, official_name="メガブレイブ")
        self.assertTrue((self.root / "crops" / f"{a}.png").exists())
        self.assertEqual(d.add_reference(shop_id="bancho", product_id="p-brave", crop=crop, vector=vec,
                                         source="sha:img r1c1", evidence="目視", reviewer=R), a)
        refs = Dictionary(self.root).references("bancho")
        self.assertEqual(len(refs.entries), 1)
        self.assertTrue(np.array_equal(refs.entries[0]["crop"], crop))
        self.assertEqual(refs.candidates("bancho", vec, k=3)[0][0], "p-brave")
        d.revoke(a, reviewer=R, reason="別商品")
        self.assertEqual(d.references("bancho").entries, [])


class MatcherTest(unittest.TestCase):
    def test_order_excluded_dictionary_existing(self):
        m = Matcher(MASTER, aliases={"メガプレイブ": "p-brave", "ROMANCE": "op-01"},
                    excluded={"30thカードセット 9種セッ…": "9種まとめ商品"})
        self.assertEqual(m.match_name("30thカードセット9種セッ..."), ("", "excluded", "9種まとめ商品"))
        self.assertEqual(m.match_name("メガプレイブ", game="pokemon"), ("p-brave", "dictionary", ""))
        self.assertEqual(m.match_name("メガブレイブ", game="pokemon"), ("p-brave", "name", ""))
        # ゲームが違う辞書の別名は使わない
        self.assertEqual(m.match_name("ROMANCE", game="pokemon")[0], "")
        self.assertEqual(m.match_name("ROMANCE", game="one_piece"), ("op-01", "dictionary", ""))

    def test_truncated_excluded_names(self):
        m = Matcher(MASTER, excluded={"※ポケセン段ボール未開封 …": "9種まとめ商品",
                                      "30thカードセット 9種セッ…": "9種まとめ商品", "メガ…": "短い"})
        for raw in ("※ポケセン段ボール未開封 30thカードセ…", "※ポケセン段ボール未開封30thカードセット9...",
                    "30thカードセット 9種セット（プロモのみ）"):
            self.assertEqual(m.match_name(raw, game="pokemon")[1], "excluded", raw)
        # 短い対象外の表記・対象外の表記の先頭部分だけの名前は前方一致で除外しない
        self.assertEqual(m.match_name("メガブレイブ", game="pokemon"), ("p-brave", "name", ""))
        self.assertNotEqual(m.match_name("※ポケセン段ボール", game="pokemon")[1], "excluded")
        self.assertNotEqual(m.match_name("30th CELEBRATION", game="pokemon")[1], "excluded")

    def test_existing_behaviour_unchanged(self):
        m = Matcher(MASTER)
        self.assertEqual(m.match_name("メガプレイブ")[:2], ("", "none"))
        self.assertEqual(m.match_name("")[1], "none")
        self.assertEqual(m.match_name("メガシンフォニア"), ("p-symph", "name", ""))

    def test_dictionary_alias_to_missing_product(self):
        m = Matcher(MASTER, aliases={"消えた商品": "gone"})
        self.assertEqual(m.match_name("消えた商品")[:2], ("", "none"))

    def test_candidates_for_name_display_only(self):
        m = Matcher(MASTER)
        cands = m.candidates_for_name("メガプレイブ", k=2)
        self.assertEqual(cands[0][0], "p-brave")
        self.assertEqual(len(cands), 2)
        self.assertEqual(m.match_name("メガプレイブ")[0], "")   # 候補は自動の紐付けに使わない
        self.assertEqual(m.candidates_for_name(""), [])

    def test_reference_candidates_without_numpy(self):
        refs = ReferenceIndex()
        refs.add("bancho", "p-brave", [1.0, 0.0], source="a", approved_by=R)
        refs.add("bancho", "p-symph", [0.0, 1.0], source="b", approved_by=R)
        refs.add("maison", "p-30th", [1.0, 0.0], source="c", approved_by=R)
        self.assertEqual([p for p, _ in refs.candidates("bancho", [0.9, 0.1])], ["p-brave", "p-symph"])
        self.assertEqual(refs.candidates("bancho", None), [])

    def test_label_key(self):
        self.assertEqual(label_key("30th CELEBRATION BOX"), label_key("30thCELEBRATIONBOX"))
        self.assertEqual(label_key("※ポケセン段ボール未開封 …"), label_key("※ポケセン段ボール未開封..."))


if __name__ == "__main__":
    unittest.main()
