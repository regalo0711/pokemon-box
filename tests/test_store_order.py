"""店舗表示順: one integer per store in 設定・ログ, applied to all three
comparison sheets by moving whole columns; invalid settings keep the order."""
import tempfile
import unittest
from pathlib import Path

from collectors.common import CollectionResult, RawListing, TARGET_BOX
from pokemon_box import history
from pokemon_box.backup import create_backup, save_backup
from pokemon_box.category_sheets import add_category_sheets, plan as category_plan
from pokemon_box.export import ShopRun, publish_prices, sort_setting
from pokemon_box.migration import migrate, plan as migration_plan
from pokemon_box.migration_v2 import migrate as migrate_v2
from pokemon_box.models import FetchStatus, make_record
from pokemon_box.pipeline import add_store_order_from_backup, run_all
from pokemon_box.restore import compare, plan_restore, restore
from pokemon_box.sheet_schema import (BOX_SPEC, LOG_SHEET, ONE_PIECE_SPEC, SET_SPEC, SPECS,
                                      column_letter, header_index, shop_key)
from pokemon_box.shops import SHOPS
from pokemon_box.store_order import (CURRENT_ORDER, REQUESTED_ORDER, STORE_ORDER_HEADER,
                                     add_store_order_setting, apply_configured_order,
                                     apply_display_settings, read_store_order)

from test_category_sheets import AT, URL, op_rec, set_rec
from test_multi_shop import T1, legacy_workbook, rec

LABEL = {s.shop_id: s.label for s in SHOPS}


def five_sheets():
    """The official layout: migrated BOX価格比較 (with its formats, layout v2
    after migrate-v2), the two category sheets with one product each,
    商品マスタ and 設定・ログ."""
    client = legacy_workbook()
    migrate(client, enable_stores=("hokusai", "masai", "lounge"))
    migrate_v2(client)
    add_category_sheets(client)
    publish_prices(client, [ShopRun("homura", [set_rec("homura", "スペシャルBOX ヒロシマ", 9000)]),
                            ShopRun("lounge", [set_rec("lounge", "スペシャルBOX ヒロシマ", 9500)])],
                   SET_SPEC)
    publish_prices(client, [ShopRun("masai", [op_rec("masai", "OP-13", "テープ付き", 30000),
                                              op_rec("masai", "OP-13", "テープカット", 24000)])],
                   ONE_PIECE_SPEC)
    return client


def set_numbers(client, numbers):
    """numbers: {shop_id: value} written into the 店舗表示順 column."""
    rows = client.grids[LOG_SHEET]
    col = rows[0].index(STORE_ORDER_HEADER)
    label = rows[0].index("店舗")  # A (old layout) or F (new layout, rows 2..12)
    for row in (rows if label == 0 else rows[:12]):
        if len(row) > label and row[label] in {LABEL[k] for k in numbers}:
            sid = next(k for k, v in LABEL.items() if v == row[label])
            row += [""] * (col + 1 - len(row))
            row[col] = numbers[sid]


def by_heading(client, sheet):
    grid = client.grids[sheet]
    return {h: [r[c] if c < len(r) else "" for r in grid[1:]] for c, h in enumerate(grid[0])}


class StoreOrderLayoutTests(unittest.TestCase):
    def test_store_blocks_keep_their_price_groups_together(self):
        headers = BOX_SPEC.headers_for(REQUESTED_ORDER)
        first, width = BOX_SPEC.store_block
        self.assertEqual(headers[first:first + 4], ["ホムラ（有・未開封）", "ホムラ（無・カット）",
                                                     "北斎（有・未開封）", "北斎（無・カット）"])
        self.assertEqual(headers[first + 4:first + 6], ["マサイ（有・未開封）", "マサイ（無・カット）"])
        self.assertEqual(headers[BOX_SPEC.visible_count:], BOX_SPEC.headers[BOX_SPEC.visible_count:])
        for spec in SPECS:
            self.assertEqual(spec.store_order_of(spec.headers_for(REQUESTED_ORDER)), REQUESTED_ORDER)
            self.assertEqual(spec.store_order_of(spec.headers), CURRENT_ORDER)
        broken = BOX_SPEC.headers[:]
        broken[first], broken[first + 1] = broken[first + 1], broken[first]  # split groups
        self.assertIsNone(BOX_SPEC.store_order_of(broken))

    def test_initial_setting_is_the_current_order_and_moves_nothing(self):
        client = five_sheets()
        before = {s.sheet: [r[:] for r in client.grids[s.sheet]] for s in SPECS}
        added = add_store_order_setting(client)
        self.assertEqual((added["added"], added["column"]), (True, "K"))
        self.assertEqual(read_store_order(client)["order"], CURRENT_ORDER)
        result = apply_configured_order(client)
        self.assertEqual({s: r["changed"] for s, r in result["sheets"].items()},
                         {s.sheet: False for s in SPECS})
        self.assertEqual({s.sheet: client.grids[s.sheet] for s in SPECS}, before)
        # The product order setting (表示順 in L1:M1) is a separate setting.
        self.assertEqual(sort_setting(client), "発売日が新しい順")
        self.assertFalse(add_store_order_setting(client)["added"])  # never overwritten


class ApplyStoreOrderTests(unittest.TestCase):
    def setUp(self):
        self.client = five_sheets()
        add_store_order_setting(self.client)
        set_numbers(self.client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})

    def test_all_three_sheets_follow_one_setting(self):
        before = {s.sheet: by_heading(self.client, s.sheet) for s in SPECS}
        result = apply_configured_order(self.client)
        self.assertEqual(result["errors"], {})
        for spec in SPECS:
            self.assertTrue(result["sheets"][spec.sheet]["changed"])
            self.assertEqual(self.client.grids[spec.sheet][0], spec.headers_for(REQUESTED_ORDER))
            # Every value stays under its own heading (prices and internal info).
            self.assertEqual(by_heading(self.client, spec.sheet), before[spec.sheet])
        again = apply_configured_order(self.client)
        self.assertFalse(any(r["changed"] for r in again["sheets"].values()))

    def test_price_cells_stay_coloured_by_their_own_store_status(self):
        apply_configured_order(self.client)
        for spec in SPECS:
            header = self.client.grids[spec.sheet][0]
            rules = self.client.meta[spec.sheet]["rules"]
            for shop in SHOPS:
                for prefix in spec.prefixes:
                    price = header.index(spec.columns[shop_key(shop.shop_id, prefix, "price")])
                    status = column_letter(header.index(
                        spec.columns[shop_key(shop.shop_id, prefix, "status")]))
                    formulas = [r["booleanRule"]["condition"]["values"][0]["userEnteredValue"]
                                for r in rules if r["ranges"][0]["startColumnIndex"] == price
                                and r["booleanRule"]["condition"]["type"] == "CUSTOM_FORMULA"]
                    highlight = [f for f in formulas if f.startswith("=AND(")]
                    self.assertEqual(sorted(set(formulas) - set(highlight)),
                                     sorted([f'=${status}2="stale"', f'=${status}2="error"']))
                    # The 最高値 highlight reads the same store's 状態 column.
                    # (Sheets shifts its relative D2 with the column; the
                    # in-memory copy does not rewrite formulas.)
                    self.assertEqual(len(highlight), 1)
                    self.assertIn(f'${status}2="success"', highlight[0])

    def test_off_store_keeps_its_columns_and_on_off_is_unchanged(self):
        settings_before = [r[:10] for r in self.client.grids[LOG_SHEET]]
        apply_configured_order(self.client)
        header = self.client.grids["BOX価格比較"][0]
        for heading in ("メゾン（有・未開封）", "メゾン（無・カット）", "メゾン・第1取得状態"):
            self.assertIn(heading, header)
        self.assertEqual([r[:10] for r in self.client.grids[LOG_SHEET]], settings_before)

    def test_publishing_after_reordering_writes_under_the_right_heading(self):
        apply_configured_order(self.client)
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 18500, at=T1)])])
        grid = self.client.grids["BOX価格比較"]
        idx = header_index(grid[0], BOX_SPEC.columns)
        row = next(r for r in grid[1:] if r[0] == "ブラックボルト")
        self.assertEqual((row[idx["masai_first_price"]], row[idx["masai_first_status"]]),
                         (18500, "success"))
        self.assertEqual(row[idx["homura_first_price"]], 19000)
        self.assertEqual(grid[0][idx["masai_first_price"]], "マサイ（有・未開封）")

    def test_display_run_applies_store_and_product_order_without_collecting(self):
        result = apply_display_settings(self.client)
        self.assertEqual(set(result["products"]), {s.sheet for s in SPECS})
        self.assertEqual(self.client.grids["BOX価格比較"][0], BOX_SPEC.headers_for(REQUESTED_ORDER))

    def test_reordered_sheets_are_still_recognised(self):
        apply_configured_order(self.client)
        self.assertIsNone(migration_plan(self.client)["comparison"])
        self.assertEqual(category_plan(self.client)["present"], [SET_SPEC.sheet, ONE_PIECE_SPEC.sheet])


class InvalidStoreOrderTests(unittest.TestCase):
    def check_kept(self, numbers, fragment):
        client = five_sheets()
        add_store_order_setting(client)
        apply_configured_order(client)
        before = {s.sheet: [r[:] for r in client.grids[s.sheet]] for s in SPECS}
        set_numbers(client, numbers)
        result = apply_configured_order(client)
        self.assertIsNone(read_store_order(client)["order"])
        self.assertTrue(any(fragment in w for w in result["warnings"]), result["warnings"])
        self.assertEqual(result["sheets"], {})
        self.assertEqual({s.sheet: client.grids[s.sheet] for s in SPECS}, before)

    def test_duplicate_number(self):
        self.check_kept({"masai": 1}, "重複")

    def test_blank(self):
        self.check_kept({"lounge": ""}, "空欄")

    def test_not_a_whole_number(self):
        for value in ("abc", 0, -1, 1.5, True):
            with self.subTest(value=value):
                self.check_kept({"lounge": value}, "整数")

    def test_numbers_need_not_be_consecutive(self):
        client = five_sheets()
        add_store_order_setting(client)
        set_numbers(client, {"homura": 10, "hokusai": 20, "masai": 30, "lounge": 40,
                             "maison": 50, "bancho": 60, "daruma_nagano": 70})
        self.assertEqual(read_store_order(client)["order"], REQUESTED_ORDER)

    def test_a_bad_setting_is_logged_and_the_run_still_publishes(self):
        client = five_sheets()
        add_store_order_setting(client)
        set_numbers(client, {"masai": 1})
        result = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19100)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T1, {}, [])

        class C:
            def collect_with_report(self):
                return result
        out = run_all(client, only=("homura",), factory=lambda shop: C())
        self.assertEqual(out["store_order"]["order"], [])
        logs = [r for r in client.grids[LOG_SHEET] if len(r) > 3 and r[2] == "店舗表示順"]
        self.assertTrue(logs and all("前回の表示順を維持" in r[5] for r in logs))
        self.assertEqual(client.grids["BOX価格比較"][0], BOX_SPEC.headers)


class FiveSheetBackupTests(unittest.TestCase):
    def test_backup_holds_all_five_sheets_and_restore_puts_them_back(self):
        client = five_sheets()
        add_store_order_setting(client)
        document = create_backup(client)
        self.assertEqual(set(document["backup"]["sheets"]),
                         {"BOX価格比較", "商品マスタ", "設定・ログ", SET_SPEC.sheet, ONE_PIECE_SPEC.sheet})
        set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        apply_configured_order(client)
        publish_prices(client, [ShopRun("homura", [set_rec("homura", "スペシャルBOX ヒロシマ", 8000)])],
                       SET_SPEC)
        steps = plan_restore(client, document)
        sheets = {c["sheet"] for c in steps["changes"]}
        self.assertIn(SET_SPEC.sheet, sheets)
        restore(client, document, discard_changes=True)
        self.assertEqual(compare(document["backup"], create_backup(client)["backup"]), [])
        self.assertEqual(client.grids[SET_SPEC.sheet][0], SET_SPEC.headers)

    def test_a_three_sheet_backup_leaves_later_sheets_alone(self):
        client = legacy_workbook()
        migrate(client)
        document = create_backup(client)
        self.assertEqual(len(document["backup"]["sheets"]), 3)
        add_category_sheets(client)
        steps = plan_restore(client, document)
        self.assertEqual(sorted(steps["sheets_added_after_backup"]),
                         sorted([SET_SPEC.sheet, ONE_PIECE_SPEC.sheet]))
        restore(client, document)
        self.assertIn(SET_SPEC.sheet, client.grids)

    def test_adding_the_setting_changes_only_column_k(self):
        client = five_sheets()
        with tempfile.TemporaryDirectory() as tmp:
            path = save_backup(create_backup(client), Path(tmp) / "pre-migration-x.json")
            result = add_store_order_from_backup(client, path)
        self.assertEqual(result["column"], "K")
        self.assertEqual(read_store_order(client)["order"], REQUESTED_ORDER)
        self.assertEqual(client.grids[LOG_SHEET][0][10], STORE_ORDER_HEADER)


class HighPriceTests(unittest.TestCase):
    def test_capped_listing_keeps_its_raw_price_name_condition_and_url_in_history(self):
        client = five_sheets()
        capped = rec("lounge", "ブラックボルト", "未開封", None, at=T1,
                     status=FetchStatus.OVER_LIMIT)
        raw = [RawListing("lounge", "ブラックボルト", 12_000_000, "未開封", "https://lounge.example/",
                          T1, TARGET_BOX, price_group="first", status="over_limit")]

        class C:
            def collect_with_report(self):
                return CollectionResult([capped], {"未開封": 1, "シュリンクなし": 0}, T1, {}, raw)
        with tempfile.TemporaryDirectory() as tmp:
            run_all(client, only=("lounge",), factory=lambda shop: C(), raw_dir=Path(tmp),
                    run_info={"run_id": "t-1"})
            observations, _ = history.load_csv(Path(tmp) / "history")
        row = next(o for o in observations if o["store_id"] == "lounge")
        self.assertEqual((row["raw_price"], row["raw_name"], row["raw_condition"], row["source_url"],
                          row["status"], row["comparable"]),
                         ("12000000", "ブラックボルト", "未開封", "https://lounge.example/",
                          "安全上限による除外", 0))
        grid = client.grids["BOX価格比較"]
        idx = header_index(grid[0], BOX_SPEC.columns)
        box = next(r for r in grid[1:] if r[0] == "ブラックボルト")
        self.assertEqual(box[idx["lounge_first_price"]], "")
        self.assertEqual(box[idx["first_highest"]], 19000)


if __name__ == "__main__":
    unittest.main()


class ReviewFixTests(unittest.TestCase):
    def test_backup_taken_before_the_setting_can_still_be_restored(self):
        client = five_sheets()
        document = create_backup(client)
        add_store_order_setting(client)
        set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        apply_configured_order(client)
        steps = plan_restore(client, document)
        self.assertFalse([c for c in steps["changes"] if c["sheet"] == LOG_SHEET], steps["changes"])
        restore(client, document)
        self.assertEqual(compare(document["backup"], create_backup(client)["backup"]), [])
        self.assertNotIn(STORE_ORDER_HEADER, client.grids[LOG_SHEET][0])

    def test_migration_and_rehearsal_accept_a_reordered_sheet(self):
        client = five_sheets()
        add_store_order_setting(client)
        set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        apply_configured_order(client)
        migrate(client)  # already current: must not raise
        self.assertEqual(client.grids["BOX価格比較"][0], BOX_SPEC.headers_for(REQUESTED_ORDER))

    def test_heading_written_twice_is_a_warning_and_products_are_still_sorted(self):
        client = five_sheets()
        add_store_order_setting(client)
        client.grids[LOG_SHEET][0] += [""] * (14 - len(client.grids[LOG_SHEET][0]))
        client.grids[LOG_SHEET][0][13] = STORE_ORDER_HEADER
        result = apply_display_settings(client)
        self.assertTrue(result["stores"]["warnings"])
        self.assertEqual(set(result["products"]), {s.sheet for s in SPECS})

    def test_a_wrong_rule_after_the_move_fails_only_that_sheet(self):
        # The rules of all moved sheets are read in one request after the
        # moves; a rule that no longer reads its own 状態 column still fails
        # that sheet (reported), and the other sheets are still checked.
        client = five_sheets()
        add_store_order_setting(client)
        client.meta["BOX価格比較"]["rules"].append({
            "ranges": [{"sheetId": client.ids["BOX価格比較"], "startColumnIndex": 0,
                        "endColumnIndex": len(client.grids["BOX価格比較"][0])}],
            "booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                          "values": [{"userEnteredValue": "=TRUE"}]},
                            "format": {}}})
        set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        structure_reads = []
        original = client.get_structure
        client.get_structure = lambda titles: structure_reads.append(list(titles)) or original(titles)
        result = apply_configured_order(client)
        self.assertIn("確認に失敗", result["errors"]["BOX価格比較"])
        self.assertNotIn("BOX価格比較", result["sheets"])
        others = [s.sheet for s in SPECS if s.sheet != "BOX価格比較"]
        self.assertTrue(all(result["sheets"][name]["changed"] for name in others))
        self.assertEqual(len(structure_reads), 1)
        self.assertEqual(set(structure_reads[0]), {s.sheet for s in SPECS})

    def test_a_rule_starting_at_column_a_is_read_like_the_real_api_sends_it(self):
        client = five_sheets()
        add_store_order_setting(client)
        client.meta["BOX価格比較"]["rules"].append({"ranges": [{"sheetId": client.ids["BOX価格比較"],
                                                                "endColumnIndex": 1}],
                                                     "booleanRule": {"condition": {
                                                         "type": "CUSTOM_FORMULA",
                                                         "values": [{"userEnteredValue": "=$A2=\"\""}]},
                                                         "format": {}}})
        set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        self.assertEqual(apply_configured_order(client)["errors"], {})
