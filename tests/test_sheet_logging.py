import unittest
from datetime import datetime, timezone

from pokemon_box.sheet_logging import (TRIM_ROOM, append_run_log, check_count_drop,
                                       homura_settings, update_homura_status)
from pokemon_box.sheet_schema import LOG_HEADERS, SETTINGS_HEADERS


class FakeLogSheet:
    """設定・ログ as one grid: store rows, blank rows, run log from row 5."""

    def __init__(self):
        self.settings = [SETTINGS_HEADERS[:],
                         ["ホムラ", "ON", 50, 39, "", "success", 0.3, "", "", ""]]
        self.logs = [LOG_HEADERS[:]]
        self.batch = []
        self.last = None

    def grid(self):
        return [r[:] for r in self.settings] + [[]] * (4 - len(self.settings)) + \
            [r[:] for r in self.logs]

    def get_values(self, range_a1):
        from pokemon_box.memory_sheets import _parse_range
        _, r1, c1, r2, c2 = _parse_range(range_a1)
        rows = self.grid()
        out = [list(r[c1:c2 + 1]) for r in rows[r1:(len(rows) if r2 is None else r2 + 1)]]
        while out and not out[-1]:
            out.pop()
        return out

    def batch_get_values(self, ranges):
        return [self.get_values(r) for r in ranges]

    def metadata(self):
        return {"sheets": [{"properties": {"title": "設定・ログ", "sheetId": 1,
                                           "gridProperties": {"rowCount": 1000,
                                                              "columnCount": 10}}}]}

    def batch_update_values(self, data):
        self.batch = data

    def update_values(self, range_a1, values):
        self.last = (range_a1, values)


class SheetLoggingTests(unittest.TestCase):
    def test_enabled_setting_and_drop_warning(self):
        client = FakeLogSheet()
        settings = homura_settings(client)
        self.assertTrue(settings["enabled"])
        self.assertEqual(check_count_drop(settings["counts"],
                         {"シュリンクあり": 40, "シュリンクなし": 35}, 0.3), [])
        warnings = check_count_drop(settings["counts"],
                                    {"シュリンクあり": 30, "シュリンクなし": 35}, 0.3)
        self.assertEqual(warnings[0].scope,
                         ("ホムラ", "pokemon", "box", "シュリンクあり"))
        client.settings[1][6] = 0.5
        changed = homura_settings(client)
        self.assertEqual(check_count_drop(changed["counts"],
                         {"シュリンクあり": 30, "シュリンクなし": 35},
                         changed["threshold"]), [])

    def test_status_and_log_writes_use_existing_sheet(self):
        client = FakeLogSheet()
        settings = homura_settings(client)
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        update_homura_status(client, settings,
                             {"シュリンクあり": 50, "シュリンクなし": 39}, now,
                             "success")
        self.assertEqual(len(client.batch), 4)
        append_run_log(client, "全件取得", "success", 89, "63商品", now=now)
        self.assertEqual(client.last[0], "'設定・ログ'!A6:F6")
        self.assertEqual(client.last[1][0][0], "2026-12-06 09:00")
        self.assertEqual(client.last[1][0][4], 89)

    def test_failed_category_keeps_previous_count_and_log_rolls_over(self):
        client = FakeLogSheet()
        settings = homura_settings(client)
        update_homura_status(client, settings, {"シュリンクあり": 45},
                             datetime(2026, 12, 10, tzinfo=timezone.utc),
                             "warning")
        ranges = [item["range"] for item in client.batch]
        self.assertIn("'設定・ログ'!C2", ranges)
        self.assertNotIn("'設定・ログ'!D2", ranges)
        client.logs.extend([["old", "ホムラ", "run", "success", 1, ""]]
                           * 984)
        append_run_log(client, "取得異常", "error", 0, "0件",
                       now=datetime(2026, 12, 10, tzinfo=timezone.utc))
        # 984 rows below the heading (row 5), wherever the heading is.
        self.assertEqual(client.last[0], "'設定・ログ'!A6:F989")
        self.assertEqual(len(client.last[1]), 984)  # freed rows are blanked
        written = [r for r in client.last[1] if any(r)]
        self.assertEqual(len(written), 984 - TRIM_ROOM)  # room for the next runs
        self.assertEqual(written[-1][2], "取得異常")



class StatusDisplayTests(unittest.TestCase):
    """E9: staff read Japanese; the codes stay the data programs read."""

    def test_known_codes_show_japanese_with_the_code(self):
        from pokemon_box.sheet_schema import status_label
        self.assertEqual(status_label("success"), "成功（success）")
        self.assertEqual(status_label("warning"), "要確認（warning）")
        self.assertEqual(status_label("error"), "エラー（error）")
        self.assertEqual(status_label("skipped"), "対象外（skipped）")
        self.assertEqual(status_label("unknown"), "unknown")  # never guessed
        self.assertEqual(status_label(""), "")


if __name__ == "__main__":
    unittest.main()
