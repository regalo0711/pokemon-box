import unittest

from pokemon_box.release_dates import sheets_date_serial, serial_to_iso_date


class ReleaseDateTests(unittest.TestCase):
    def test_sheet_date_is_numeric_and_round_trips(self):
        self.assertEqual(sheets_date_serial("2024-01-01"), 45292)
        self.assertEqual(serial_to_iso_date(45292), "2024-01-01")

    def test_invalid_or_unknown_date_is_not_invented(self):
        for value in ("", "2024-02-30", "2024/01/01", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                sheets_date_serial(value)


if __name__ == "__main__":
    unittest.main()
