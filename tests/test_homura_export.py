import unittest
from datetime import datetime, timezone

from pokemon_box.homura_export import HEADER, LEGACY_HEADER, publish_homura, snapshot_rows
from pokemon_box.models import FetchStatus, make_record


def record(name, condition, price, status=FetchStatus.SUCCESS):
    return make_record(shop_id="homura", raw_name="【BOX】" + name,
                       product_name=name, game_type="pokemon", product_type="box",
                       raw_condition=condition, price=price,
                       fetched_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
                       source_url="https://example.com/page=1", status=status)


class FakeSheets:
    def __init__(self):
        self.rows = [LEGACY_HEADER[:]]
        self.columns = 26
        self.updates = []

    def metadata(self):
        return {"sheets": [{"properties": {"title": "BOX価格比較", "sheetId": 1,
                             "gridProperties": {"rowCount": 1000,
                                                "columnCount": self.columns}}}]}

    def resize_columns(self, sheet_id, count):
        self.columns = count

    def get_values(self, range_a1):
        return [row[:] for row in self.rows]

    def update_values(self, range_a1, values):
        self.rows[0] = values[0][:]

    def batch_update_values(self, updates):
        self.updates.extend(updates)
        for update in updates:
            address = update["range"].split("!")[1]
            start, end = address.split(":")
            row_number = int("".join(c for c in start if c.isdigit()))
            while len(self.rows) < row_number:
                self.rows.append([])
            row = self.rows[row_number - 1]
            row += [""] * (len(HEADER) - len(row))
            offset = 0 if start.startswith("A") and not start.startswith("AB") else 27
            row[offset:offset + len(update["values"][0])] = update["values"][0]


class HomuraExportTests(unittest.TestCase):
    def test_all_records_map_to_one_product_without_price_calculation(self):
        snapshot = snapshot_rows([record("新BOX", "シュリンクあり", 12000),
                                  record("新BOX", "シュリンクなし", 9000)])
        self.assertEqual(len(snapshot), 1)
        identity, raw = next(iter(snapshot.values()))
        self.assertEqual(identity[1:], ["pokemon", "box", "新box"])
        self.assertEqual(raw[:2], [12000, 9000])
        self.assertEqual(raw[4:6], ["success", "success"])

    def test_unlisted_and_missing_price_remain_blank(self):
        snapshot = snapshot_rows([record("BOX", "シュリンクあり", None,
                                         FetchStatus.UNAVAILABLE)])
        raw = next(iter(snapshot.values()))[1]
        self.assertEqual(raw[:2], ["", ""])
        self.assertEqual(raw[4:6], ["unavailable", "unavailable"])

    def test_publish_is_idempotent_and_preserves_manual_columns(self):
        client = FakeSheets()
        records = [record("BOX", "シュリンクあり", 8000),
                   record("BOX", "シュリンクなし", 6500)]
        self.assertEqual(publish_homura(client, records)["new_products"], 1)
        client.rows[1][6] = 7000  # manual_first in G
        self.assertEqual(publish_homura(client, records)["new_products"], 0)
        self.assertEqual(client.rows[1][6], 7000)
        self.assertEqual(len(client.rows), 2)
        self.assertTrue(all("!G" not in update["range"] for update in client.updates))

    def test_migration_refuses_existing_old_schema_data(self):
        client = FakeSheets()
        client.rows.append(["already used"])
        with self.assertRaisesRegex(ValueError, "unmigrated"):
            publish_homura(client, [record("BOX", "シュリンクあり", 8000)])

    def test_empty_and_duplicate_snapshot_blocked(self):
        with self.assertRaises(ValueError):
            snapshot_rows([])
        one = record("BOX", "シュリンクあり", 8000)
        with self.assertRaises(ValueError):
            snapshot_rows([one, one])


if __name__ == "__main__":
    unittest.main()
