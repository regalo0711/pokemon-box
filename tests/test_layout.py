"""最終更新 display under 商品名 and column widths (layout.py)."""
import unittest
from datetime import datetime, timezone

from collectors.common import CollectionResult
from pokemon_box.backup import create_backup
from pokemon_box.export import sort_comparison
from pokemon_box.layout import (NAME_WIDTHS, PRICE_WIDTH, apply_layout, stamp_updated,
                                updated_line, updated_request)
from pokemon_box.migration import migrate
from pokemon_box.pipeline import run_all
from pokemon_box.restore import compare
from pokemon_box.sheet_schema import (BOX_SPEC, COMPARISON_COLUMNS, LOG_SHEET, MASTER_SHEET,
                                      ONE_PIECE_SPEC, SET_SPEC, SPECS, header_index)
from pokemon_box.store_order import (REQUESTED_ORDER, add_store_order_setting,
                                     apply_configured_order, apply_display_settings)

from test_category_sheets import (AT, Collector, CollectionError, box_result, categories_for,
                                  op_rec, set_rec, workbook as category_workbook)
from test_multi_shop import FakeCollector, T2, master_row, rec, workbook
from test_store_order import five_sheets, set_numbers


def stamps(client, sheet):
    """(pattern, note) of every 最終更新 request sent to ``sheet``."""
    sid = client.ids[sheet]
    out = []
    for request in client.requests:
        body = request.get("repeatCell")
        if body and "note" in body["fields"] and body["range"]["sheetId"] == sid:
            cell = body["cell"]
            out.append((cell["userEnteredFormat"]["numberFormat"]["pattern"], cell["note"]))
    return out


def homura_ok(at=T2):
    return CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000, at=at)],
                            {"シュリンクあり": 1, "シュリンクなし": 0}, at, {})


def masai_ok(at=T2):
    return CollectionResult([rec("masai", "ブラックボルト", "シュリンクあり", 20000, at=at)],
                            {"シュリンクあり": 1, "シュリンクなし": 0}, at, {})


WRITTEN = datetime(2026, 12, 12, 11, 4, 30, tzinfo=timezone.utc)  # 20:04 JST


class UpdatedTextTests(unittest.TestCase):
    def test_jst_and_partial_mark(self):
        self.assertEqual(updated_line(WRITTEN, False), "最終更新：2026/12/12 20:04")
        self.assertEqual(updated_line(WRITTEN, True), "最終更新：2026/12/12 20:04（一部店舗未更新）")
        with self.assertRaises(ValueError):
            updated_line(datetime(2026, 12, 12), False)

    def test_request_touches_only_a1_format_and_note(self):
        body = updated_request(7, WRITTEN, ["マサイ"])["repeatCell"]
        self.assertEqual(body["range"], {"sheetId": 7, "startRowIndex": 0, "endRowIndex": 1,
                                         "startColumnIndex": 0, "endColumnIndex": 1})
        self.assertNotIn("userEnteredValue", str(body))  # the value 「商品名」 is not sent
        self.assertEqual(body["cell"]["userEnteredFormat"]["numberFormat"],
                         {"type": "TEXT",
                          "pattern": '@"\n最終更新：2026/12/12 20:04（一部店舗未更新）"'})
        self.assertIn("未更新の店舗：マサイ", body["cell"]["note"])
        # E10: the colours are readable as text too.
        self.assertIn("黄色＝前回の価格", body["cell"]["note"])
        self.assertIn("赤＝取得失敗", body["cell"]["note"])
        self.assertEqual(body["fields"],
                         "userEnteredFormat.numberFormat,userEnteredFormat.wrapStrategy,note")


class StampInRunTests(unittest.TestCase):
    def publish(self, client, fakes, *, only=("homura", "masai", "lounge"), run_info=None):
        return run_all(client, only=only, factory=lambda s: fakes[s.shop_id],
                       now=lambda: WRITTEN, run_info=run_info)

    def test_success_shows_write_time_and_keeps_a1_value(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        self.publish(client, {"homura": FakeCollector(homura_ok()),
                              "masai": FakeCollector(masai_ok())}, only=("homura", "masai"))
        (pattern, note), = stamps(client, "BOX価格比較")
        self.assertEqual(pattern, '@"\n最終更新：2026/12/12 20:04"')
        self.assertNotIn("未更新", note)
        header = client.grids["BOX価格比較"][0]
        self.assertEqual(header[0], "商品名")
        header_index(header, COMPARISON_COLUMNS)  # matching by heading still works
        self.assertIsNotNone(BOX_SPEC.store_order_of(header))

    def test_one_store_failure_is_marked_partial(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        self.publish(client, {"homura": FakeCollector(homura_ok()),
                              "masai": FakeCollector(error=RuntimeError("site down"))},
                     only=("homura", "masai"))
        (pattern, note), = stamps(client, "BOX価格比較")
        self.assertIn("（一部店舗未更新）", pattern)
        self.assertIn("未更新の店舗：マサイ", note)

    def test_failed_condition_scope_is_partial(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        half = CollectionResult(masai_ok().records, {"シュリンクあり": 1}, T2,
                                {"シュリンクなし": "HTTP 503"})
        self.publish(client, {"homura": FakeCollector(homura_ok()), "masai": FakeCollector(half)},
                     only=("homura", "masai"))
        (pattern, note), = stamps(client, "BOX価格比較")
        self.assertIn("一部店舗未更新", pattern)
        self.assertIn("マサイ", note)

    def test_nothing_written_keeps_previous_time(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        self.publish(client, {"masai": FakeCollector(error=RuntimeError("down"))}, only=("masai",))
        self.assertEqual(stamps(client, "BOX価格比較"), [])

    def test_publish_failure_keeps_previous_time(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.grids[MASTER_SHEET].append(list(client.grids[MASTER_SHEET][1]))  # duplicate ID
        with self.assertRaises(ValueError):
            self.publish(client, {"homura": FakeCollector(homura_ok())}, only=("homura",))
        self.assertEqual(stamps(client, "BOX価格比較"), [])

    def test_dry_run_never_stamps(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        self.publish(client, {"homura": FakeCollector(homura_ok())}, only=("homura",),
                     run_info={"mode": "dry-run"})
        self.assertEqual(stamps(client, "BOX価格比較"), [])

    def test_sort_only_and_layout_never_stamp(self):
        client = five_sheets()
        add_store_order_setting(client)
        set_numbers(client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        client.requests.clear()
        apply_display_settings(client)
        sort_comparison(client)
        apply_layout(client)
        for spec in SPECS:
            self.assertEqual(stamps(client, spec.sheet), [])
        self.assertNotIn("numberFormat", str([r for r in client.requests if "repeatCell" in r]))

    def test_categories_get_their_own_time_and_partial_mark(self):
        client = category_workbook()
        run_all(client, factory=lambda shop: Collector(box_result(shop.shop_id)),
                categories=("pokemon_sets", "one_piece_box"),
                category_factory=categories_for({
                    "homura": CollectionResult([set_rec("homura", "スペシャルBOX ヒロシマ", 9000),
                                                op_rec("homura", "op-18", "テープ付", 5800)],
                                               {}, AT, {}, []),
                    "masai": CollectionError("HTTP 503")}),
                now=lambda: WRITTEN, run_info={"run_id": "t"})
        (box, _), = stamps(client, "BOX価格比較")
        (sets, _), = stamps(client, SET_SPEC.sheet)
        (op, op_note), = stamps(client, ONE_PIECE_SPEC.sheet)
        self.assertEqual(box, '@"\n最終更新：2026/12/12 20:04"')
        self.assertIn("一部店舗未更新", op)
        self.assertIn("マサイ", op_note)
        # one request for all sheets
        self.assertEqual(sum(1 for r in client.requests if "repeatCell" in r
                             and "note" in r["repeatCell"]["fields"]), 3)
        self.assertEqual(len({id(r) for r in client.requests}), len(client.requests))
        for spec in SPECS:
            self.assertEqual(client.grids[spec.sheet][0][0], "商品名")

    def test_display_failure_never_stops_the_run(self):
        class Refusing:
            def __init__(self):
                self.calls = []

            def metadata(self):
                return {"sheets": [{"properties": {"title": "BOX価格比較", "sheetId": 1}}]}

            def batch_update(self, requests):
                self.calls.append(requests)
                if "\n" in requests[0]["repeatCell"]["cell"]["userEnteredFormat"][
                        "numberFormat"]["pattern"]:
                    raise RuntimeError("HTTP 400")
                return {}

        client = Refusing()
        self.assertEqual(stamp_updated(client, {"BOX価格比較": (WRITTEN, [])}), [])
        self.assertEqual(client.calls[1][0]["repeatCell"]["cell"]["userEnteredFormat"]
                         ["numberFormat"]["pattern"], '@"　最終更新：2026/12/12 20:04"')

        class Broken(Refusing):
            def batch_update(self, requests):
                raise RuntimeError("down")
        warnings = stamp_updated(Broken(), {"BOX価格比較": (WRITTEN, [])})
        self.assertEqual(len(warnings), 1)


class WidthTests(unittest.TestCase):
    def setUp(self):
        self.client = five_sheets()
        add_store_order_setting(self.client)

    def width_of(self, sheet, heading):
        return self.client.column_width(sheet, self.client.grids[sheet][0].index(heading))

    def test_apply_layout_sets_widths_by_heading_and_nothing_else(self):
        set_numbers(self.client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        apply_configured_order(self.client)  # widths follow the moved columns
        before = create_backup(self.client)["backup"]
        self.client.requests.clear()
        result = apply_layout(self.client)
        self.assertEqual(compare(before, create_backup(self.client)["backup"]), [])  # values,
        # hidden columns, frozen panes, conditional formats unchanged
        for spec in SPECS:
            self.assertEqual(self.width_of(spec.sheet, "商品名"), NAME_WIDTHS[spec.key])
            for field in spec.price_fields:
                if field.endswith("_highest"):
                    continue  # hidden in v2: width left as it is
                self.assertEqual(self.width_of(spec.sheet, spec.columns[field]), PRICE_WIDTH)
            for heading in spec.own_headings:  # 当店買取: width only
                self.assertEqual(self.width_of(spec.sheet, heading), PRICE_WIDTH)
        self.assertEqual(NAME_WIDTHS, {"box": 300, "pokemon_sets": 400, "one_piece_box": 320})
        self.assertEqual(self.width_of(MASTER_SHEET, "商品名"), 400)
        self.assertEqual(self.width_of(LOG_SHEET, "取得状態"), 420)
        self.assertEqual(self.width_of(LOG_SHEET, "店舗表示順"), 100)
        self.assertEqual(result["widths"][LOG_SHEET]["M"], 180)  # 表示順 value
        for spec in (*SPECS,):
            hidden = self.client.meta[spec.sheet]["hidden_columns"]
            self.assertTrue(hidden)
            widened = {r["updateDimensionProperties"]["range"]["startIndex"]
                       for r in self.client.requests if "updateDimensionProperties" in r
                       and r["updateDimensionProperties"]["range"]["sheetId"]
                       == self.client.ids[spec.sheet]}
            self.assertFalse(widened & hidden, spec.sheet)  # internal columns untouched

    def test_scheduled_runs_and_store_order_keep_staff_widths(self):
        sheet = BOX_SPEC.sheet
        staff = {"商品名": 333, "マサイ（有・未開封）": 211, "ホムラ（無・カット）": 97,
                 "最高値（有・未開封）": 144}
        header = list(self.client.grids[sheet][0])
        for heading, px in staff.items():
            self.client.meta[sheet]["widths"][header.index(heading)] = px
        set_numbers(self.client, {s: n for n, s in enumerate(REQUESTED_ORDER, start=1)})
        self.client.requests.clear()
        run_all(self.client, only=("homura",),
                factory=lambda s: FakeCollector(CollectionResult([], {}, T2, {"シュリンクあり": "x"})),
                now=lambda: WRITTEN)  # publish + store order (columns move)
        apply_display_settings(self.client)  # sort_only
        self.assertNotEqual(self.client.grids[sheet][0], header)  # columns did move
        for heading, px in staff.items():
            self.assertEqual(self.width_of(sheet, heading), px, heading)
        self.assertFalse(any("pixelSize" in str(r) for r in self.client.requests
                             if "updateDimensionProperties" in r))

    def test_unexpected_headings_change_nothing(self):
        # Column C (first store price): B1 belongs to the sheet's own
        # 当店買取 formula and its text is deliberately not checked.
        self.client.grids[SET_SPEC.sheet][0][2] = "別の見出し"
        self.client.requests.clear()
        with self.assertRaises(ValueError):
            apply_layout(self.client)
        self.assertEqual(self.client.requests, [])


if __name__ == "__main__":
    unittest.main()
