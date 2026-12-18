"""Layout v2 (stage-2 spec §1): sheet-owned 当店買取 columns after 商品名,
最高値 moved right of the stores and hidden, 中央値 removed.

The 当店買取 columns hold the operator's array formula (row 1).  The
in-memory sheet simulates it: any value GitHub writes into rows 2.. of such
a column breaks the formula (#REF!) and is recorded in ``spill_collisions``.
Rates are never used here; the simulated formula is a dummy."""
import re
import unittest

from pokemon_box import official_check as oc
from pokemon_box.export import ShopRun, publish_prices, sort_comparison
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.migration import migrate, plan as legacy_plan
from pokemon_box.migration_v2 import (MAX_HIGHLIGHT_FORMAT, max_rule_formula,
                                      migrate as migrate_v2, plan as plan_v2,
                                      rehearse as rehearse_v2)
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_schema import (BOX_SPEC, LOG_PRIVATE_MARKER, LOG_SHEET, ONE_PIECE_SPEC,
                                      SET_SPEC, SPECS, column_letter, header_index,
                                      is_sheet_owned, shop_key)
from pokemon_box.shops import SHOPS
from pokemon_box.store_order import REQUESTED_ORDER, add_store_order_setting, apply_configured_order

from test_multi_shop import T2, legacy_workbook, rec
from test_store_order import five_sheets, set_numbers

BOX = BOX_SPEC.sheet


def dummy_formula(spec, prefix):
    """Stand-in for the operator's formula: reads the row's 最高値 (never a
    real rate), "" for a row without 商品ID."""
    def compute(header, row):
        pid = row[header.index("商品ID")]
        high = row[header.index(spec.columns[f"{prefix}_highest"])]
        if not pid:
            return ""
        return high - 100 if isinstance(high, int) else ""
    return compute


def with_formulas(client, specs=SPECS):
    for spec in specs:
        if spec.sheet in client.grids:
            for heading, prefix in zip(spec.own_headings, spec.prefixes):
                client.add_array_formula(spec.sheet, heading, dummy_formula(spec, prefix))
    return client


def column(client, sheet, heading):
    client.recalc()
    grid = client.grids[sheet]
    c = [str(h) for h in grid[0]].index(heading)
    return [row[c] if c < len(row) else "" for row in grid[1:]]


def set_sort(client, mode):
    row = client.grids[LOG_SHEET][0]
    row[row.index("表示順") + 1] = mode


class FakeArrayFormulaTests(unittest.TestCase):
    def test_a_write_into_the_spill_range_breaks_the_formula(self):
        client = with_formulas(five_sheets())
        self.assertEqual(client.spill_collisions, [])
        self.assertIsInstance(column(client, BOX, "当店買取・シュリンクあり")[0], int)
        client.batch_update_values([{"range": f"'{BOX}'!B2:B2", "values": [[""]]}])
        self.assertEqual(client.spill_collisions, [f"'{BOX}'!B2:B2"])
        self.assertEqual(column(client, BOX, "当店買取・シュリンクあり")[0], "#REF!")


class NeverWrittenTests(unittest.TestCase):
    """GitHub never writes rows 2.. of a 当店買取 column."""

    def setUp(self):
        self.client = with_formulas(five_sheets())

    def assertIntact(self):
        self.assertEqual(self.client.spill_collisions, [])
        for spec in SPECS:
            for heading in spec.own_headings:
                self.assertNotIn("#REF!", column(self.client, spec.sheet, heading))

    def test_new_product_rows_and_price_changes(self):
        before = len(self.client.grids[BOX])
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 21000),
            rec("masai", "新しいBOX", "シュリンクあり", 9000)])])
        self.assertIntact()
        self.assertEqual(len(self.client.grids[BOX]), before + 1)  # a new product row
        # The formula follows the new prices (computed by the sheet).
        self.assertIn(20900, column(self.client, BOX, "当店買取・シュリンクあり"))
        self.assertIn(8900, column(self.client, BOX, "当店買取・シュリンクあり"))
        box_writes = [w for w in self.client.writes if w.startswith(f"'{BOX}'")]
        self.assertTrue(any(w.endswith(tuple(f"!D{n}:DT{n}" for n in range(2, 10)))
                            for w in box_writes), box_writes)

    def test_display_order_rewrite_moves_github_columns_only(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "新しいBOX", "シュリンクあり", 99000)])])
        for mode in ("最高買取価格が高い順", "商品名順", "発売日が古い順", "発売日が新しい順"):
            set_sort(self.client, mode)
            for spec in SPECS:
                sort_comparison(self.client, spec)
            self.assertIntact()
        # Each product's formula value still matches its own 最高値.
        grid = self.client.grids[BOX]
        h = [str(x) for x in grid[0]]
        for row in grid[1:]:
            if row[h.index("商品ID")]:
                high = row[h.index("最高値（有・未開封）")]
                own = row[h.index("当店買取・シュリンクあり")]
                self.assertEqual(own, high - 100 if isinstance(high, int) else "")

    def test_highest_column_still_drives_the_price_order(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "新しいBOX", "シュリンクあり", 99000)])])
        set_sort(self.client, "最高買取価格が高い順")
        sort_comparison(self.client, BOX_SPEC)
        highs = [v for v in column(self.client, BOX, "最高値（有・未開封）") if v != ""]
        self.assertEqual(highs, sorted(highs, reverse=True))
        self.assertEqual(highs[0], 99000)
        self.assertIntact()

    def test_store_order_moves_and_full_run(self):
        add_store_order_setting(self.client)
        set_numbers(self.client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        result = apply_configured_order(self.client)
        self.assertEqual(result["errors"], {})
        for spec in SPECS:
            header = self.client.grids[spec.sheet][0]
            self.assertEqual(header[1:1 + len(spec.own_headings)], spec.own_headings)
        set_numbers(self.client, {s: n for n, s in enumerate(reversed(REQUESTED_ORDER), start=1)})
        self.assertEqual(apply_configured_order(self.client)["errors"], {})
        self.assertIntact()

        class Collector:
            def collect_with_report(self):
                from collectors.common import CollectionResult
                return CollectionResult(
                    [rec("masai", "ブラックボルト", "シュリンクあり", 23000, at=T2)],
                    {"シュリンクあり": 1}, T2, {})
        out = run_all(self.client, only=("masai",), factory=lambda shop: Collector(), now=lambda: T2)
        self.assertEqual(out["publish"]["store_errors"], {})
        self.assertIntact()
        self.assertIn(22900, column(self.client, BOX, "当店買取・シュリンクあり"))

    def test_any_formula_value_in_blank_rows_never_stops_publish(self):
        # Even a formula that wrongly returns text in blank rows is ignored.
        self.client.array_formulas[BOX]["当店買取・シュリンクなし"] = lambda header, row: "x"
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 21000)])])
        sort_comparison(self.client, BOX_SPEC)
        self.assertEqual(self.client.spill_collisions, [])


class RestoreWithFormulaTests(unittest.TestCase):
    def test_restore_keeps_the_formula_intact(self):
        """restore must never write into the 当店買取 spill range (rows >= 2)."""
        from pokemon_box.backup import create_backup
        from pokemon_box.restore import restore
        client = with_formulas(five_sheets())
        backup = create_backup(client)
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 21000)])])
        restore(client, backup, discard_changes=True)
        self.assertEqual(client.spill_collisions, [])


class ConditionalFormatTests(unittest.TestCase):
    def test_each_price_column_has_status_colours_and_the_max_highlight(self):
        client = five_sheets()
        for spec in SPECS:
            header = [str(h) for h in client.grids[spec.sheet][0]]
            rules = client.meta[spec.sheet]["rules"]
            self.assertEqual(len(rules), len(SHOPS) * len(spec.prefixes) * 3, spec.sheet)
            self.assertFalse([r for r in rules if r["booleanRule"]["condition"]["type"]
                              != "CUSTOM_FORMULA"])  # no 最高値-column rule any more
            ruled = {r["ranges"][0]["startColumnIndex"] for r in rules}
            for heading in spec.own_headings:
                self.assertNotIn(header.index(heading), ruled)  # 当店 columns: no colour
            for shop in SHOPS:
                for prefix in spec.prefixes:
                    def letter(key):
                        return column_letter(header.index(spec.columns[key]))
                    price = header.index(spec.columns[shop_key(shop.shop_id, prefix, "price")])
                    want = max_rule_formula(letter(shop_key(shop.shop_id, prefix, "price")),
                                            letter(f"{prefix}_highest"),
                                            letter(shop_key(shop.shop_id, prefix, "status")),
                                            letter(shop_key(shop.shop_id, prefix, "issue")))
                    mine = [r for r in rules if r["ranges"][0]["startColumnIndex"] == price]
                    self.assertEqual(len(mine), 3)
                    highlight = [r for r in mine if r["booleanRule"]["condition"]["values"][0]
                                 ["userEnteredValue"] == want]
                    self.assertEqual(len(highlight), 1, want)
                    self.assertEqual(highlight[0]["booleanRule"]["format"], MAX_HIGHLIGHT_FORMAT)
                    self.assertEqual(highlight[0]["ranges"][0]["endColumnIndex"], price + 1)

    def test_box_formula_text(self):
        # Spec §1 example: D = ホムラ（有・未開封）, R = 最高値（有・未開封）.
        header = BOX_SPEC.headers
        self.assertEqual(column_letter(header.index("ホムラ（有・未開封）")), "D")
        self.assertEqual(column_letter(header.index("最高値（有・未開封）")), "R")
        self.assertEqual(max_rule_formula("D", "R", "AE", "AF"),
                         '=AND(ISNUMBER(D2), D2=$R2, $AE2="success", $AF2="")')


def v1_workbook():
    """BOX価格比較 in layout v1 (as on the official sheet until migrate-v2),
    with prices and its old formats, store blocks in the operator's order."""
    client = legacy_workbook()
    migrate(client, enable_stores=("hokusai", "masai", "lounge"))
    add_store_order_setting(client)
    set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
    apply_configured_order(client)
    publish_prices(client, [ShopRun("masai", [
        rec("masai", "ブラックボルト", "シュリンクあり", 21000),
        rec("masai", "新しいBOX", "シュリンクなし", 7000)])])
    return client


class MigrationV2Tests(unittest.TestCase):
    def test_v1_to_v2_keeps_every_value_and_the_store_order(self):
        client = v1_workbook()
        self.assertEqual(BOX_SPEC.layout_of(client.grids[BOX][0])[0], "v1")
        before = {h: column(client, BOX, h) for h in BOX_SPEC.columns.values()}
        steps = migrate_v2(client)
        self.assertEqual(steps["changes"], [BOX])
        header = client.grids[BOX][0]
        self.assertEqual(BOX_SPEC.layout_of(header), ("v2", tuple(REQUESTED_ORDER)))
        self.assertEqual(header[1:3], ["当店買取・シュリンクあり", "当店買取・シュリンクなし"])
        self.assertEqual(header[17:19], ["最高値（有・未開封）", "最高値（無・カット）"])
        self.assertNotIn("中央値（有・未開封）", header)
        self.assertEqual(len(header), 124)
        for heading, values in before.items():
            self.assertEqual(column(client, BOX, heading)[:len(values)], values, heading)
        for heading in BOX_SPEC.own_headings:
            self.assertEqual(set(column(client, BOX, heading)), {""})
        self.assertEqual(client.meta[BOX]["hidden_columns"], set(range(17, 124)))
        self.assertEqual(len(client.meta[BOX]["rules"]), 7 * 2 * 3)
        self.assertEqual(client.column_width(BOX, 1), 120)
        # Prices publish and the formula can now be installed safely.
        with_formulas(client, [BOX_SPEC])
        publish_prices(client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 22000, at=T2)])])
        self.assertEqual(client.spill_collisions, [])
        self.assertIn(21900, column(client, BOX, "当店買取・シュリンクあり"))

    def test_v1_category_sheets_are_migrated_too(self):
        client = v1_workbook()
        for spec in (SET_SPEC, ONE_PIECE_SPEC):
            client.batch_update([{"addSheet": {"properties": {
                "title": spec.sheet, "gridProperties": {"rowCount": 1000,
                                                        "columnCount": len(spec.headers_v1)}}}}])
            client.grids[spec.sheet] = [spec.headers_v1[:]]
        steps = migrate_v2(client)
        self.assertEqual(set(steps["changes"]), {BOX, SET_SPEC.sheet, ONE_PIECE_SPEC.sheet})
        for spec in SPECS:
            self.assertEqual(client.grids[spec.sheet][0][:len(spec.own_headings) + 1],
                             ["商品名", *spec.own_headings])
            self.assertEqual(BOX_SPEC.layout_of(client.grids[BOX][0])[0], "v2")
            self.assertEqual(min(client.meta[spec.sheet]["hidden_columns"]), spec.visible_count)

    def test_second_run_and_v2_sheets_change_nothing(self):
        client = v1_workbook()
        migrate_v2(client)
        snapshot, writes = client.snapshot(), len(client.writes)
        requests = len(client.requests)
        steps = migrate_v2(client)
        self.assertEqual(steps["changes"], [])
        self.assertEqual(client.snapshot(), snapshot)
        self.assertEqual((len(client.writes), len(client.requests)), (writes, requests))
        self.assertEqual(plan_v2(five_sheets())["changes"], [])

    def test_dry_run_plans_on_a_copy_and_writes_nothing(self):
        live = v1_workbook()
        snapshot, writes, requests = live.snapshot(), len(live.writes), len(live.requests)
        report = rehearse_v2(live)
        self.assertEqual(report["changes"], [BOX])
        plan = report["plan"][BOX]
        self.assertEqual(plan["delete_median_columns"], ["R", "S"])
        self.assertEqual(plan["move_highest"], {"from": ["B", "C"], "to_after": "Q"})
        self.assertEqual(plan["insert_own_columns"], BOX_SPEC.own_headings)
        self.assertEqual(report["after"][BOX]["layout"], "v2")
        self.assertEqual(report["after"][BOX]["hidden_from"], "R")
        self.assertEqual(report["second_run_changes"], [])
        self.assertEqual(live.snapshot(), snapshot)
        self.assertEqual((len(live.writes), len(live.requests)), (writes, requests))

    def test_unknown_layout_or_format_is_refused_before_any_change(self):
        client = v1_workbook()
        client.grids[BOX][0][5] = "別の見出し"
        snapshot = client.snapshot()
        with self.assertRaisesRegex(ValueError, "neither layout v1 nor v2"):
            migrate_v2(client)
        self.assertEqual(client.snapshot(), snapshot)
        client = v1_workbook()
        client.meta[BOX]["rules"].append({"ranges": [{"sheetId": client.ids[BOX],
                                                      "startColumnIndex": 0, "endColumnIndex": 1}],
                                          "booleanRule": {"condition": {"type": "TEXT_CONTAINS",
                                                                        "values": [{"userEnteredValue": "x"}]},
                                                          "format": {}}})
        snapshot = client.snapshot()
        with self.assertRaisesRegex(ValueError, "unknown conditional format"):
            migrate_v2(client)
        self.assertEqual(client.snapshot(), snapshot)


class TransitionTests(unittest.TestCase):
    """New code on a v1 sheet (before migrate-v2): the scheduled run works."""

    def test_publish_sort_store_order_and_connection_check_on_v1(self):
        client = v1_workbook()
        legacy_plan(client)  # the workflow's connection test: no exception
        from pokemon_box.sheet_schema import COMPARISON_COLUMNS
        header_index(client.grids[BOX][0], COMPARISON_COLUMNS)
        median = column(client, BOX, "中央値（有・未開封）")

        class Collector:
            def collect_with_report(self):
                from collectors.common import CollectionResult
                return CollectionResult(
                    [rec("masai", "ブラックボルト", "シュリンクあり", 25000, at=T2),
                     rec("masai", "別のBOX", "シュリンクあり", 5000, at=T2)],
                    {"シュリンクあり": 2}, T2, {})
        set_sort(client, "最高買取価格が高い順")
        out = run_all(client, only=("masai",), factory=lambda shop: Collector(), now=lambda: T2)
        self.assertEqual(out["publish"]["store_errors"], {})
        self.assertEqual(BOX_SPEC.layout_of(client.grids[BOX][0])[0], "v1")
        highs = [v for v in column(client, BOX, "最高値（有・未開封）") if v != ""]
        self.assertEqual(highs, sorted(highs, reverse=True))
        # 中央値 is no longer computed; its old values move with their rows.
        self.assertEqual(sorted(v for v in column(client, BOX, "中央値（有・未開封）") if v != ""),
                         sorted(v for v in median if v != ""))
        set_numbers(client, {s: n for n, s in enumerate(reversed(REQUESTED_ORDER), start=1)})
        self.assertEqual(apply_configured_order(client)["errors"], {})


class PrivateSettingsAreaTests(unittest.TestCase):
    def private_area(self, client):
        row1 = client.grids[LOG_SHEET][0]
        row1 += [""] * (30 - len(row1))
        row1[21] = LOG_PRIVATE_MARKER                    # V1
        row1[23] = oc.DETECT_HEADER                      # a look-alike inside it
        for r in range(1, 25):
            row = client.grids[LOG_SHEET][r] if r < len(client.grids[LOG_SHEET]) else None
            if row is not None:
                row += [""] * (30 - len(row))
                row[22] = f"private-{r}"
        client.column_counts[LOG_SHEET] = 30
        client.meta[LOG_SHEET]["validation"][(1, 22)] = {"condition": {"type": "ONE_OF_LIST"}}

    def test_add_settings_and_runs_ignore_the_private_area(self):
        client = five_sheets()
        self.private_area(client)
        private = [row[21:] for row in client.grids[LOG_SHEET]]
        rules = dict(client.meta[LOG_SHEET]["validation"])
        result = oc.add_settings(client)
        self.assertEqual(sorted(result["settings_added"]), sorted(h for h, _, _ in oc.SETTING_CELLS))
        self.assertEqual(oc.add_settings(client)["settings_added"], [])
        add_store_order_setting(client)
        apply_configured_order(client)
        publish_prices(client, [ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 1)])])
        self.assertEqual([row[21:] for row in client.grids[LOG_SHEET]][:len(private)], private)
        self.assertEqual(client.meta[LOG_SHEET]["validation"][(1, 22)], rules[(1, 22)])
        for write in client.writes:
            if write.startswith(f"'{LOG_SHEET}'"):
                letters = re.findall(r"([A-Z]+)\d", write.split("!")[1])
                self.assertTrue(all(len(x) == 1 and x <= "U" for x in letters), write)

    def test_github_never_reads_right_of_u(self):
        client = five_sheets()
        self.private_area(client)
        reads = []
        original = client.get_values

        def spy(range_a1, render="UNFORMATTED_VALUE"):
            reads.append(range_a1)
            return original(range_a1, render)
        client.get_values = spy

        class Collector:
            def collect_with_report(self):
                from collectors.common import CollectionResult
                return CollectionResult([rec("masai", "ブラックボルト", "シュリンクあり", 23000)],
                                        {"シュリンクあり": 1}, T2, {})
        run_all(client, only=("masai",), factory=lambda shop: Collector(), now=lambda: T2)
        oc.add_settings(client)
        for r in reads:
            if r == f"'{LOG_SHEET}'!V1:V1":
                continue  # the 当店買取設定 marker cell itself (layout check)
            if r.startswith(f"'{LOG_SHEET}'"):
                end = re.findall(r":([A-Z]+)", r)
                self.assertTrue(end and end[0] <= "U" and len(end[0]) == 1, r)
        self.assertIn(f"'{LOG_SHEET}'!V1:V1", reads)

    def test_legacy_migration_never_inserts_into_a_sheet_with_a_private_area(self):
        client = legacy_workbook()
        client.column_counts[LOG_SHEET] = 30
        with self.assertRaisesRegex(ValueError, "private area"):
            legacy_plan(client)

    def test_owned_heading_rule(self):
        self.assertTrue(is_sheet_owned("当店買取・シュリンクあり"))
        self.assertFalse(is_sheet_owned("最高値（有・未開封）"))
        self.assertFalse(is_sheet_owned(None))


if __name__ == "__main__":
    unittest.main()


class OwnHeadingErrorTests(unittest.TestCase):
    """A broken 当店買取 formula (error text in B1/C1) must not stop GitHub."""

    def test_layout_still_recognised_with_error_in_own_heading(self):
        from pokemon_box.sheet_schema import SPECS, SHOPS
        for spec in SPECS:
            order = tuple(s.shop_id for s in SHOPS)
            header = list(spec.headers_for(order, "v2"))
            for i in range(1, 1 + len(spec.own_headings)):
                broken = list(header)
                broken[i] = "#ERROR!"
                self.assertEqual(spec.layout_of(broken), ("v2", order), spec.sheet)
                blank = list(header)
                blank[i] = ""          # e.g. a half-finished migration: not v2
                self.assertIsNone(spec.layout_of(blank), spec.sheet)

    def test_github_heading_in_own_position_is_rejected(self):
        from pokemon_box.sheet_schema import SPECS, SHOPS
        for spec in SPECS:
            order = tuple(s.shop_id for s in SHOPS)
            header = list(spec.headers_for(order, "v2"))
            header[1] = header[-1]          # a GitHub heading where 当店買取 belongs
            self.assertIsNone(spec.layout_of(header), spec.sheet)


class OwnHeadingTextTests(unittest.TestCase):
    def test_arbitrary_text_in_own_position_is_not_v2(self):
        """Review finding 1: only a 当店買取 heading or an error value is
        accepted in the own positions, so a hand-typed heading cannot turn
        the column into a public one that backups would keep."""
        from pokemon_box.sheet_schema import SPECS, SHOPS
        for spec in SPECS:
            order = tuple(s.shop_id for s in SHOPS)
            header = list(spec.headers_for(order, "v2"))
            header[1] = "手入力価格"
            self.assertIsNone(spec.layout_of(header), spec.sheet)

    def test_error_heading_column_is_private(self):
        from pokemon_box.private_area import private_columns
        from pokemon_box.sheet_schema import SPECS, SHOPS
        for spec in SPECS:
            order = tuple(s.shop_id for s in SHOPS)
            header = list(spec.headers_for(order, "v2"))
            header[1] = "#REF!"
            self.assertIn(1, private_columns(spec.sheet, header, len(header)), spec.sheet)
