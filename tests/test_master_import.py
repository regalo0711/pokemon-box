"""商品マスタ registration (master_import) and exact-only generic aliases."""
import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from pokemon_box import master_import
from pokemon_box.export import ShopRun, product_id, publish_prices, sort_comparison
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.models import make_record
from pokemon_box.normalize import loose_match_key, normalize_name
from pokemon_box.release_dates import sheets_date_serial
from pokemon_box.sheet_schema import MASTER_HEADERS, SET_SPEC, header_index, product_label
from test_category_sheets import AT, URL, rows_of, set_rec, workbook

MAIN = Path("/Users/clover401/Documents/Codex/pokemon-box/work")
FINAL = MAIN / "master-proposal-2026-12-12" / "final"
COL = {h: i for i, h in enumerate(MASTER_HEADERS)}


def product(name, game="pokemon", kind="box", date="", aliases="", status="確定", notes=""):
    norm = normalize_name(name)
    return {"商品名": name, "商品種別": product_label(game, kind), "発売日": date,
            "別名・表記揺れ": aliases, "登録状態": status, "備考": notes,
            "商品ID": product_id(game, kind, norm), "正規化名": norm,
            "ゲーム種別（内部）": game, "商品区分（内部）": kind,
            "発売日出典URL": "", "公式正式名称": ""}


def write_csv(folder, name, rows):
    path = Path(folder) / name
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(MASTER_HEADERS)
        w.writerows([[r[h] for h in MASTER_HEADERS] for r in rows])
    return path


BOXES = [product("サン&ムーン", date="2017/01/27", notes="SM"),
         product("ウルトラムーン", date="2017/12/08", aliases="拡張パック「ウルトラムーン」"),
         product("ポケットモンスターカードゲーム 第1弾 拡張パック", date="1996/10/20",
                 aliases="第1弾 拡張パック")]
UNDATED = [product(name, kind="special_set", aliases=alias,
                   notes="発売日未確定（公式に発売日の記載なし）。受注 2022/05/10～")
           for name, alias in (("25th ANNIVERSARY GOLDEN BOX", ""),
                               ("プレシャス コレクターボックス", "プレシャスコレクターボックス"),
                               ("リミテッドコレクション マスターバトルセット", "マスターバトルセット"))]
WCS = product("WCS2023横浜 記念デッキ ピカチュウ", kind="special_set", date="2023/07/28",
              aliases="WCS2023横浜記念デッキ\nワールドチャンピオンシップス2023横浜",
              notes="3店舗の掲載名を統合（2026-12-12承認）。JAN未確認。")
DATED_SET = product("スペシャルBOX ポケモンセンターヒロシマ", kind="special_set",
                    date="2023/04/14")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = workbook()
        self.before = [r[:] for r in self.client.grids["商品マスタ"]]

    def csvs(self, *files):
        return [write_csv(self.tmp.name, f"{n}.csv", rows) for n, rows in enumerate(files)]

    def master(self):
        return self.client.grids["商品マスタ"]


class RegisterTests(Fixture):
    def test_appends_with_date_serials_and_rerun_is_idempotent(self):
        paths = self.csvs(BOXES, UNDATED)
        planned = master_import.plan(self.client, paths)
        self.assertEqual((planned["appended"], planned["already_present"]), (6, 0))
        self.assertEqual(self.master(), self.before)  # plan never writes
        result = master_import.register(self.client, paths)
        self.assertTrue(result["verified"])
        self.assertEqual(result["rows"], [len(self.before) + 1, len(self.before) + 6])
        master = self.master()
        self.assertEqual(master[:len(self.before)], self.before)  # existing rows untouched
        added = {r[COL["商品ID"]]: r for r in master[len(self.before):]}
        sm = added[BOXES[0]["商品ID"]]
        self.assertEqual(sm[COL["発売日"]], sheets_date_serial("2017-01-27"))
        self.assertEqual(sm[COL["発売日"]], 42762)
        self.assertEqual(added[UNDATED[0]["商品ID"]][COL["発売日"]], "")
        self.assertEqual(sm[COL["備考"]], "SM")
        writes = len(self.client.writes)
        again = master_import.register(self.client, paths)
        self.assertEqual((again["appended"], again["already_present"]), (0, 6))
        self.assertEqual(len(self.client.writes), writes)  # nothing written on a re-run
        self.assertEqual(self.master(), master)

    def test_existing_ids_and_order_never_change(self):
        ids = [r[COL["商品ID"]] for r in self.before[1:]]
        master_import.register(self.client, self.csvs(BOXES))
        self.assertEqual([r[COL["商品ID"]] for r in self.master()[1:len(ids) + 1]], ids)

    def test_partial_rerun_appends_only_missing_rows(self):
        master_import.register(self.client, self.csvs(BOXES[:1]))
        result = master_import.register(self.client, self.csvs(BOXES))
        self.assertEqual((result["appended"], result["already_present"]), (2, 1))
        self.assertEqual(len(self.master()), len(self.before) + 3)

    def test_grows_the_sheet_when_rows_run_out(self):
        self.client.row_counts["商品マスタ"] = len(self.before)
        master_import.register(self.client, self.csvs(BOXES))
        self.assertEqual(len(self.master()), len(self.before) + 3)

    def test_manifest_hashes_each_file(self):
        paths = self.csvs(BOXES, UNDATED)
        manifest = master_import.plan(self.client, paths)["manifest"]
        self.assertEqual([(m["file"], m["row_count"], m["appended"]) for m in manifest],
                         [("0.csv", 3, 3), ("1.csv", 3, 3)])
        self.assertEqual(manifest[0]["sha256"], hashlib.sha256(paths[0].read_bytes()).hexdigest())


class RefusalTests(Fixture):
    def refused(self, *files, text=""):
        with self.assertRaisesRegex(ValueError, text):
            master_import.register(self.client, self.csvs(*files))
        self.assertEqual(self.master(), self.before)

    def test_same_id_with_different_content_is_refused(self):
        master_import.register(self.client, self.csvs(BOXES))
        self.before = [r[:] for r in self.master()]
        changed = dict(BOXES[0], 備考="別の備考")
        self.refused([changed], text="different content")
        moved = dict(BOXES[0], 発売日="2017/01/28")
        self.refused([moved], text="different content")

    def test_existing_product_with_different_content_is_refused(self):
        existing = product("メガブレイブ", notes="上書きしない")
        self.assertEqual(existing["商品ID"], self.before[1][COL["商品ID"]])
        self.refused([existing], text="different content")

    def test_name_or_alias_of_another_product_is_refused(self):
        self.refused([product("メガブレイブ強化", aliases="メガブレイブ")], text="collision")
        self.refused([product("ウルトラサン", aliases="ウルトラムーン")], BOXES[1:2],
                     text="collision")

    def test_match_key_of_another_product_is_refused(self):
        # match_key('メガブレイブ [M1L] BOX') == match_key('メガブレイブ')
        self.refused([product("メガブレイブ [M1L] BOX")], text="照合キー")

    def test_same_name_in_another_kind_is_allowed(self):
        result = master_import.plan(self.client, self.csvs(
            [product("メガブレイブ", kind="special_set")]))
        self.assertEqual(result["appended"], 1)

    def test_malformed_rows_are_refused(self):
        self.refused([dict(BOXES[0], 商品ID="homura-0000000000000000")], text="商品ID")
        self.refused([dict(BOXES[0], 発売日="2017-01-27")], text="YYYY/MM/DD")
        self.refused([dict(BOXES[0], 登録状態="仮")], text="登録状態")
        self.refused([dict(BOXES[0], 商品種別="ワンピースBOX")], text="商品種別")
        self.refused([BOXES[0]], [BOXES[0]], text="also in")

    def test_wrong_header_is_refused(self):
        path = Path(self.tmp.name) / "bad.csv"
        path.write_text("商品名,発売日\nx,\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "header"):
            master_import.plan(self.client, [path])


class ProductDecisionTests(Fixture):
    def publish_sets(self, names, shop="homura"):
        return publish_prices(self.client, [ShopRun(shop, [
            set_rec(shop, name, 10000 + n) for n, name in enumerate(names)])], SET_SPEC)

    def test_undated_products_are_compared_and_sorted_last(self):
        master_import.register(self.client, self.csvs(UNDATED, [DATED_SET]))
        names = [p["商品名"] for p in UNDATED + [DATED_SET]]
        report = self.publish_sets(names)
        self.assertEqual(report["matched"], {"ホムラ": 4})
        rows, idx = rows_of(self.client, SET_SPEC)
        for p in UNDATED:
            row = rows[p["正規化名"]]
            self.assertIsInstance(row[idx["first_highest"]], int)  # compared normally
            self.assertEqual(row[idx["release_date"]], "")
        settings = self.client.grids["設定・ログ"][0]
        for mode in ("発売日が新しい順", "発売日が古い順"):
            settings[settings.index("表示順") + 1] = mode
            sort_comparison(self.client, SET_SPEC)
            grid = self.client.grids[SET_SPEC.sheet]
            order = [r[idx["normalized_name"]] for r in grid[1:] if r and r[0]]
            self.assertEqual(order[0], DATED_SET["正規化名"], mode)
            self.assertEqual(sorted(order[1:]), sorted(p["正規化名"] for p in UNDATED), mode)

    def test_wcs_store_names_merge_into_one_product(self):
        master_import.register(self.client, self.csvs([WCS]))
        publish_prices(self.client, [
            ShopRun("homura", [set_rec("homura", "ワールドチャンピオンシップス2023横浜", 9000)]),
            ShopRun("lounge", [set_rec("lounge", "WCS2023横浜記念デッキ", 9500)])], SET_SPEC)
        rows, idx = rows_of(self.client, SET_SPEC)
        self.assertEqual(list(rows), [WCS["正規化名"]])
        row = rows[WCS["正規化名"]]
        self.assertEqual((row[idx["homura_first_price"]], row[idx["lounge_first_price"]],
                          row[idx["first_highest"]]), (9000, 9500, 9500))
        self.assertEqual(len(self.master()), len(self.before) + 1)  # no auto-added row


def box_rec(shop, name):
    return make_record(shop_id=shop, raw_name=name, game_type="pokemon", product_type="box",
                       raw_condition="シュリンクあり", price=5000, fetched_at=AT, source_url=URL)


class ExactOnlyAliasTests(Fixture):
    FIRST = BOXES[2]["商品ID"]

    def resolve(self, name, shop="homura"):
        report = publish_prices(self.client, [ShopRun(shop, [box_rec(shop, name)])])
        (entry,) = [e for e in report["resolution"] if e["raw_name"] == name]
        return entry["product_id"], entry["match"]

    def test_generic_keys_are_exact_only(self):
        self.assertEqual(loose_match_key("第1弾 拡張パック"), "")
        self.assertEqual(loose_match_key("サン&ムーン"), "")
        self.assertEqual(loose_match_key("ADV 第1弾"), "adv第1弾")
        self.assertEqual(loose_match_key("ソード"), "ソード")
        self.assertEqual(loose_match_key("151"), "151")
        self.assertEqual(loose_match_key("第2弾 ポケモンジャングル"), "第2弾ポケモンジャングル")

    def test_first_set_alias_matches_exactly(self):
        master_import.register(self.client, self.csvs(BOXES))
        self.assertEqual(self.resolve("第1弾 拡張パック", "lounge"),
                         (self.FIRST, "完全一致（商品名・別名）"))
        self.assertEqual(self.resolve("第1弾　拡張パック", "lounge")[0], self.FIRST)  # NFKC

    def test_other_first_sets_do_not_match_it(self):
        master_import.register(self.client, self.csvs(BOXES))
        for name in ("ADV 第1弾", "e 第1弾 拡張パック", "第1弾",
                     "ポケモンカードゲーム 第1弾 拡張パック", "第1弾 BOX"):
            pid, match = self.resolve(name)
            self.assertNotEqual(pid, self.FIRST, name)
            self.assertNotEqual(match, "表記ゆれ一致", name)

    def test_existing_products_keep_their_matches(self):
        master_import.register(self.client, self.csvs(BOXES))
        mega = product_id("pokemon", "box", "メガブレイブ")
        self.assertEqual(self.resolve("メガブレイブ"), (mega, "完全一致（正規化名）"))
        self.assertEqual(self.resolve("メガブレイブ [M1L] BOX"), (mega, "表記ゆれ一致"))
        self.assertEqual(self.resolve("強化拡張パック ウルトラムーン")[0], BOXES[1]["商品ID"])
        self.assertEqual(self.resolve("サン&ムーン"), (BOXES[0]["商品ID"], "完全一致（正規化名）"))


@unittest.skipUnless((FINAL / "pokemon_sets.csv").exists() and
                     (MAIN / "raw-data-2026-12-12-after-publish34" / "master.json").exists(),
                     "local work/ files are not available")
class RealDataTests(unittest.TestCase):
    def test_final_csvs_register_cleanly_against_the_official_master_copy(self):
        master = json.loads((MAIN / "raw-data-2026-12-12-after-publish34" / "master.json")
                            .read_text(encoding="utf-8"))
        client = MemorySheets({"商品マスタ": [r[:] for r in master]})
        paths = [FINAL / n for n in ("lounge_past_box.csv", "pokemon_sets.csv",
                                     "one_piece_box.csv")]
        result = master_import.register(client, paths)
        self.assertEqual([m["row_count"] for m in result["manifest"]], [90, 48, 25])
        self.assertEqual((result["appended"], result["already_present"]), (163, 0))
        grid = client.grids["商品マスタ"]
        self.assertEqual(grid[:len(master)], master)
        idx = header_index(grid[0], {"s": "登録状態", "d": "発売日", "id": "商品ID"})
        added = {r[idx["id"]]: r for r in grid[len(master):]}
        for p in UNDATED:
            self.assertEqual((added[p["商品ID"]][idx["s"]], added[p["商品ID"]][idx["d"]]),
                             ("確定", ""))
        self.assertEqual(added[BOXES[2]["商品ID"]][idx["d"]], sheets_date_serial("1996-10-20"))
        self.assertEqual(master_import.register(client, paths)["appended"], 0)


if __name__ == "__main__":
    unittest.main()
