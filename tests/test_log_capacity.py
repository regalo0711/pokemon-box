"""Run-log capacity stays 984 rows below its heading wherever the heading is
(the operator moves it down in 設定・ログ by inserting cells in A:U only)."""
import re
import unittest
from datetime import datetime, timezone

from collectors.common import CollectionResult
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_logging import (LAST_ROW, LOG_CAPACITY, TRIM_ROOM, _log_header_row,
                                       append_run_logs, log_capacity, read_layout,
                                       store_settings, write_run_records)
from pokemon_box.sheet_schema import LOG_SHEET

from test_multi_shop import FakeCollector, master_row, rec, workbook

T = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)


class Recording(MemorySheets):
    """MemorySheets that remembers every range read."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reads, self.metadata_reads = [], 0

    def get_values(self, range_a1, render="UNFORMATTED_VALUE"):
        self.reads.append(range_a1)
        return super().get_values(range_a1, render)

    def metadata(self):
        self.metadata_reads += 1
        return super().metadata()


def moved_workbook(header_row: int, *masters) -> MemorySheets:
    """The test workbook with the run-log heading moved down to ``header_row``
    (blank rows inserted between the store rows and the heading)."""
    base = workbook(*masters)
    client = Recording({name: rows for name, rows in base.grids.items()})
    grid = client.grids[LOG_SHEET]
    now = _log_header_row(grid)
    grid[now - 1:now - 1] = [[] for _ in range(header_row - now)]
    assert _log_header_row(grid) == header_row
    return client


def logs(client):
    rows = client.grids[LOG_SHEET]
    return [r[:6] for r in rows[_log_header_row(rows):] if any(v not in ("", None) for v in r)]


class LogCapacityTests(unittest.TestCase):
    def test_capacity_is_984_for_any_heading_up_to_row_120(self):
        self.assertEqual(LOG_CAPACITY, 984)
        for row in (3, 16, 61, 120):
            self.assertEqual(log_capacity(row), 984, row)
        self.assertGreaterEqual(LAST_ROW, 120 + 984)
        # Lower than that: never past the rows every reader reads.
        self.assertEqual(log_capacity(LAST_ROW - 10), 10)

    def full_log_trim(self, header_row):
        client = moved_workbook(header_row)
        client.row_counts[LOG_SHEET] = header_row + 984
        for n in range(984):
            client.grids[LOG_SHEET].append(["t", "店", "k", "info", n, f"old{n}"])
        append_run_logs(client, [("k", "info", 0, f"new{n}", "店") for n in range(3)], now=T)
        kept = logs(client)
        self.assertEqual(len(kept), 984 - TRIM_ROOM)
        self.assertEqual([r[5] for r in kept[-3:]], ["new0", "new1", "new2"])
        self.assertEqual(kept[0][5], f"old{TRIM_ROOM + 3}")
        # Nothing written below the 984 rows under the heading.
        self.assertLessEqual(len(client.grids[LOG_SHEET]), header_row + 984)
        self.assertEqual(_log_header_row(client.grids[LOG_SHEET]), header_row)
        return client

    def test_heading_at_16_keeps_984_rows(self):
        self.full_log_trim(16)

    def test_heading_at_61_keeps_984_rows(self):
        self.full_log_trim(61)

    def test_appends_below_the_moved_heading_before_it_is_full(self):
        client = moved_workbook(61)
        for n in range(500):
            client.grids[LOG_SHEET].append(["t", "店", "k", "info", n, f"old{n}"])
        append_run_logs(client, [("k", "info", 0, "new", "店")], now=T)
        self.assertEqual(len(logs(client)), 501)
        self.assertEqual(client.grids[LOG_SHEET][61 + 500][5], "new")

    def test_store_rows_and_settings_are_read_with_the_heading_at_61(self):
        client = moved_workbook(61, master_row("ブラックボルト", "ブラックボルト"))
        layout = read_layout(client)
        self.assertEqual(layout["log_row"], 61)
        self.assertTrue(store_settings(layout, "ホムラ")["enabled"])
        self.assertEqual(layout["ignored_rows"], [])  # the blank rows are ignored

    def test_publish_run_with_the_heading_at_61_reads_only_up_to_column_u(self):
        client = moved_workbook(61, master_row("ブラックボルト", "ブラックボルト"))
        result = CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19000, at=T)],
                                  {"シュリンクあり": 1, "シュリンクなし": 0}, T, {})
        out = run_all(client, only=("homura",), factory=lambda shop: FakeCollector(result),
                      now=lambda: T)
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")
        self.assertTrue(any(r[1:3] == ["ホムラ", "全件取得"] for r in logs(client)))
        for read in client.reads:
            if read.startswith(f"'{LOG_SHEET}'!"):
                last_column = re.search(r":([A-Z]+)\d*$", read)
                self.assertTrue(last_column is None or last_column.group(1) <= "U"
                                and len(last_column.group(1)) == 1, read)

    def test_a_too_small_grid_gets_rows_appended_once_then_the_write_succeeds(self):
        client = moved_workbook(61)
        client.strict_rows = True  # like Sheets: no value past the grid
        client.row_counts[LOG_SHEET] = 1000
        for n in range(1000 - 61):  # the old grid is full
            client.grids[LOG_SHEET].append(["t", "店", "k", "info", n, f"old{n}"])
        settings = store_settings(read_layout(client), "ホムラ")
        before = client.metadata_reads
        error = write_run_records(client, [(settings, {}, None, "skipped", {})],
                                  [("k", "info", 0, f"new{n}", "店") for n in range(10)], now=T)
        self.assertIsNone(error)
        self.assertEqual(client.row_counts[LOG_SHEET], 61 + 984)  # the whole capacity
        self.assertEqual(client.metadata_reads - before, 1)  # only after the failed write
        self.assertEqual(len(logs(client)), 949)
        # Next run: the grid is big enough, so no extra read at all.
        before = client.metadata_reads
        append_run_logs(client, [("k", "info", 0, "later", "店")], now=T)
        self.assertEqual(client.metadata_reads, before)
        self.assertEqual(logs(client)[-1][5], "later")

    def test_other_write_errors_are_not_hidden(self):
        client = moved_workbook(16)
        client.fail_after_batches = 0
        with self.assertRaises(RuntimeError):
            append_run_logs(client, [("k", "info", 0, "x", "店")], now=T)


if __name__ == "__main__":
    unittest.main()
