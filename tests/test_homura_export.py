import re
import unittest
from datetime import datetime, timezone

from pokemon_box.homura_export import (HEADER, LEGACY_HEADER, compare_store_columns,
                                      migrate_legacy_rows,
                                      publish_homura, snapshot_rows,
                                      sort_comparison)
from pokemon_box.export import PRICE_FIELDS
from pokemon_box.models import FetchStatus, make_record
from pokemon_box.sheet_schema import (COMPARISON_COLUMNS, MASTER_HEADERS,
                                      column_letter, header_index)


def record(name, condition, price, status=FetchStatus.SUCCESS):
    prefix = "【BOX】" if condition == "シュリンクあり" else "【シュリンク無しBOX】"
    return make_record(shop_id="homura", raw_name=prefix + name,
                       product_name=name, game_type="pokemon", product_type="box",
                       raw_condition=condition, price=price,
                       fetched_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
                       source_url="https://example.com/page=1", status=status)


class FakeSheets:
    def __init__(self):
        self.rows = [HEADER[:]]
        self.master = [MASTER_HEADERS[:]]
        self.settings = [["表示順", "発売日が新しい順"]]
        self.updates = []
        self.number_formats = []

    def metadata(self):
        return {"sheets": [{"properties": {"title": title, "sheetId": n,
                             "gridProperties": {"rowCount": 1000, "columnCount": 30}}}
                           for n, title in enumerate(("BOX価格比較", "商品マスタ"), 1)]}

    def get_values(self, range_a1):
        if "設定・ログ" in range_a1:
            return [row[:] for row in self.settings]
        return [row[:] for row in (self.master if "商品マスタ" in range_a1 else self.rows)]

    def batch_update_values(self, updates):
        self.updates.extend(updates)
        for update in updates:
            sheet, address = update["range"].split("!")
            table = self.master if "商品マスタ" in sheet else self.rows
            start = address.split(":")[0]
            col, row_number = re.fullmatch(r"([A-Z]+)(\d+)", start).groups()
            row_number = int(row_number)
            while len(table) < row_number:
                table.append([])
            row = table[row_number - 1]
            offset = 0
            for letter in col:
                offset = offset * 26 + ord(letter) - 64
            offset -= 1
            values = update["values"][0]
            row += [""] * (offset + len(values) - len(row))
            row[offset:offset + len(values)] = values

    def format_number_columns(self, sheet_id, columns, row_count, date_columns=()):
        self.number_formats.append((sheet_id, columns, row_count))


class HomuraExportTests(unittest.TestCase):
    def test_snapshot_keeps_raw_prices_and_display_title(self):
        snap = snapshot_rows([record("新ＢＯＸ", "シュリンクあり", 12000),
                              record("新ＢＯＸ", "シュリンクなし", 9000)])
        self.assertEqual(len(snap), 1)
        row = next(iter(snap.values()))
        self.assertEqual(row["display_name"], "新ＢＯＸ")
        self.assertEqual(row["normalized_name"], "新box")
        self.assertEqual(row["homura_first_price"], 12000)
        self.assertEqual(row["homura_second_price"], 9000)
        self.assertEqual(row["first_highest"], 12000)

    def test_unlisted_and_missing_price_remain_blank(self):
        row = next(iter(snapshot_rows([record("BOX", "シュリンクあり", None,
                                            FetchStatus.UNAVAILABLE)]).values()))
        self.assertEqual(row["homura_first_price"], "")
        self.assertEqual(row["homura_second_price"], "")
        self.assertEqual(row["homura_first_status"], "unavailable")

    def test_publish_uses_header_locations_and_preserves_display_name(self):
        client = FakeSheets()
        records = [record("BOX", "シュリンクあり", 8000),
                   record("BOX", "シュリンクなし", 6500)]
        self.assertEqual(publish_homura(client, records)["new_products"], 1)
        indexes = header_index(client.rows[0], COMPARISON_COLUMNS)
        client.master[1][0] = "確認済み表示名"
        client.rows[1][indexes["display_name"]] = "一時的な名前"
        client.rows[1][indexes["homura_first_price"]] = 7000
        self.assertEqual(publish_homura(client, records)["new_products"], 0)
        self.assertEqual(client.rows[1][indexes["display_name"]], "確認済み表示名")
        self.assertEqual(client.rows[1][indexes["homura_first_price"]], 8000)
        self.assertEqual(len(client.rows), 2)
        self.assertEqual(len(client.master), 2)
        self.assertEqual(client.master[1][4], "要確認")

    def test_confirmed_master_name_is_used(self):
        client = FakeSheets()
        records = [record("BOX", "シュリンクあり", 8000)]
        publish_homura(client, records)
        client.master[1][0] = "正式名称"
        client.master[1][4] = "確定"
        publish_homura(client, records)
        self.assertEqual(client.rows[1][0], "正式名称")

    def test_release_date_source_alias_and_notes_survive_price_update(self):
        client = FakeSheets()
        records = [record("BOX", "シュリンクあり", 8000)]
        publish_homura(client, records)
        client.master[1][2] = 45292  # 2024-01-01 in Sheets serial dates
        client.master[1][3] = "旧表記"
        client.master[1][5] = "公式ページ確認済み"
        client.master[1][10] = "https://www.pokemon-card.com/products/"
        before = client.master[1][:]
        publish_homura(client, records)
        self.assertEqual(client.master[1], before)

    def test_master_column_reorder_keeps_release_data(self):
        client = FakeSheets()
        records = [record("BOX", "シュリンクあり", 8000)]
        publish_homura(client, records)
        client.master[1][2] = 45292
        client.master[1][10] = "https://www.pokemon-card.com/products/example"
        for row in client.master:
            row[2], row[10] = row[10], row[2]
        before = [row[:] for row in client.master]
        publish_homura(client, records)
        self.assertEqual(client.master, before)

    def test_comparison_uses_exact_condition_across_stores(self):
        headings = HEADER[:]
        row = [""] * len(headings)
        indexes = header_index(headings, COMPARISON_COLUMNS)
        row[indexes["homura_first_price"]] = 8000
        row[indexes["homura_first_status"]] = "success"
        row[indexes["homura_first_raw_condition"]] = "シュリンクあり"
        row[indexes["hokusai_first_price"]] = 10000
        row[indexes["hokusai_first_status"]] = "success"
        row[indexes["hokusai_first_raw_condition"]] = "シュリンクあり"
        self.assertEqual(compare_store_columns(row, headings, "pokemon", "box")
                         ["first_highest"], 10000)
        row[indexes["hokusai_first_raw_condition"]] = "未開封"
        self.assertEqual(compare_store_columns(row, headings, "pokemon", "box")
                         ["first_highest"], 8000)

    def test_migration_preserves_every_populated_raw_field(self):
        old = [""] * len(LEGACY_HEADER)
        snap = next(iter(snapshot_rows([record("新ＢＯＸ", "シュリンクあり", 8000)]).values()))
        old[0:4] = [snap["product_id"], "pokemon", "box", snap["normalized_name"]]
        old[27:39] = [8000, "", "2026-12-06T00:00:00+00:00", "", "success", "unavailable",
                      "https://example.com", "", "【BOX】新ＢＯＸ", "", "シュリンクあり", ""]
        migrated = migrate_legacy_rows([LEGACY_HEADER, old])
        row = dict(zip(COMPARISON_COLUMNS, migrated[1]))
        self.assertEqual(row["display_name"], "新ＢＯＸ")
        self.assertEqual(row["homura_first_price"], 8000)
        self.assertEqual(row["homura_first_source_url"], "https://example.com")
        self.assertEqual(row["product_id"], old[0])

    def test_migration_rejects_unexpected_manual_data(self):
        old = [""] * len(LEGACY_HEADER)
        old[0:4] = ["bad", "pokemon", "box", "box"]
        old[6] = 1000
        with self.assertRaises(ValueError):
            migrate_legacy_rows([LEGACY_HEADER, old])

    def test_column_lookup_survives_reorder_and_rejects_duplicate(self):
        header = HEADER[:]
        header[0], header[6] = header[6], header[0]
        self.assertEqual(header_index(header, COMPARISON_COLUMNS)["display_name"], 6)
        self.assertEqual(column_letter(26), "AA")
        with self.assertRaises(ValueError):
            header_index(["商品名", "商品名"], COMPARISON_COLUMNS)

    def test_empty_and_duplicate_snapshot_blocked(self):
        with self.assertRaises(ValueError):
            snapshot_rows([])
        one = record("BOX", "シュリンクあり", 8000)
        with self.assertRaises(ValueError):
            snapshot_rows([one, one])

    def test_alias_and_official_name_keep_original_id_for_both_conditions(self):
        client = FakeSheets()
        publish_homura(client, [record("旧名", "シュリンクあり", 8000)])
        pid = client.master[1][6]
        client.master[1][3] = "新名"
        client.master[1][11] = "ポケモンカードゲーム 正式名称"
        publish_homura(client, [record("新名", "シュリンクあり", 9000),
                                record("ポケモンカードゲーム 正式名称", "シュリンクなし", 7000)])
        indexes = header_index(client.rows[0], COMPARISON_COLUMNS)
        self.assertEqual(len(client.rows), 2)
        self.assertEqual(len(client.master), 2)
        self.assertEqual(client.rows[1][indexes["product_id"]], pid)
        self.assertEqual(client.rows[1][indexes["homura_first_price"]], 9000)
        self.assertEqual(client.rows[1][indexes["homura_second_price"]], 7000)

    def test_ambiguous_alias_rejected_before_writing(self):
        client = FakeSheets()
        publish_homura(client, [record("BOX-A", "シュリンクあり", 8000),
                                record("BOX-B", "シュリンクあり", 9000)])
        client.master[1][3] = "共通名"
        client.master[2][3] = "共通名"
        client.updates.clear()
        with self.assertRaisesRegex(ValueError, "ambiguous master title"):
            publish_homura(client, [record("共通名", "シュリンクあり", 10000)])
        self.assertEqual(client.updates, [])

    def test_alias_conflict_with_direct_id_is_rejected(self):
        client = FakeSheets()
        publish_homura(client, [record("BOX-A", "シュリンクあり", 8000),
                                record("BOX-B", "シュリンクあり", 9000)])
        client.master[1][3] = "BOX-B"
        client.updates.clear()
        with self.assertRaisesRegex(ValueError, "ambiguous master title"):
            publish_homura(client, [record("BOX-B", "シュリンクあり", 10000)])
        self.assertEqual(client.updates, [])

    def test_new_unconfirmed_product_does_not_replace_existing_row(self):
        client = FakeSheets()
        publish_homura(client, [record("既存", "シュリンクあり", 8000)])
        existing_id = client.master[1][6]
        publish_homura(client, [record("既存", "シュリンクあり", 8000),
                                record("新商品", "シュリンクあり", 9000)])
        cidx = header_index(client.rows[0], COMPARISON_COLUMNS)
        by_id = {row[cidx["product_id"]]: row for row in client.rows[1:]}
        self.assertEqual(len(by_id), 2)
        self.assertEqual(by_id[existing_id][cidx["homura_first_price"]], 8000)
        self.assertEqual(len(client.master), 3)
        self.assertEqual(client.master[2][4], "要確認")

    def test_sort_modes_move_whole_rows_and_keep_unknown_date_last(self):
        client = FakeSheets()
        publish_homura(client, [record("B", "シュリンクあり", 8000),
                                record("A", "シュリンクあり", 9000),
                                record("C", "シュリンクあり", 10000)])
        for row in client.master[1:]:
            if row[client.master[0].index("商品名")] == "A":
                row[client.master[0].index("発売日")] = 45000
            elif row[client.master[0].index("商品名")] == "B":
                row[client.master[0].index("発売日")] = 46000
        cidx = header_index(client.rows[0], COMPARISON_COLUMNS)
        def names():
            return [row[cidx["display_name"]] for row in client.rows[1:]]
        for mode, expected in (("発売日が新しい順", ["B", "A", "C"]),
                               ("発売日が古い順", ["A", "B", "C"]),
                               ("商品名順", ["A", "B", "C"]),
                               ("最高買取価格が高い順", ["C", "A", "B"])):
            client.settings[0][1] = mode
            sort_comparison(client)
            self.assertEqual(names(), expected)
            prices = {row[cidx["display_name"]]: row[cidx["homura_first_price"]]
                      for row in client.rows[1:]}
            self.assertEqual(prices, {"A": 9000, "B": 8000, "C": 10000})

    def test_invalid_date_goes_to_end_without_stopping_sort(self):
        client = FakeSheets()
        publish_homura(client, [record("A", "シュリンクあり", 8000),
                                record("B", "シュリンクあり", 9000)])
        client.master[1][2] = "not a date"
        client.master[2][2] = 45000
        client.settings[0][1] = "発売日が新しい順"
        sort_comparison(client)
        cidx = header_index(client.rows[0], COMPARISON_COLUMNS)
        self.assertEqual(client.rows[1][cidx["display_name"]], "B")

    def test_new_headings_still_aggregate_raw_prices(self):
        client = FakeSheets()
        publish_homura(client, [record("BOX", "シュリンクあり", 8000),
                                record("BOX", "シュリンクなし", 6000)])
        cidx = header_index(client.rows[0], COMPARISON_COLUMNS)
        row = client.rows[1]
        self.assertEqual(row[cidx["first_highest"]], 8000)
        self.assertEqual(row[cidx["second_highest"]], 6000)

    def test_one_failed_condition_does_not_zero_other_price(self):
        client = FakeSheets()
        publish_homura(client, [record("BOX", "シュリンクあり", 8000),
                                record("BOX", "シュリンクなし", 6000)])
        publish_homura(client, [record("BOX", "シュリンクあり", None,
                                       FetchStatus.ERROR),
                                record("BOX", "シュリンクなし", 7000)])
        cidx = header_index(client.rows[0], COMPARISON_COLUMNS)
        row = client.rows[1]
        self.assertEqual(row[cidx["homura_first_price"]], 8000)
        self.assertEqual(row[cidx["homura_first_status"]], "error")
        self.assertEqual(row[cidx["first_highest"]], "")
        self.assertEqual(row[cidx["homura_second_price"]], 7000)
        self.assertEqual(row[cidx["second_highest"]], 7000)

    def test_sort_only_syncs_master_display_and_date_without_price_change(self):
        client = FakeSheets()
        publish_homura(client, [record("BOX", "シュリンクあり", 8000)])
        client.master[1][0] = "短縮表示名"
        client.master[1][2] = 45000
        result = sort_comparison(client)
        cidx = header_index(client.rows[0], COMPARISON_COLUMNS)
        row = client.rows[1]
        self.assertEqual(result["order"], "発売日が新しい順")
        self.assertEqual(result["moved_rows"], 1)
        self.assertEqual(row[cidx["display_name"]], "短縮表示名")
        self.assertEqual(row[cidx["release_date"]], 45000)
        self.assertEqual(row[cidx["homura_first_price"]], 8000)
        self.assertEqual(client.number_formats[-1],
                         (1, [cidx[key] for key in PRICE_FIELDS], 1000))
        self.assertIn(cidx["lounge_second_price"], client.number_formats[-1][1])


if __name__ == "__main__":
    unittest.main()
