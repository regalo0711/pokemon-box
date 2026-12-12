"""Added categories: Pokémon sealed sets and One Piece BOX (fixtures of 2026-12-12)."""
import gzip
import json
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from collectors.common import (CARTON, ONE_PIECE_BOX, OTHER, PACK, SPECIAL_BOX, SPECIAL_SET,
                               START_DECK, STARTER_SET, TARGET_BOX, CollectionError,
                               CollectionResult, RawListing)
from collectors.extra import (ONE_PIECE, SETS, HokusaiExtra, HomuraExtra, MasaiExtra,
                              classify_set, lounge_sets, series_code, set_state)
from collectors.lounge import classify as lounge_classify
from pokemon_box import category_dry_run, history
from pokemon_box.export import product_id
from pokemon_box.models import Condition, PriceGroup, make_record

FIX = Path(__file__).parent / "fixtures" / "extra"
AT = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)


def homura_pages(fail_sub=None):
    def fetch(url):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        sub, page = int(query["product_sub_category_id"]), int(query["page"])
        if sub == fail_sub:
            raise CollectionError("HTTP 404")
        return json.loads((FIX / f"homura_sub{sub}_p{page}.json").read_text(encoding="utf-8"))
    return HomuraExtra(fetch_json=fetch, sleep=lambda _: None, now=lambda: AT)


class Pages:
    def __init__(self, pages):
        self.pages = pages

    def get_text(self, url):
        name = self.pages(url)
        if isinstance(name, Exception):
            raise name
        return gzip.decompress((FIX / name).read_bytes()).decode("utf-8")


def masai(fail_one_piece=False):
    return MasaiExtra(fetcher=Pages(lambda url: (
        (CollectionError("HTTP 503") if fail_one_piece else "masai_one-piece-card.html.gz")
        if "one-piece" in url else "masai_pokemon-supply.html.gz")), now=lambda: AT)


def hokusai():
    return HokusaiExtra(Pages(lambda url: "hokusai_top.html.gz"), now=lambda: AT)


def lounge_raw():
    def listing(name, price, item):
        return RawListing("lounge", name, price, "未開封", f"https://lounge.example/{item}", AT,
                          SPECIAL_SET, note="スペシャルセット", store_item_id=item)
    box = RawListing("lounge", "メガブレイブ", "7000", "未開封", "https://lounge.example/b", AT,
                     TARGET_BOX)
    return CollectionResult([], {"未開封": 1}, AT, {}, [
        box, listing("スペシャルBOX ポケモンセンターヒロシマ", "9500", "p1"),
        listing("25th ANNIVERSARY GOLDEN BOX", "155000", "p2"),
        listing("30th CELEBRATION カードセット ※輸送箱未開封", "14000", "p3")])


class ClassificationTests(unittest.TestCase):
    def test_set_kinds_packs_cartons_and_other_games(self):
        cases = {
            "MEGA スタートデッキ100 バトルコレクション": START_DECK,
            "スターターセットex イーブイex": STARTER_SET,
            "スペシャルBOX ヒロシマ": SPECIAL_BOX,
            "25th ANNIVERSARY GOLDEN BOX": SPECIAL_SET,
            "ロケット団の栄光 アタッシュケースセット": SPECIAL_SET,   # not a carton
            "メガブレイブ カートン": CARTON,
            "メガブレイブ（未開封パック）": PACK,
            "ハーフデッキ": PACK,
            "ONE PIECE カードゲーム スタートデッキ": OTHER,       # other game
            "RR シングル最低保証": OTHER,
            "メガブレイブ": OTHER,                                 # a BOX is not a set
        }
        for name, expected in cases.items():
            self.assertEqual(classify_set(name), expected, name)

    def test_a_start_deck_is_never_a_pokemon_box(self):
        self.assertNotEqual(lounge_classify("MEGA スタートデッキ100"), TARGET_BOX)
        self.assertEqual(classify_set("MEGA スタートデッキ100"), START_DECK)

    def test_other_conditions_are_not_plain_unopened(self):
        self.assertEqual(set_state("30th カードセット ※輸送箱未開封"), "輸送箱未開封")
        self.assertEqual(set_state("【バラセット】30th カードセット"), "バラセット")
        self.assertEqual(set_state("30th カードセット 段ボール開封済み"), "輸送箱開封済み")
        self.assertEqual(set_state("M1L&M1S セット", "ペリペリ無し"), "シュリンクなし")
        self.assertEqual(set_state("スペシャルBOX ヒロシマ", "未開封/シュリンク有りのみ"), "")
        self.assertEqual(set_state("【プロモセット】30th CELEBRATIONプロモ9種セット(未開封)"),
                         "店舗独自の組合せ")

    def test_series_codes(self):
        self.assertEqual(series_code("【BOX】OP-18 神の支配"), "OP-18")
        self.assertEqual(series_code("決戦の刻【OP16】"), "OP-16")
        self.assertEqual(series_code("THE BEST vol.2【PRB02】"), "PRB-02")
        self.assertEqual(series_code("ＥＢ－０２"), "EB-02")     # full-width text is normalized
        self.assertEqual(series_code("OP-01 と OP-02 のセット"), None)  # ambiguous
        self.assertIsNone(series_code("ロマンスドーン"))

    def test_ids_never_cross_categories(self):
        box = product_id("pokemon", "box", "メガブレイブ")
        sets = product_id("pokemon", "special_set", "メガブレイブ")
        one_piece = product_id("one_piece", "box", "op-18")
        self.assertEqual(len({box, sets, one_piece}), 3)
        # One Piece tape conditions use their own price groups
        uncut = make_record(shop_id="masai", raw_name="x【OP-18】", product_name="OP-18",
                            game_type="one_piece", product_type="box", raw_condition="テープ付き",
                            price=5700, fetched_at=AT, source_url="https://m.example/")
        cut = make_record(shop_id="masai", raw_name="x【OP-18】", product_name="OP-18",
                          game_type="one_piece", product_type="box", raw_condition="テープカット",
                          price=4900, fetched_at=AT, source_url="https://m.example/")
        plain = make_record(shop_id="lounge", raw_name="x", product_name="OP-18",
                            game_type="one_piece", product_type="box", raw_condition="未開封",
                            price=5000, fetched_at=AT, source_url="https://l.example/")
        self.assertEqual((uncut.price_group, cut.price_group, plain.price_group),
                         (PriceGroup.FIRST, PriceGroup.SECOND, None))
        self.assertEqual(cut.condition, Condition.TAPE_CUT)


class StoreTests(unittest.TestCase):
    def test_homura_sets_and_one_piece(self):
        result = homura_pages().collect_with_report()
        self.assertEqual((result.counts, result.failures), ({SETS: 25, ONE_PIECE: 25}, {}))
        kinds = {r.raw_name: r for r in result.raw}
        bara = next(r for r in result.raw if r.raw_name.startswith("【バラセット】"))
        self.assertEqual((bara.status, bara.price_group), ("", ""))
        self.assertIn("バラセット", bara.note)
        one_piece = [r for r in result.records if r.game_type == "one_piece"]
        self.assertTrue(all(r.price_group == PriceGroup.FIRST for r in one_piece))
        self.assertEqual(kinds["【BOX】OP-18 神の支配"].store_item_id, "11610")
        self.assertEqual(next(r for r in one_piece if r.raw_name == "【BOX】OP-18 神の支配").product_name,
                         "op-18")
        start = [r for r in result.raw if r.category == START_DECK]
        self.assertEqual([r.status for r in start], ["success"])

    def test_one_failing_homura_category_keeps_the_other(self):
        result = homura_pages(fail_sub=132).collect_with_report()
        self.assertEqual(result.counts, {SETS: 25, ONE_PIECE: 0})
        self.assertIn(ONE_PIECE, result.failures)

    def test_masai_tape_labels_and_codes_from_names(self):
        result = masai().collect_with_report()
        groups = {}
        for r in result.records:
            groups.setdefault(r.price_group, []).append(r)
        self.assertEqual((len(groups[PriceGroup.FIRST]), len(groups[PriceGroup.SECOND])), (22, 7))
        # The slug op12 is 神速の拳【OP11】: the code comes from the name.
        names = {r.raw_name: r.product_name for r in result.records}
        self.assertEqual(names["神速の拳【OP11】"], "op-11")
        self.assertEqual(result.store_updated_at, "2026-12-12T14:45+09:00")
        supply = [r for r in result.raw if "通常" == r.raw_condition]
        self.assertTrue(supply and all(not r.status for r in supply))  # 「通常」 ≠ 未開封

    def test_hokusai_is_raw_only_until_its_conditions_are_approved(self):
        result = hokusai().collect_with_report()
        self.assertEqual(result.records, [])
        one_piece = [r for r in result.raw if r.category == ONE_PIECE_BOX]
        self.assertEqual(len(one_piece), 25)
        self.assertTrue(all("承認待ち" in r.note for r in one_piece))
        self.assertEqual(result.store_updated_at, "2026-12-12")

    def test_lounge_sets_come_from_the_box_list_already_fetched(self):
        result = lounge_sets(lounge_raw())
        self.assertEqual([r.raw_name for r in result.records],
                         ["スペシャルBOX ポケモンセンターヒロシマ", "25th ANNIVERSARY GOLDEN BOX"])
        self.assertTrue(all(r.product_type == "special_set" and r.price_group == PriceGroup.FIRST
                            for r in result.records))
        kept = next(r for r in result.raw if "輸送箱未開封" in r.raw_name)
        self.assertEqual(kept.status, "")
        self.assertNotIn("メガブレイブ", [r.raw_name for r in result.raw])  # BOXes stay in BOX


class DryRunTests(unittest.TestCase):
    def factories(self, **overrides):
        base = {"homura": lambda: homura_pages().collect_with_report(),
                "hokusai": lambda: hokusai().collect_with_report(),
                "masai": lambda: masai().collect_with_report(),
                "lounge": lambda: lounge_sets(lounge_raw())}
        base.update(overrides)
        return base

    def test_all_categories_in_one_dry_run_without_publishing(self):
        results = category_dry_run.collect(self.factories())
        built = category_dry_run.build(results, {"run_id": "dry-1", "mode": "category-dry-run"})
        with tempfile.TemporaryDirectory() as tmp:
            summary = category_dry_run.save(Path(tmp), results, built)
            preview = (Path(tmp) / "preview_one_piece_box.csv").read_text(encoding="utf-8-sig")
            master = (Path(tmp) / "master_proposal.csv").read_text(encoding="utf-8-sig")
            observations, runs = history.load_csv(Path(tmp) / "history")
        self.assertEqual(summary["products"]["one_piece/box"], 25)
        self.assertIn("ホムラ（テープ未カット）", preview.splitlines()[0])
        eb05 = next(line for line in preview.splitlines() if line.split(",")[1] == "eb-05")
        self.assertTrue(eb05.endswith(",8000,8000"))  # best uncut / best cut
        self.assertIn("要確認", master)
        self.assertNotIn(",20", master.split("\n")[1].split("要確認")[0][-3:])  # no date guessed
        # History rows: same columns, labels per category, never compared yet.
        groups = {(o["category"], o["group"]) for o in observations}
        self.assertIn((ONE_PIECE_BOX, "テープカット"), groups)
        self.assertIn((SPECIAL_BOX, "未開封"), groups)
        self.assertNotIn((ONE_PIECE_BOX, "シュリンクあり"), groups)
        self.assertEqual({o["comparable"] for o in observations}, {0})
        self.assertEqual(len(observations), sum(r["rows"] for r in runs))

    def test_a_store_failure_does_not_stop_the_other_stores(self):
        def boom():
            raise RuntimeError("site down")
        results = category_dry_run.collect(self.factories(lounge=boom,
                                                          masai=lambda: masai(True).collect_with_report()))
        self.assertIn("店舗", results["lounge"].failures)
        self.assertIn(ONE_PIECE, results["masai"].failures)
        self.assertTrue(results["homura"].records)
        built = category_dry_run.build(results, {"run_id": "dry-2"})
        states = {r["store_id"]: r["state"] for r in built["runs"]}
        self.assertEqual(states["lounge"], "error")
        self.assertEqual(states["homura"], "success")


if __name__ == "__main__":
    unittest.main()
