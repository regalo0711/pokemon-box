"""北斎 is wired into the registry as a raw-only store and stays OFF."""
import json
import tempfile
import unittest
from pathlib import Path

from collectors.common import TARGET_BOX, CollectionResult, RawListing
from collectors.hokusai import HokusaiCollector
from pokemon_box.export import ShopRun, publish_prices
from pokemon_box.pipeline import run_all
from pokemon_box.restore import _matches_migration_row
from pokemon_box.sheet_logging import read_layout
from pokemon_box.shops import SHOP_BY_ID
from test_multi_shop import T2, FakeCollector, cells, master_row, rec, workbook


def hokusai_result():
    raw = [RawListing("hokusai", "ブラックボルト (通常) [SV11B]", "19,500円 / 18,000円", "美品",
                      "https://kaitori-hokusai.com/", T2, TARGET_BOX, note="2価格掲載")]
    # A record a future collector might return by mistake: must never be written.
    return CollectionResult([rec("hokusai", "ブラックボルト", "シュリンクあり", 19500, at=T2)],
                            {"美品": 1}, T2, {}, raw)


def turn_on(client, label):
    row = read_layout(client)["stores"][label][0]
    client.grids["設定・ログ"][row - 1][1] = "ON"


class HokusaiRegistryTests(unittest.TestCase):
    def test_registry_loads_the_raw_only_collector(self):
        shop = SHOP_BY_ID["hokusai"]
        self.assertIsInstance(shop.load_collector(), HokusaiCollector)
        self.assertTrue(shop.raw_only_reason)
        self.assertTrue(shop.settings_note.startswith("原データのみ: "))

    def test_off_by_default_and_never_collected(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        called = []
        out = run_all(client, only=("hokusai",),
                      factory=lambda shop: called.append(shop) or FakeCollector(hokusai_result()))
        self.assertEqual(called, [])
        self.assertEqual(out["stores"]["北斎"]["state"], "skipped")
        self.assertEqual(out["publish"], None)

    def test_on_saves_raw_data_but_writes_no_price(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        publish_prices(client, [ShopRun("homura", [rec("homura", "ブラックボルト", "シュリンクあり", 19000)])])
        turn_on(client, "北斎")
        homura = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19100, at=T2)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T2, {})
        fakes = {"homura": FakeCollector(homura), "hokusai": FakeCollector(hokusai_result())}
        with tempfile.TemporaryDirectory() as tmp:
            out = run_all(client, only=("homura", "hokusai"), raw_dir=Path(tmp),
                          factory=lambda shop: fakes[shop.shop_id], now=lambda: T2)
            raw_csv = (Path(tmp) / "raw" / "hokusai.csv").read_text(encoding="utf-8-sig")
            summary = json.loads((Path(tmp) / "summary.json").read_text(encoding="utf-8"))
        self.assertIn("19,500円 / 18,000円", raw_csv)
        self.assertIn("北斎", json.dumps(summary, ensure_ascii=False))
        state = out["stores"]["北斎"]
        self.assertEqual(state["state"], "success")
        self.assertIn("原データのみ保存（1件）", state["detail"])
        self.assertEqual(state["counts"], {})
        row = cells(client, "ブラックボルト")
        self.assertEqual(row["hokusai_first_price"], "")
        self.assertEqual(row["hokusai_second_price"], "")
        self.assertEqual(row["homura_first_price"], 19100)
        self.assertEqual(row["first_highest"], 19100)
        logs = [r for r in client.grids["設定・ログ"] if r and r[1:2] == ["北斎"]]
        self.assertTrue(any(r[2] == "原データのみ" for r in logs), logs)

    def test_restore_recognises_the_note_written_by_older_migrations(self):
        shop = SHOP_BY_ID["hokusai"]
        for note in (shop.settings_note, *shop.legacy_notes):
            row = ["北斎", "OFF", "", "", "", "未取得", "0.3", "", "", note]
            self.assertTrue(_matches_migration_row(row), note)
        self.assertFalse(_matches_migration_row(["北斎", "OFF", "", "", "", "未取得", "0.3",
                                                 "", "", "手入力の備考"]))


if __name__ == "__main__":
    unittest.main()
