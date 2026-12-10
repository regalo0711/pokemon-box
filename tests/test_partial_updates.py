"""Adversarial checks for partial acquisition and retained-price isolation."""
import unittest
from datetime import datetime, timezone
from urllib.error import URLError

from collectors.homura import HomuraCollector
from pokemon_box.homura_export import compare_store_columns, publish_homura
from pokemon_box.models import FetchStatus, make_record
from pokemon_box.sheet_logging import check_count_drop
from pokemon_box.sheet_schema import COMPARISON_COLUMNS, header_index
from test_homura import fixture, item
from test_homura_export import FakeSheets


OLD = datetime(2026, 12, 1, tzinfo=timezone.utc)
NEW = datetime(2026, 12, 10, tzinfo=timezone.utc)


def rec(name, condition, price, when=OLD, status=FetchStatus.SUCCESS):
    prefix = "【BOX】" if condition == "シュリンクあり" else "【シュリンク無しBOX】"
    return make_record(shop_id="homura", raw_name=prefix + name,
                       product_name=name, game_type="pokemon", product_type="box",
                       raw_condition=condition, price=price, fetched_at=when,
                       source_url="https://example.com/products", status=status)


def row_for(client, name):
    idx = header_index(client.rows[0], COMPARISON_COLUMNS)
    return next((row, idx) for row in client.rows[1:]
                if row[idx["display_name"]] == name)


class PartialUpdateTests(unittest.TestCase):
    def test_over_thirty_percent_drop_warns_and_valid_product_updates(self):
        client = FakeSheets()
        publish_homura(client, [rec("A", "シュリンクあり", 8000),
                                rec("B", "シュリンクあり", 9000)])
        warnings = check_count_drop({("ホムラ", "pokemon", "box", "シュリンクあり"): 50},
                                    {("ホムラ", "pokemon", "box", "シュリンクあり"): 30},
                                    0.3)
        self.assertEqual(len(warnings), 1)
        self.assertIn("前回50件、今回30件、減少率40.0%", warnings[0].detail)
        publish_homura(client, [rec("A", "シュリンクあり", 10000, NEW)],
                       attempted_at=NEW)
        a, ix = row_for(client, "A")
        b, _ = row_for(client, "B")
        self.assertEqual(a[ix["homura_first_price"]], 10000)
        self.assertEqual(b[ix["homura_first_price"]], 9000)
        self.assertEqual(b[ix["homura_first_status"]], "stale")
        self.assertEqual(b[ix["first_highest"]], "")

    def test_zero_records_keeps_old_prices_but_excludes_both_groups(self):
        client = FakeSheets()
        publish_homura(client, [rec("A", "シュリンクあり", 8000),
                                rec("A", "シュリンクなし", 7000)])
        before, ix = row_for(client, "A")
        last_success = before[ix["homura_first_fetched_at"]]
        publish_homura(client, [], failed_categories={
            "シュリンクあり": "カテゴリ128を0件取得",
            "シュリンクなし": "カテゴリ129を0件取得"}, attempted_at=NEW)
        after, _ = row_for(client, "A")
        self.assertEqual((after[ix["homura_first_price"]],
                          after[ix["homura_second_price"]]), (8000, 7000))
        self.assertEqual(after[ix["homura_first_fetched_at"]], last_success)
        self.assertEqual(after[ix["homura_first_attempted_at"]], NEW.isoformat())
        self.assertEqual(after[ix["homura_first_status"]], "error")
        self.assertEqual((after[ix["first_highest"]],
                          after[ix["second_highest"]]), ("", ""))

    def test_one_condition_fails_and_other_recovers_on_next_run(self):
        client = FakeSheets()
        publish_homura(client, [rec("A", "シュリンクあり", 8000),
                                rec("A", "シュリンクなし", 7000)])
        publish_homura(client, [rec("A", "シュリンクなし", 7200, NEW)],
                       failed_categories={"シュリンクあり": "HTTP 503"},
                       attempted_at=NEW)
        row, ix = row_for(client, "A")
        self.assertEqual(row[ix["homura_first_price"]], 8000)
        self.assertEqual(row[ix["homura_first_status"]], "error")
        self.assertIn("HTTP 503", row[ix["homura_first_issue"]])
        self.assertEqual(row[ix["homura_second_price"]], 7200)
        self.assertEqual(row[ix["second_highest"]], 7200)
        self.assertEqual(row[ix["first_highest"]], "")
        publish_homura(client, [rec("A", "シュリンクあり", 8500, NEW),
                                rec("A", "シュリンクなし", 7200, NEW)])
        row, _ = row_for(client, "A")
        self.assertEqual(row[ix["homura_first_status"]], "success")
        self.assertEqual(row[ix["homura_first_issue"]], "")
        self.assertEqual(row[ix["first_highest"]], 8500)

    def test_explicit_unavailable_is_blank_and_distinct_from_failed_fetch(self):
        client = FakeSheets()
        publish_homura(client, [rec("A", "シュリンクあり", 8000)])
        publish_homura(client, [rec("A", "シュリンクあり", None, NEW,
                                    FetchStatus.UNAVAILABLE)])
        row, ix = row_for(client, "A")
        self.assertEqual(row[ix["homura_first_price"]], "")
        self.assertEqual(row[ix["homura_first_status"]], "unavailable")
        self.assertEqual(row[ix["homura_first_fetched_at"]], OLD.isoformat())
        self.assertEqual(row[ix["homura_first_attempted_at"]], NEW.isoformat())
        self.assertEqual(row[ix["first_median"]], "")

    def test_other_store_remains_active_when_homura_is_stale(self):
        headings = list(COMPARISON_COLUMNS.values())
        row = [""] * len(headings)
        ix = header_index(headings, COMPARISON_COLUMNS)
        row[ix["homura_first_price"]] = 8000
        row[ix["homura_first_status"]] = "stale"
        row[ix["homura_first_raw_condition"]] = "シュリンクあり"
        row[ix["masai_first_price"]] = 10000
        row[ix["masai_first_status"]] = "success"
        row[ix["masai_first_raw_condition"]] = "シュリンクあり"
        result = compare_store_columns(row, headings, "pokemon", "box")
        self.assertEqual((result["first_highest"], result["first_median"]),
                         (10000, 10000))
        row[ix["masai_first_status"]] = "error"
        result = compare_store_columns(row, headings, "pokemon", "box")
        self.assertEqual(result["first_highest"], "")

    def test_missing_safety_columns_and_bad_id_block_before_writing(self):
        client = FakeSheets()
        publish_homura(client, [rec("A", "シュリンクあり", 8000)])
        client.rows[0] = client.rows[0][:-4]
        client.updates.clear()
        with self.assertRaisesRegex(ValueError, "missing sheet headings"):
            publish_homura(client, [rec("A", "シュリンクあり", 9000)])
        self.assertEqual(client.updates, [])
        client.rows[0] = list(COMPARISON_COLUMNS.values())
        client.master[1][6] = "wrong-id"
        with self.assertRaisesRegex(ValueError, "master identity mismatch"):
            publish_homura(client, [rec("A", "シュリンクあり", 9000)])
        self.assertEqual(client.updates, [])

    def test_corrupt_previous_price_blocks_before_writing(self):
        client = FakeSheets()
        publish_homura(client, [rec("A", "シュリンクあり", 8000)])
        ix = header_index(client.rows[0], COMPARISON_COLUMNS)
        client.rows[1][ix["homura_first_price"]] = 0
        client.updates.clear()
        with self.assertRaisesRegex(ValueError, "invalid previous price"):
            publish_homura(client, [rec("A", "シュリンクあり", 9000)])
        self.assertEqual(client.updates, [])

    def test_collector_keeps_other_category_when_one_returns_zero(self):
        pages = {128: [[item(128, 1, "A", 8000)]], 129: [[]]}
        result = HomuraCollector(fetch_json=fixture(pages), sleep=lambda _: None,
                                 now=lambda: NEW).collect_with_report()
        self.assertEqual(result.counts, {"シュリンクあり": 1,
                                         "シュリンクなし": 0})
        self.assertEqual(len(result.records), 1)
        self.assertIn("シュリンクなし", result.failures)

    def test_collector_keeps_first_page_when_later_page_fails(self):
        pages = {128: [[item(128, 1, "A", 8000)],
                       [item(128, 2, "B", 9000)]],
                 129: [[item(129, 3, "A", 7000)]]}
        base = fixture(pages)
        def fetch(url):
            if "product_sub_category_id=128" in url and "page=2" in url:
                raise URLError("timeout")
            return base(url)
        result = HomuraCollector(fetch_json=fetch, sleep=lambda _: None,
                                 now=lambda: NEW).collect_with_report()
        self.assertEqual(len(result.records), 2)
        self.assertEqual(result.counts["シュリンクあり"], 1)
        self.assertIn("シュリンクあり", result.failures)


if __name__ == "__main__":
    unittest.main()
