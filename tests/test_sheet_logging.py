import unittest
from datetime import datetime, timezone

from pokemon_box.sheet_logging import (append_run_log, check_count_drop,
                                       homura_settings, update_homura_status)
from pokemon_box.sheet_schema import LOG_HEADERS, SETTINGS_HEADERS


class FakeLogSheet:
    def __init__(self):
        self.settings = [SETTINGS_HEADERS[:],
                         ["ホムラ", "ON", 50, 39, "", "success", 0.3, ""]]
        self.logs = [LOG_HEADERS[:]]
        self.batch = []
        self.last = None

    def get_values(self, range_a1):
        return [r[:] for r in (self.logs if "A5:F" in range_a1 else self.settings)]

    def batch_update_values(self, data):
        self.batch = data

    def update_values(self, range_a1, values):
        self.last = (range_a1, values)


class SheetLoggingTests(unittest.TestCase):
    def test_enabled_setting_and_drop_guard(self):
        client = FakeLogSheet()
        settings = homura_settings(client)
        self.assertTrue(settings["enabled"])
        check_count_drop(settings["counts"],
                         {"シュリンクあり": 40, "シュリンクなし": 35}, 0.3)
        with self.assertRaisesRegex(ValueError, "件数急減"):
            check_count_drop(settings["counts"],
                             {"シュリンクあり": 30, "シュリンクなし": 35}, 0.3)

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


if __name__ == "__main__":
    unittest.main()
