import unittest
from datetime import datetime, timezone

from pokemon_box.models import Condition, FetchStatus, PriceGroup, make_record
from pokemon_box.normalize import normalize_condition, normalize_name
from pokemon_box.pricing import box_comparison_headers, box_comparison_rows, compare_prices
from pokemon_box.safety import validate_batch
from pokemon_box.sheets import SheetsClient


class FoundationTests(unittest.TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        def record(shop, condition, price, status=FetchStatus.SUCCESS):
            return make_record(
                shop_id=shop, raw_name="Ｐｏｋéｍｏｎ  BOX",
                product_name="Pokémon BOX", game_type="pokemon",
                product_type="box", raw_condition=condition, price=price,
                fetched_at=now, source_url=f"https://{shop}.example/1",
                status=status,
            )
        self.record = record
        self.records = [
            record("a", "シュリンクあり", 1000),
            record("b", "sealed", 1200),
        ]

    def test_normalization_and_comparison(self):
        self.assertEqual(normalize_name("  Ｐｏｋéｍｏｎ   BOX "), "pokémon box")
        result = compare_prices(self.records)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].highest, 1200)
        self.assertEqual(result[0].median, 1100)
        self.assertEqual(result[0].condition, Condition.SEALED)

    def test_two_prices_become_distinct_records(self):
        second = self.record("a", "シュリンクなし", 800)
        validate_batch([self.records[0], second])
        self.assertEqual(second.price_group, PriceGroup.SECOND)
        self.assertEqual(second.raw_condition, "シュリンクなし")

    def test_missing_price_is_not_zero(self):
        unavailable = self.record("a", "シュリンクなし", None,
                                  FetchStatus.UNAVAILABLE)
        self.assertEqual(len(compare_prices([unavailable])), 0)
        with self.assertRaises(ValueError):
            self.record("a", "シュリンクなし", 0)
        with self.assertRaises(ValueError):
            self.record("a", "シュリンクなし", 0, FetchStatus.ERROR)

    def test_unknown_and_mixed_conditions_not_compared(self):
        unknown = self.record("c", "状態記載なし", 900)
        mixed = self.record("c", "未開封", 1300)
        self.assertEqual(normalize_condition("状態記載なし"), Condition.UNKNOWN)
        self.assertEqual(len(compare_prices(self.records + [unknown, mixed])), 2)
        rows = box_comparison_rows(self.records + [mixed], ["a", "b", "c"])
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["first_highest"])
        self.assertEqual(rows[0]["first_condition"], "mixed")
        self.assertEqual(rows[0]["c_first_price"], 1300)

    def test_one_product_one_row_and_second_group(self):
        rows = box_comparison_rows(self.records + [
            self.record("a", "シュリンクなし", 700),
            self.record("b", "シュリンクなし", 900),
        ], ["a", "b"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["first_median"], 1100)
        self.assertEqual(rows[0]["second_highest"], 900)
        self.assertEqual(rows[0]["second_median"], 800)
        self.assertEqual(box_comparison_headers(["a", "b"]), [
            "product_name", "a_first_price", "a_second_price",
            "b_first_price", "b_second_price", "first_condition",
            "first_highest", "first_median", "second_condition",
            "second_highest", "second_median",
        ])

    def test_same_shop_two_states_in_one_group_is_ambiguous(self):
        with self.assertRaises(ValueError):
            box_comparison_rows([self.records[0],
                                 self.record("a", "未開封", 900)], ["a"])

    def test_safety_blocks_empty_and_duplicate(self):
        with self.assertRaises(ValueError):
            validate_batch([])
        with self.assertRaises(ValueError):
            validate_batch([self.records[0], self.records[0]])
        same_identity_new_url = make_record(
            shop_id="a", raw_name="Pokémon BOX", game_type="pokemon",
            product_type="box", raw_condition="sealed", price=1100,
            fetched_at=datetime.now(timezone.utc),
            source_url="https://a.example/another-page",
        )
        with self.assertRaises(ValueError):
            validate_batch([self.records[0], same_identity_new_url])
        validate_batch(self.records)

    def test_non_success_statuses_have_no_price(self):
        for status in (FetchStatus.SUSPENDED, FetchStatus.UNAVAILABLE,
                       FetchStatus.ERROR):
            with self.subTest(status=status):
                record = self.record("a", "シュリンクあり", None, status)
                self.assertIsNone(record.price)
                self.assertEqual(compare_prices([record]), [])

    def test_timezone_and_allowed_condition(self):
        with self.assertRaises(ValueError):
            make_record(shop_id="a", raw_name="BOX", game_type="pokemon",
                        product_type="box", raw_condition="sealed", price=100,
                        fetched_at=datetime.now(), source_url="https://a.example")
        with self.assertRaises(ValueError):
            make_record(shop_id="a", raw_name="set", game_type="one_piece",
                        product_type="special_set", raw_condition="テープカット",
                        price=100, fetched_at=datetime.now(timezone.utc),
                        source_url="https://a.example")

    def test_sheet_id_rejects_url(self):
        with self.assertRaises(ValueError):
            SheetsClient("https://docs.google.com/spreadsheets/d/abc", "token")


if __name__ == "__main__":
    unittest.main()

