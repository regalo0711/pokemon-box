"""北斎 in the multi-store pipeline: approved position rule, OFF in the sheet."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from collectors.common import TARGET_BOX, CollectionResult, RawListing
from collectors.hokusai import HokusaiCollector
from pokemon_box import pipeline
from pokemon_box.export import ShopRun, publish_prices
from pokemon_box.models import FetchStatus
from pokemon_box.pipeline import run_all
from pokemon_box.restore import _matches_migration_row
from pokemon_box.sheet_logging import read_layout
from pokemon_box.shops import SHOP_BY_ID, SHOPS
from test_hokusai import FIXTURES, collector
from test_multi_shop import T2, FakeCollector, cells, master_row, rec, workbook

MASTERS = [master_row("ハドウシーカー", "ハドウシーカー"), master_row("変幻の仮面", "変幻の仮面"),
           master_row("ブラックボルト", "ブラックボルト"),
           master_row("ブラックボルトDX", "ブラックボルトdx")]


def turn_on(client, label):
    row = read_layout(client)["stores"][label][0]
    client.grids["設定・ログ"][row - 1][1] = "ON"


def hokusai_fixture():
    c, _ = collector((FIXTURES / "index_pricelist_20261211.html").read_text(encoding="utf-8"))
    return c


def homura(*rows):
    records = [rec("homura", name, cond, price, at=T2) for name, cond, price in rows]
    return FakeCollector(CollectionResult(records, {"シュリンクあり": 1, "シュリンクなし": 1}, T2, {}))


class HokusaiPipelineTests(unittest.TestCase):
    def test_registry_loads_the_collector_without_a_hold(self):
        shop = SHOP_BY_ID["hokusai"]
        self.assertIsInstance(shop.load_collector(), HokusaiCollector)
        self.assertEqual((shop.raw_only_reason, shop.hold_reason), ("", ""))

    def test_off_in_the_sheet_means_never_collected(self):
        client = workbook(*MASTERS)
        called = []
        out = run_all(client, only=("hokusai",),
                      factory=lambda shop: called.append(shop) or hokusai_fixture())
        self.assertEqual(called, [])
        self.assertEqual(out["stores"]["北斎"]["state"], "skipped")
        self.assertEqual(out["publish"], None)

    def test_on_writes_first_and_second_prices_and_recomputes_summary(self):
        client = workbook(*MASTERS)
        turn_on(client, "北斎")
        fakes = {"homura": homura(("ハドウシーカー", "シュリンクあり", 6500),
                                  ("ハドウシーカー", "シュリンクなし", 6300)),
                 "hokusai": hokusai_fixture()}
        with tempfile.TemporaryDirectory() as tmp:
            out = run_all(client, only=("homura", "hokusai"), raw_dir=Path(tmp),
                          factory=lambda shop: fakes[shop.shop_id], now=lambda: T2)
            raw_csv = (Path(tmp) / "raw" / "hokusai.csv").read_text(encoding="utf-8-sig")
            matched = (Path(tmp) / "matched" / "matched.csv").read_text(encoding="utf-8-sig")
            summary = json.loads((Path(tmp) / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(out["stores"]["北斎"]["state"], "success")
        self.assertEqual(out["stores"]["北斎"]["counts"], {"シュリンクあり": 43, "シュリンクなし": 18})
        hadou = cells(client, "ハドウシーカー")
        self.assertEqual((hadou["hokusai_first_price"], hadou["hokusai_second_price"]), (6800, 6100))
        self.assertEqual((hadou["first_highest"], hadou["first_median"]), (6800, 6650))
        self.assertEqual((hadou["second_highest"], hadou["second_median"]), (6300, 6200))
        self.assertEqual(hadou["hokusai_first_raw_condition"], "2価格掲載の左")
        self.assertEqual(hadou["hokusai_second_raw_condition"], "2価格掲載の右")
        self.assertEqual(hadou["hokusai_first_raw_name"], "ハドウシーカー [M7]")
        self.assertEqual(hadou["hokusai_first_source_url"], "https://kaitori-hokusai.com/")
        self.assertEqual(hadou["hokusai_first_status"], "success")
        single = cells(client, "変幻の仮面")
        self.assertEqual((single["hokusai_first_price"], single["hokusai_second_price"]),
                         (10300, ""))
        self.assertEqual(single["second_highest"], "")
        # 通常版 and DX are separate products
        self.assertEqual(cells(client, "ブラックボルト")["hokusai_first_price"], 19500)
        self.assertEqual(cells(client, "ブラックボルトDX")["hokusai_first_price"], 20000)
        self.assertIn("6,800円 / 6,100円", raw_csv)
        self.assertIn("ハドウシーカー", matched)
        breakdown = summary["breakdown"]["stores"]["北斎"]
        self.assertTrue(breakdown["整合"])
        self.assertEqual(breakdown["総取得件数"], 61 + 15)

    def test_failed_run_keeps_last_prices_out_of_nothing(self):
        client = workbook(*MASTERS)
        turn_on(client, "北斎")
        run_all(client, only=("hokusai",), factory=lambda shop: hokusai_fixture(), now=lambda: T2)
        broken, _ = collector("<html>maintenance</html>")
        out = run_all(client, only=("homura", "hokusai"), now=lambda: T2,
                      factory=lambda shop: {"hokusai": broken,
                                            "homura": homura(("ハドウシーカー", "シュリンクあり", 7000),
                                                             ("ハドウシーカー", "シュリンクなし", 6000))
                                            }[shop.shop_id])
        self.assertEqual(out["stores"]["北斎"]["state"], "warning")
        hadou = cells(client, "ハドウシーカー")
        self.assertEqual((hadou["hokusai_first_price"], hadou["hokusai_first_status"]),
                         (6800, "error"))
        # a failed store's old price stays visible but is not in the summary
        self.assertEqual((hadou["first_highest"], hadou["first_median"]), (7000, 7000))
        self.assertEqual(hadou["second_highest"], 6000)


class RawOnlyStoreTests(unittest.TestCase):
    """The raw-only switch stays available for a store whose groups are unknown."""

    def test_raw_only_store_saves_raw_data_but_writes_no_price(self):
        raw_only = tuple(replace(s, raw_only_reason="区分未確定") if s.shop_id == "hokusai" else s
                         for s in SHOPS)
        client = workbook(*MASTERS)
        turn_on(client, "北斎")
        listing = RawListing("hokusai", "ハドウシーカー [M7]", "6,800円 / 6,100円", "",
                             "https://kaitori-hokusai.com/", T2, TARGET_BOX)
        result = CollectionResult([rec("hokusai", "ハドウシーカー", "シュリンクあり", 6800, at=T2)],
                                  {"シュリンクあり": 1}, T2, {}, [listing])
        with mock.patch.object(pipeline, "SHOPS", raw_only), \
                tempfile.TemporaryDirectory() as tmp:
            out = run_all(client, only=("hokusai",), raw_dir=Path(tmp),
                          factory=lambda shop: FakeCollector(result), now=lambda: T2)
            self.assertTrue((Path(tmp) / "raw" / "hokusai.csv").exists())
        self.assertIn("原データのみ保存（1件）", out["stores"]["北斎"]["detail"])
        self.assertEqual(out["publish"], None)


class RestoreNoteTests(unittest.TestCase):
    def test_restore_recognises_the_note_written_by_the_earlier_migration(self):
        shop = SHOP_BY_ID["hokusai"]
        for note in (shop.settings_note, *shop.legacy_notes):
            row = ["北斎", "OFF", "", "", "", "未取得", "0.3", "", "", note]
            self.assertTrue(_matches_migration_row(row), note)
        self.assertFalse(_matches_migration_row(["北斎", "OFF", "", "", "", "未取得", "0.3",
                                                 "", "", "手入力の備考"]))


if __name__ == "__main__":
    unittest.main()


class RuleScopeTests(unittest.TestCase):
    def test_position_labels_mean_nothing_for_other_stores(self):
        from pokemon_box.models import Condition, make_record
        for shop in ("homura", "masai", "lounge", "maison"):
            record = make_record(shop_id=shop, raw_name="A", game_type="pokemon",
                                 product_type="box", raw_condition="2価格掲載の左", price=1000,
                                 fetched_at=T2, source_url="https://example.com/")
            self.assertEqual((record.condition, record.price_group), (Condition.UNKNOWN, None))
        lounge = make_record(shop_id="lounge", raw_name="A", game_type="pokemon",
                             product_type="box", raw_condition="未開封", price=1000,
                             fetched_at=T2, source_url="https://example.com/")
        self.assertEqual(lounge.condition, Condition.UNOPENED)  # unchanged rule


class HokusaiMasterTests(unittest.TestCase):
    def test_unknown_names_stay_unmatched_and_aliases_match_exactly(self):
        client = workbook(master_row("ポケモンカード151", "ポケモンカード151", alias="151"))
        turn_on(client, "北斎")
        out = run_all(client, only=("hokusai",), factory=lambda shop: hokusai_fixture(),
                      now=lambda: T2)
        names = [row[0] for row in client.grids["商品マスタ"][1:]]
        self.assertEqual(names, ["ポケモンカード151"])  # nothing added
        self.assertEqual(cells(client, "ポケモンカード151")["hokusai_first_price"], 38000)
        self.assertEqual(out["stores"]["北斎"]["state"], "success")
