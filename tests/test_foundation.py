import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from pokemon_box.models import (Condition, FetchStatus, OUTPUT_CONDITIONS,
                                PriceGroup, make_record)
from pokemon_box.normalize import normalize_condition, normalize_name
from pokemon_box.pricing import (box_comparison_headers, box_comparison_rows,
                                 compare_prices, prepare_comparison)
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

    def typed_record(self, shop, game, kind, condition, price=1000,
                     status=FetchStatus.SUCCESS, name="sample"):
        return make_record(
            shop_id=shop, raw_name=name, product_name=name,
            game_type=game, product_type=kind, raw_condition=condition,
            price=price, fetched_at=datetime.now(timezone.utc),
            source_url=f"https://{shop}.example/{name}", status=status,
        )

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
        self.assertEqual(len(compare_prices(self.records + [unknown, mixed])), 1)
        output = prepare_comparison(self.records + [mixed], ["a", "b", "c"])
        rows = output.rows
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["first_highest"], 1200)
        self.assertEqual(rows[0]["first_condition"], "sealed")
        self.assertIsNone(rows[0]["c_first_price"])
        self.assertEqual(output.issues[0].reason, "out_of_scope_condition")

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
            "game_type", "product_type", "product_name",
            "a_first_price", "a_second_price",
            "b_first_price", "b_second_price", "first_condition",
            "first_highest", "first_median", "second_condition",
            "second_highest", "second_median",
        ])

    def test_same_shop_two_states_in_one_group_is_ambiguous(self):
        output = prepare_comparison([self.records[0],
                                     self.record("a", "未開封", 900)], ["a"])
        self.assertEqual(output.rows[0]["a_first_price"], 1000)
        self.assertEqual(output.issues[0].reason, "out_of_scope_condition")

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
        retained = make_record(shop_id="a", raw_name="set", game_type="one_piece",
                               product_type="special_set", raw_condition="テープカット",
                               price=100, fetched_at=datetime.now(timezone.utc),
                               source_url="https://a.example")
        self.assertIsNone(retained.price_group)

    def test_sheet_id_rejects_url(self):
        with self.assertRaises(ValueError):
            SheetsClient("https://docs.google.com/spreadsheets/d/abc", "token")

    def test_price_number_format_targets_only_selected_columns(self):
        client = SheetsClient("test-sheet", "token")
        with patch.object(client, "_request", return_value={}) as request:
            client.format_number_columns(7, [3, 5, 8], 1000)
        path, = request.call_args.args
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(path, ":batchUpdate")
        self.assertEqual(request.call_args.kwargs["method"], "POST")
        self.assertEqual([item["repeatCell"]["range"]["startColumnIndex"]
                          for item in payload["requests"]], [3, 5, 8])
        self.assertTrue(all(item["repeatCell"]["fields"] ==
                            "userEnteredFormat.numberFormat" and
                            item["repeatCell"]["cell"]["userEnteredFormat"]
                            ["numberFormat"]["pattern"] == "#,##0"
                            for item in payload["requests"]))

    def test_release_date_column_keeps_its_date_format(self):
        client = SheetsClient("test-sheet", "token")
        with patch.object(client, "_request", return_value={}) as request:
            client.format_number_columns(7, [3], 1000, date_columns=(20,))
        requests = request.call_args.kwargs["payload"]["requests"]
        self.assertEqual([(r["repeatCell"]["range"]["startColumnIndex"],
                           r["repeatCell"]["cell"]["userEnteredFormat"]["numberFormat"])
                          for r in requests],
                         [(3, {"type": "NUMBER", "pattern": "#,##0"}),
                          (20, {"type": "DATE", "pattern": "yyyy/mm/dd"})])
        self.assertTrue(all(r["repeatCell"]["fields"] == "userEnteredFormat.numberFormat"
                            for r in requests))

    def test_output_policy_for_all_four_product_types(self):
        cases = [
            ("pokemon", "box", "シュリンクあり", PriceGroup.FIRST),
            ("pokemon", "box", "シュリンクなし", PriceGroup.SECOND),
            ("pokemon", "special_set", "未開封", PriceGroup.FIRST),
            ("one_piece", "box", "未開封(テープ未カット)", PriceGroup.FIRST),
            ("one_piece", "box", "テープカット", PriceGroup.SECOND),
            ("one_piece", "special_set", "未開封", PriceGroup.FIRST),
        ]
        for game, kind, label, group in cases:
            with self.subTest(game=game, kind=kind, label=label):
                record = self.typed_record("a", game, kind, label)
                self.assertEqual(record.price_group, group)
                row = prepare_comparison([record], ["a"]).rows[0]
                self.assertEqual(row[f"a_{group}_price"], 1000)

    def test_special_sets_second_price_remains_blank(self):
        for game in ("pokemon", "one_piece"):
            with self.subTest(game=game):
                records = [self.typed_record("a", game, "special_set", "未開封"),
                           self.typed_record("b", game, "special_set", "開封済み", 500)]
                output = prepare_comparison(records, ["a", "b"])
                self.assertIsNone(output.rows[0]["b_second_price"])
                self.assertIsNone(output.rows[0]["second_highest"])
                self.assertEqual(output.issues[0].reason, "out_of_scope_condition")

    def test_one_piece_box_requires_uncut_tape_evidence(self):
        bare = self.typed_record("a", "one_piece", "box", "未開封")
        uncut = self.typed_record("b", "one_piece", "box", "未開封(テープ未カット)")
        self.assertEqual(bare.condition, Condition.UNOPENED)
        self.assertIsNone(bare.price_group)
        self.assertEqual(uncut.price_group, PriceGroup.FIRST)
        output = prepare_comparison([bare, uncut], ["a", "b"])
        self.assertIsNone(output.rows[0]["a_first_price"])
        self.assertEqual(output.rows[0]["b_first_price"], 1000)

    def test_duplicate_affects_only_its_shop_and_group(self):
        first = self.record("a", "シュリンクあり", 1000)
        duplicate = self.record("a", "シュリンクあり", 1100)
        other = self.record("b", "シュリンクあり", 1200)
        second = self.record("a", "シュリンクなし", 800)
        output = prepare_comparison([first, duplicate, other, second], ["a", "b"])
        row = output.rows[0]
        self.assertIsNone(row["a_first_price"])
        self.assertEqual(row["b_first_price"], 1200)
        self.assertEqual(row["first_highest"], 1200)
        self.assertEqual(row["a_second_price"], 800)
        self.assertEqual(output.issues[0].reason, "multiple_records")

    def test_different_conditions_in_one_group_are_not_mixed(self):
        policy = OUTPUT_CONDITIONS[("pokemon", "box")]
        policy[Condition.UNOPENED] = PriceGroup.FIRST
        try:
            first = self.record("a", "シュリンクあり", 1000)
            other = self.record("b", "未開封", 1200)
            output = prepare_comparison([first, other], ["a", "b"])
            row = output.rows[0]
            self.assertIsNone(row["a_first_price"])
            self.assertIsNone(row["b_first_price"])
            self.assertIsNone(row["first_highest"])
            self.assertEqual(row["first_condition"], "mixed")
            self.assertEqual([i.reason for i in output.issues],
                             ["condition_mismatch", "condition_mismatch"])
        finally:
            del policy[Condition.UNOPENED]

    def test_unavailable_price_stays_blank_with_issue(self):
        failed = self.typed_record("a", "pokemon", "box", "シュリンクあり",
                                   None, FetchStatus.ERROR)
        output = prepare_comparison([failed], ["a"])
        self.assertIsNone(output.rows[0]["a_first_price"])
        self.assertIsNone(output.rows[0]["first_highest"])
        self.assertEqual(output.issues[0].reason, "error")

    def test_conflict_does_not_stop_another_product(self):
        conflicted = [self.record("a", "シュリンクあり", 1000),
                      self.record("a", "シュリンクあり", 1100)]
        healthy = self.typed_record("b", "one_piece", "special_set",
                                   "未開封", 2500, name="another set")
        output = prepare_comparison(conflicted + [healthy], ["a", "b"])
        self.assertEqual(len(output.rows), 2)
        healthy_row = next(row for row in output.rows
                           if row["product_name"] == "another set")
        self.assertEqual(healthy_row["b_first_price"], 2500)
        self.assertEqual(healthy_row["first_highest"], 2500)


if __name__ == "__main__":
    unittest.main()

