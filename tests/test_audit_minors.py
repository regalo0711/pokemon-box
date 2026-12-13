"""Audit I minors fixed in round 2 (M2, M3, M7, M8, M9)."""
import unittest

from pokemon_box.pipeline import actions_report
from pokemon_box.sheet_logging import (RECORD_FAILURE_KIND, read_layout, store_settings,
                                       write_run_records)
from pokemon_box.sheet_schema import LOG_SHEET

from test_multi_shop import T2, cells, master_row, rec, workbook
from test_operational_safety import logs, result, run


class RecordFailureTests(unittest.TestCase):
    """M2: the final 設定・ログ write degrades instead of losing every row."""

    def test_a_store_name_typed_twice_during_the_run_keeps_the_log_rows(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        settings = store_settings(read_layout(client), "マサイ")
        # During the run, staff type マサイ into an empty row between the stores and the log.
        grid = client.grids[LOG_SHEET]
        blank = next(n for n, r in enumerate(grid) if n > 0 and not any(r))
        grid[blank] = ["マサイ"]
        error = write_run_records(client, [(settings, {"シュリンクあり": 3}, T2, "success",
                                            {"warning": "", "error": ""})],
                                  [("全件取得", "success", 3, "d", "マサイ")], now=T2)
        self.assertIn("duplicate store settings row", error)
        rows = logs(client)
        self.assertEqual([r[2] for r in rows[-2:]], ["全件取得", RECORD_FAILURE_KIND])
        self.assertEqual(rows[-1][3], "error")

    def test_the_run_still_returns_and_the_summary_reports_it(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        original = client.batch_update_values

        def refuse_store_rows(data, *args, **kwargs):
            if any("!C" in d["range"] or "!F" in d["range"] for d in data):
                raise RuntimeError("Sheets API HTTP 400: protected")
            return original(data, *args, **kwargs)
        client.batch_update_values = refuse_store_rows
        out = run(client, {"lounge": result(rec("lounge", "ブラックボルト", "シュリンクなし",
                                                8000), counts={"未開封": 1})})
        self.assertEqual(cells(client, "ブラックボルト")["lounge_second_price"], 8000)
        self.assertIn("protected", out["record_error"])
        text, notes, failed = actions_report(out)
        self.assertIn("店舗の状態を記録できませんでした", text)
        self.assertIn("設定・ログ", failed)  # a scheduled run fails and notifies
        self.assertTrue(any(r[2] == "全件取得" for r in logs(client)))


class PartialMarkTests(unittest.TestCase):
    """M3: a store whose records are all errors is not counted as updated."""

    def test_only_error_records_mark_the_store_not_updated(self):
        from pokemon_box.export import ShopRun
        from pokemon_box.layout import store_outcome
        from pokemon_box.models import FetchStatus
        bad = rec("masai", "ブラックボルト", "シュリンクあり", None, status=FetchStatus.ERROR)
        good = rec("homura", "ブラックボルト", "シュリンクあり", 9000)
        mixed = [rec("lounge", "ブラックボルト", "シュリンクなし", 8000),
                 rec("lounge", "ホワイトフレア", "シュリンクなし", None, status=FetchStatus.ERROR)]
        updated, missing = store_outcome([ShopRun("masai", [bad], {}, T2),
                                          ShopRun("homura", [good], {}, T2),
                                          ShopRun("lounge", mixed, {}, T2)], {})
        self.assertEqual(updated, ["ホムラ", "ラウンジ"])
        self.assertEqual(missing, ["マサイ"])


class AlertCellTests(unittest.TestCase):
    """M7: many alerts never cut an open one out of H."""

    def test_open_alerts_survive_and_recovered_ones_go_first(self):
        from pokemon_box.sheet_logging import fit_alert_text, parse_drop_alerts
        open_ = [f"【発生中】発生 2026-12-13 09:07｜マサイ/pokemon/box/状態{n}: 前回100件、今回10件"
                 for n in range(12)]
        done = [f"【回復済み】発生 2026-12-12 09:07／回復 2026-12-13 09:07｜ホムラ/pokemon/box/状態{n}: "
                f"前回10件、今回10件" for n in range(3)]
        text = "\n".join(open_ + done + ["ワンピースBOX/未開封: 取得失敗"])
        self.assertGreater(len(text), 500)
        fitted = fit_alert_text(text)
        alerts = parse_drop_alerts(fitted)
        self.assertEqual(len([a for a in alerts if not a.recovered]), 12)
        self.assertEqual(fit_alert_text("短い"), "短い")


class RestoreSettingValueTests(unittest.TestCase):
    """M9: changing M1 (表示順) after a backup never blocks a restore."""

    def check(self, fill_row1):
        from pokemon_box.backup import create_backup
        from pokemon_box.restore import RestoreError, plan_restore, restore
        client = workbook()
        row = client.grids[LOG_SHEET][0]
        if fill_row1:  # every cell of row 1 filled (no blank heading left)
            for i, v in enumerate(row):
                if v == "":
                    row[i] = f"メモ{i}"
        document = create_backup(client)
        m1 = row.index("表示順") + 1
        row[m1] = "商品名順"
        steps = plan_restore(client, document)
        self.assertEqual([c["cell"] for c in steps["changes"]], ["M1"])
        with self.assertRaises(RestoreError):  # a change after the backup: not silently
            restore(client, document)
        restore(client, document, discard_changes=True)
        self.assertEqual(client.grids[LOG_SHEET][0][m1], "発売日が新しい順")

    def test_with_blank_cells_in_row_1(self):
        self.check(False)

    def test_with_every_cell_of_row_1_filled(self):
        self.check(True)


if __name__ == "__main__":
    unittest.main()
