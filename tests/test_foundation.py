import unittest
from datetime import datetime, timezone

from pokemon_box.models import PriceRecord
from pokemon_box.normalize import normalize_name
from pokemon_box.pricing import compare_prices
from pokemon_box.safety import validate_batch
from pokemon_box.sheets import SheetsClient


class FoundationTests(unittest.TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.records = [
            PriceRecord("A", "Ｐｏｋéｍｏｎ  BOX", 1000, "https://a.example/1", now),
            PriceRecord("B", "Pokémon BOX", 1200, "https://b.example/1", now),
        ]

    def test_normalization_and_comparison(self):
        self.assertEqual(normalize_name("  Ｐｏｋéｍｏｎ   BOX "), "pokémon box")
        result = compare_prices(self.records)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].spread_yen, 200)
        self.assertEqual(result[0].lowest.store, "A")

    def test_safety_blocks_empty_and_duplicate(self):
        with self.assertRaises(ValueError):
            validate_batch([])
        with self.assertRaises(ValueError):
            validate_batch([self.records[0], self.records[0]])
        validate_batch(self.records)

    def test_sheet_id_rejects_url(self):
        with self.assertRaises(ValueError):
            SheetsClient("https://docs.google.com/spreadsheets/d/abc", "token")


if __name__ == "__main__":
    unittest.main()

