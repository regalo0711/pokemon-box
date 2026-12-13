"""Adversarial checks for product identity and whole-row display sorting."""
import unittest

from test_homura_export import FakeSheets, record
from pokemon_box.homura_export import publish_homura, sort_comparison
from pokemon_box.sheet_logging import check_count_drop
from pokemon_box.sheet_schema import COMPARISON_COLUMNS, header_index


class QualityAuditTests(unittest.TestCase):
    def test_same_day_ties_are_stable_after_repeated_sort(self):
        client = FakeSheets()
        publish_homura(client, [record("B", "シュリンクあり", 8000),
                                record("A", "シュリンクあり", 9000)])
        for master in client.master[1:]:
            master[2] = 45000
        sort_comparison(client)
        first = [row[:] for row in client.rows]
        self.assertEqual(sort_comparison(client)["moved_rows"], 0)
        self.assertEqual(client.rows, first)

    def test_dx_alias_does_not_merge_with_regular_box(self):
        client = FakeSheets()
        publish_homura(client, [record("ブラックボルト", "シュリンクあり", 8000),
                                record("ブラックボルトDX", "シュリンクあり", 9000)])
        indexes = header_index(client.rows[0], COMPARISON_COLUMNS)
        self.assertEqual(len(client.master), 3)
        self.assertEqual(len({row[indexes["product_id"]] for row in client.rows[1:]}), 2)
        self.assertEqual({row[indexes["homura_first_price"]] for row in client.rows[1:]},
                         {8000, 9000})

    def test_sort_preserves_price_status_and_source_as_one_row(self):
        client = FakeSheets()
        publish_homura(client, [record("A", "シュリンクあり", 8000),
                                record("B", "シュリンクなし", 5000)])
        indexes = header_index(client.rows[0], COMPARISON_COLUMNS)
        before = {row[indexes["product_id"]]:
                  (row[indexes["homura_first_price"]],
                   row[indexes["homura_second_price"]],
                   row[indexes["homura_first_status"]],
                   row[indexes["homura_second_status"]],
                   row[indexes["homura_first_source_url"]],
                   row[indexes["homura_second_source_url"]])
                  for row in client.rows[1:]}
        client.settings[0][1] = "最高買取価格が高い順"
        sort_comparison(client)
        after = {row[indexes["product_id"]]:
                 (row[indexes["homura_first_price"]],
                  row[indexes["homura_second_price"]],
                  row[indexes["homura_first_status"]],
                  row[indexes["homura_second_status"]],
                  row[indexes["homura_first_source_url"]],
                  row[indexes["homura_second_source_url"]])
                 for row in client.rows[1:]}
        self.assertEqual(after, before)

    def test_invalid_sort_setting_falls_back_instead_of_stopping_the_sort(self):
        # 2026-12-13: an invalid 表示順 (M1) no longer stops anything; with no
        # remembered valid setting the default 発売日が新しい順 is used.
        client = FakeSheets()
        publish_homura(client, [record("A", "シュリンクあり", 8000)])
        client.settings[0][1] = "invalid"
        self.assertEqual(sort_comparison(client)["order"], "発売日が新しい順")

    def test_invalid_sort_setting_still_publishes_prices(self):
        client = FakeSheets()
        publish_homura(client, [record("A", "シュリンクあり", 8000)])
        client.settings[0][1] = "invalid"
        publish_homura(client, [record("A", "シュリンクあり", 9000)])
        indexes = header_index(client.rows[0], COMPARISON_COLUMNS)
        self.assertEqual(client.rows[1][indexes["homura_first_price"]], 9000)

    def test_orphan_comparison_id_blocks_publish_before_mutation(self):
        client = FakeSheets()
        publish_homura(client, [record("A", "シュリンクあり", 8000)])
        client.master.pop()
        client.updates.clear()
        with self.assertRaisesRegex(ValueError, "missing from master"):
            publish_homura(client, [record("A", "シュリンクあり", 9000)])
        self.assertEqual(client.updates, [])

    def test_blank_master_display_blocks_publish_before_mutation(self):
        client = FakeSheets()
        publish_homura(client, [record("A", "シュリンクあり", 8000)])
        client.master[1][0] = ""
        client.updates.clear()
        with self.assertRaisesRegex(ValueError, "master display name is blank"):
            publish_homura(client, [record("A", "シュリンクあり", 9000)])
        self.assertEqual(client.updates, [])

    def test_drop_warning_means_more_than_thirty_percent_decline(self):
        previous = {"シュリンクあり件数": 50, "シュリンクなし件数": 39}
        self.assertEqual(check_count_drop(previous, {"シュリンクあり": 35,
                                                    "シュリンクなし": 28}, 0.3), [])
        warnings = check_count_drop(previous, {"シュリンクあり": 34,
                                               "シュリンクなし": 39}, 0.3)
        self.assertEqual(len(warnings), 1)
        self.assertEqual((warnings[0].previous, warnings[0].current), (50, 34))
        self.assertAlmostEqual(warnings[0].decrease_rate, 0.32)


if __name__ == "__main__":
    unittest.main()
