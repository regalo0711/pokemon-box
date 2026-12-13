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


if __name__ == "__main__":
    unittest.main()
