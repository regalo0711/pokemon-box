"""E4: unchanged daily repeats are not logged again the same day."""
import unittest
from datetime import timedelta

from pokemon_box.models import FetchStatus
from pokemon_box.sheet_logging import LABEL_COUNT_KIND, drop_repeated_entries, previous_label_counts

from test_multi_shop import T2, master_row, rec, workbook
from test_operational_safety import logs, result, run


def kinds(client, kind):
    return [r for r in logs(client) if r[2] == kind]


class RepeatedLogTests(unittest.TestCase):
    def lounge(self, count=5):
        return {"lounge": result(rec("lounge", "ブラックボルト", "シュリンクなし", 8000),
                                 rec("lounge", "ホワイトフレア", "シュリンクあり", None,
                                     status=FetchStatus.OVER_LIMIT),
                                 counts={"未開封": count})}

    def setUp(self):
        self.client = workbook(master_row("ブラックボルト", "ブラックボルト"),
                               master_row("ホワイトフレア", "ホワイトフレア"))

    def test_unchanged_rows_are_written_once_a_day(self):
        run(self.client, self.lounge(), now=T2)
        run(self.client, self.lounge(), now=T2 + timedelta(hours=3))
        self.assertEqual(len(kinds(self.client, LABEL_COUNT_KIND)), 1)
        self.assertEqual(len(kinds(self.client, "安全上限除外")), 1)
        self.assertEqual(len(kinds(self.client, "全件取得")), 2)  # every run is still logged
        run(self.client, self.lounge(), now=T2 + timedelta(days=1))  # next day: again
        self.assertEqual(len(kinds(self.client, LABEL_COUNT_KIND)), 2)
        self.assertEqual(len(kinds(self.client, "安全上限除外")), 2)

    def test_a_changed_count_is_written_at_once_and_stays_the_memory(self):
        run(self.client, self.lounge(5), now=T2)
        run(self.client, self.lounge(9), now=T2 + timedelta(hours=1))
        run(self.client, self.lounge(5), now=T2 + timedelta(hours=2))  # back: written again
        self.assertEqual([r[4] for r in kinds(self.client, LABEL_COUNT_KIND)], [5, 9, 5])
        rows = self.client.get_values("'設定・ログ'!A1:F1000")
        self.assertEqual(previous_label_counts(None, "ラウンジ", rows), {"未開封": 5})

    def test_only_the_listed_kinds_are_reduced(self):
        rows = [["実行日時", "店舗", "種別", "状態", "件数", "詳細"]]
        rows = [["店舗"], [], [], *rows,
                ["2026-12-11 09:00", "全店舗", "店舗表示順", "warning", 0, "w"],
                ["2026-12-11 09:00", "北斎", "取得失敗", "error", 0, "e"]]
        entries = [("店舗表示順", "warning", 0, "w", "全店舗"),
                   ("取得失敗", "error", 0, "e", "北斎")]
        kept = drop_repeated_entries(entries, rows, T2 + timedelta(hours=3))
        self.assertEqual(kept, [entries[1]])  # failures are always logged
        # Another day, or no readable log: nothing is dropped.
        self.assertEqual(drop_repeated_entries(entries, rows, T2 + timedelta(days=1)), entries)
        self.assertEqual(drop_repeated_entries(entries, [], T2), entries)

    def test_store_order_warnings_stay_in_every_summary(self):
        from pokemon_box.pipeline import actions_report
        text, _, _ = actions_report({"stores": {}, "store_order": {
            "warnings": ["ホムラ: 店舗表示順が空欄です"], "errors": {}}})
        self.assertIn("店舗表示順：ホムラ: 店舗表示順が空欄です", text)


if __name__ == "__main__":
    unittest.main()
