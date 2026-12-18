"""設定・ログ in the old and the new (stage 6) layout: GitHub finds its blocks
by heading, reads and writes only them, and refuses an ambiguous layout.

All private values are dummies containing SECRET (no real rate or price)."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

from pokemon_box import pipeline
from pokemon_box.backup import BackupError, create_backup, save_backup
from pokemon_box.layout import layout_requests
from pokemon_box.migration import plan
from pokemon_box.official_check import add_settings
from pokemon_box.private_area import check_backup_file
from pokemon_box.restore import RestoreError, plan_restore, restore
from pokemon_box.settings_layout import (NEW, OLD, SettingsLayoutError, check_writes, locate, locate_grid,
                                         read_settings)
from pokemon_box.sheet_logging import (LOG_CAPACITY, append_run_logs, read_layout,
                                       store_settings)
from pokemon_box.sheet_schema import LOG_HEADERS, LOG_SHEET, SETTINGS_HEADERS
from pokemon_box.store_order import (REQUESTED_ORDER, add_store_order_setting,
                                     read_store_order)

from new_layout import (LOG_ROW, SECRET, ReadSpy, convert, new_layout, private_cells,
                        private_snapshot)
from test_multi_shop import master_row, rec, workbook
from test_operational_safety import logs, result, run

T = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
G = LOG_SHEET


def new_client(*masters):
    return new_layout(workbook(*masters))


def cell(client, a1):
    letters = "".join(ch for ch in a1 if ch.isalpha())
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    r = int(a1[len(letters):]) - 1
    row = client.grids[G][r] if r < len(client.grids[G]) else []
    return row[n - 1] if n - 1 < len(row) else ""


def set_cell(client, a1, value):
    letters = "".join(ch for ch in a1 if ch.isalpha())
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    r = int(a1[len(letters):]) - 1
    grid = client.grids[G]
    while len(grid) <= r:
        grid.append([])
    grid[r] += [""] * (n - len(grid[r]))
    grid[r][n - 1] = value


def add_private_formats(client):
    """An input rule on B2 (買取モード) and a colour on the rate table."""
    sid = client.ids[G]
    client.meta[G]["validation"][(1, 1)] = {"condition": {
        "type": "ONE_OF_LIST", "values": [{"userEnteredValue": f"{SECRET}-標準"}]}}
    client.meta[G]["rules"].append({
        "ranges": [{"sheetId": sid, "startRowIndex": 14, "endRowIndex": 35,
                    "startColumnIndex": 0, "endColumnIndex": 11}],
        "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [
            {"userEnteredValue": f'=$B$2="{SECRET}"'}]}, "format": {"backgroundColor": {"red": 1}}}})


class LocateTests(unittest.TestCase):
    def test_old_layout(self):
        located = locate(workbook())
        self.assertEqual(located.kind, OLD)
        self.assertEqual(located.columns, {h: n for n, h in enumerate(SETTINGS_HEADERS)})
        self.assertEqual(located.order_target, 10)  # K

    def test_new_layout(self):
        client = new_client()
        located = locate(client)
        self.assertEqual(located.kind, NEW)
        self.assertEqual(located.columns["店舗"], 5)            # F
        self.assertEqual(located.columns["取得状態"], 10)        # K
        self.assertEqual(located.columns["件数急減閾値"], 32)    # AG
        self.assertEqual(located.columns["備考"], 35)            # AJ
        self.assertEqual(located.log_row, LOG_ROW)
        self.assertEqual(located.order_target, 11)               # L
        self.assertEqual(located.ranges(1104), [
            f"'{G}'!F1:L12", f"'{G}'!AG1:AJ12", f"'{G}'!M1:U1", f"'{G}'!A61:F1104"])
        self.assertEqual(locate_grid(client.grids[G]), located)

    def test_new_layout_reads_touch_no_private_cell(self):
        client = new_client()
        spy = ReadSpy(client)
        rows = read_settings(client)
        located = rows.located
        # Column A from row 58 is read only to find 「実行日時」 (values
        # discarded); every other read cell is A1, a GitHub block or F13:L13.
        search = {(r, 0) for r in range(57, LOG_ROW - 1)}
        probe = {(12, c) for c in range(5, 12)}
        for r, c in spy.cells():
            self.assertTrue(located.is_managed(r, c) or (r, c) == (0, 0) or (r, c) in probe
                            or c == 0 and r >= 57, (r, c))
        self.assertEqual(spy.cells() & set(private_cells()), search)
        self.assertNotIn(SECRET, json.dumps(rows, ensure_ascii=False))
        # Remembered: then A1 and one values:batchGet without the search.
        before = len(spy.ranges)
        again = read_settings(client)
        new_ranges = set(spy.ranges[before:])
        self.assertIn(f"'{G}'!A1:A1", new_ranges)
        self.assertFalse(any(r.startswith(f"'{G}'!A58:") for r in new_ranges))
        self.assertEqual(again, rows)

    def assert_refused(self, client, text=""):
        before = [list(r) for r in client.grids[G]]
        with self.assertRaises(SettingsLayoutError) as caught:
            read_settings(client)
        self.assertIn(text, str(caught.exception))
        with self.assertRaises(ValueError):
            run(client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.assertEqual(client.grids[G], before)  # nothing written

    def test_two_store_tables_are_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "O1", "店舗")
        set_cell(client, "AK1", "取得ON/OFF")
        self.assert_refused(client, "more than once")

    def test_store_table_moved_without_the_marker_is_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "A1", "メモ")
        self.assert_refused(client)

    def test_a_value_in_row_13_is_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "F13", "新店舗")
        self.assert_refused(client, "row 13")

    def test_a_duplicated_detail_heading_is_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "O1", "件数急減警告")
        self.assert_refused(client, "件数急減警告")

    def test_details_shifted_off_ag_aj_are_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        for c, h in zip(("AG", "AH", "AI", "AJ", "AK"), ["", *SETTINGS_HEADERS[6:]]):
            set_cell(client, f"{c}1", h)  # AH1:AK1: publish would write into AK
        self.assert_refused(client, "AG1:AJ1")

    def test_a1_store_on_a_new_layout_sheet_fails_closed_everywhere(self):
        for text in ("店舗", " 店舗 "):
            client = new_client(master_row("ブラックボルト", "ブラックボルト"))
            add_private_formats(client)
            set_cell(client, "A1", text)
            before = [list(r) for r in client.grids[G]]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                with self.assertRaises(Exception) as publish_error:
                    run(client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
                with self.assertRaises(BackupError) as backup_error:
                    create_backup(client, now=T)
                with self.assertRaises(ValueError) as plan_error:
                    plan(client)
            self.assertEqual(client.grids[G], before)
            for text_out in (out.getvalue(), str(publish_error.exception),
                             str(backup_error.exception), str(plan_error.exception)):
                self.assertNotIn(SECRET, text_out)

    def test_a_log_heading_above_row_58_is_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        for c, h in zip("ABCDEF", LOG_HEADERS):
            set_cell(client, f"{c}{LOG_ROW}", "")
        self.assert_refused(client, "実行日時")

    def test_a_misplaced_store_order_is_refused(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "L1", "メモ")
        self.assert_refused(client, "L1")
        with self.assertRaises(ValueError):
            read_store_order(client)


class StrictDetectionTests(unittest.TestCase):
    """Every heading of both layouts is checked: one missing, renamed or
    repeated, or the two layouts mixed, stops everything (no write, no
    backup), and no private value appears in what is reported."""

    def refused(self, client, text="", *, backup=True):
        """``backup=False``: an old-family sheet (店舗 / 取得ON/OFF in A1:B1,
        no new-layout headings) may still be backed up, so that a legacy
        or half-migrated sheet can be restored; its private columns are
        found by the V1 marker and left out (private_area)."""
        before = [list(r) for r in client.grids[G]]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with self.assertRaises(SettingsLayoutError) as caught:
                read_settings(client)
            with self.assertRaises(ValueError):
                run(client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
            if backup:
                with self.assertRaises(BackupError):
                    create_backup(client, now=T)
        self.assertIn(text, str(caught.exception))
        self.assertEqual(client.grids[G], before)  # nothing written
        self.assertNotIn(SECRET, out.getvalue() + str(caught.exception))

    def test_each_new_heading_missing_or_renamed(self):
        cells = {"A1": "当店買取設定", "F1": "店舗", "G1": "取得ON/OFF", "H1": "シュリンクあり件数",
                 "I1": "シュリンクなし件数", "J1": "最終更新日時", "K1": "取得状態",
                 "L1": "店舗表示順", "M1": "表示順", "P1": "新商品検知",
                 "R1": "商品マスタ自動登録", "T1": "自動登録の承認",
                 "AG1": "件数急減閾値", "AH1": "件数急減警告", "AI1": "エラー詳細", "AJ1": "備考",
                 f"A{LOG_ROW}": "実行日時", f"B{LOG_ROW}": "店舗", f"F{LOG_ROW}": "詳細"}
        for a1, heading in cells.items():
            for value in ("", heading + "（旧）"):
                with self.subTest(cell=a1, value=value):
                    client = new_client(master_row("ブラックボルト", "ブラックボルト"))
                    self.assertEqual(cell(client, a1), heading)
                    set_cell(client, a1, value)
                    self.refused(client)

    def test_each_new_heading_repeated(self):
        for a1, heading in (("O1", "店舗"), ("O1", "表示順"), ("Q1", "店舗表示順"),
                            ("S1", "新商品検知"), ("U1", "備考"), ("AK1", "取得状態")):
            with self.subTest(cell=a1, heading=heading):
                client = new_client(master_row("ブラックボルト", "ブラックボルト"))
                set_cell(client, a1, heading)
                if a1 == "AK1":
                    # AK is private: never read, so a copy there is not seen
                    # (and never written either).
                    self.assertEqual(read_settings(client).located.kind, NEW)
                    continue
                self.refused(client, "more than once")

    def test_a_second_log_heading_in_column_a(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "A200", "実行日時")
        self.refused(client, "実行日時")

    def test_each_old_heading_missing_or_renamed(self):
        for n, heading in enumerate(SETTINGS_HEADERS):
            a1 = f"{'ABCDEFGHIJ'[n]}1"
            for value in ("", heading + "（旧）"):
                with self.subTest(cell=a1, value=value):
                    client = workbook(master_row("ブラックボルト", "ブラックボルト"))
                    set_cell(client, a1, value)
                    self.refused(client, backup=n < 2)

    def test_old_k1_is_the_store_order_or_empty(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        self.assertEqual(read_settings(client).located.order_column, None)  # empty: not set up
        add_store_order_setting(client)
        self.assertEqual(read_settings(client).located.order_column, 10)    # K
        for value in ("メモ", "店舗表示順 "[:-1] + "２"):
            with self.subTest(value=value):
                client = workbook(master_row("ブラックボルト", "ブラックボルト"))
                set_cell(client, "K1", value)
                self.refused(client, "K1", backup=False)

    def test_old_store_order_elsewhere_or_repeated(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "N1", "店舗表示順")
        self.refused(client, "K1", backup=False)
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        add_store_order_setting(client)
        set_cell(client, "N1", "店舗表示順")
        self.refused(client, "more than once", backup=False)
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "N1", "取得状態")
        self.refused(client, "more than once", backup=False)

    def test_old_log_heading_missing_or_repeated(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        rows = client.grids[G]
        log = next(n for n, r in enumerate(rows) if r[:6] == LOG_HEADERS)
        rows.append(list(LOG_HEADERS))
        self.refused(client, "run log heading", backup=False)
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.grids[G][log][0] = "日時"
        self.refused(client, "run log heading", backup=False)

    def test_old_sheet_wider_than_u_needs_the_marker_in_v1(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.column_counts[G] = 30
        self.refused(client, "V1")
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.column_counts[G] = 30
        set_cell(client, "W1", "当店買取設定")  # further right: V..W unmarked
        self.refused(client, "V1")
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.column_counts[G] = 30
        set_cell(client, "V1", "当店買取設定")
        set_cell(client, "W1", f"{SECRET}-率")
        spy = ReadSpy(client)
        self.assertEqual(read_settings(client).located.kind, OLD)
        self.assertTrue(all(c <= 21 for _, c in spy.cells()))  # V1 itself, nothing right of it
        self.assertIn((0, 21), spy.cells())

    def test_the_two_layouts_mixed(self):
        # Old store table with the new marker in A1.
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "A1", "当店買取設定")
        self.refused(client, "F1:K1")
        # New sheet with 「店舗」 typed into A1: refused from A1 and F1:K1
        # alone (B1:E1, private, are never read).
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "A1", "店舗")
        spy = ReadSpy(client)
        self.refused(client, "mixed")
        self.assertFalse(spy.cells() & {(0, c) for c in range(1, 5)})
        # New sheet that still carries the old store table in A1:J1.
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        for n, h in enumerate(SETTINGS_HEADERS):
            set_cell(client, f"{'ABCDEFGHIJ'[n]}1", h)
        self.refused(client)


class GuardTests(unittest.TestCase):
    def test_writes_outside_the_blocks_are_refused(self):
        located = locate(new_client())
        for a1 in ("A20", "C3", "F13", "F14:K14", "AH60", "AS1", "L13", "A58:F60", "V1"):
            with self.assertRaises(SettingsLayoutError, msg=a1):
                check_writes(located, [{"range": f"'{G}'!{a1}", "values": [[1]]}])
        for a1 in ("F2", "K12", "L1", "AH5", "M1:N1", "T1:U1", "A62:F70", "A1000"):
            check_writes(located, [{"range": f"'{G}'!{a1}", "values": [[1]]}])

    def test_read_requests_cold_and_warm(self):
        class Counting:
            def __init__(self, inner):
                self.inner, self.calls = inner, 0

            def get_values(self, *a, **k):
                self.calls += 1
                return self.inner.get_values(*a, **k)

            def batch_get_values(self, *a, **k):
                self.calls += 1
                return self.inner.batch_get_values(*a, **k)

            def metadata(self):
                self.calls += 1
                return self.inner.metadata()
        new, old = Counting(new_client()), Counting(workbook())
        read_settings(new)
        read_settings(old)
        # First read of a run: A1+F1:K1, then new: two batch reads; old: the
        # grid width (for the V1 marker rule) and A1:U.
        self.assertEqual((new.calls, old.calls), (3, 3))
        read_settings(new)
        read_settings(old)
        # Then new: A1 + one batch read; old: A1+F1:K1 + A1:U.
        self.assertEqual((new.calls, old.calls), (5, 5))


class NewLayoutRunTests(unittest.TestCase):
    def setUp(self):
        self.client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        self.secrets = private_snapshot(self.client)

    def test_publish_writes_only_the_github_blocks(self):
        spy = ReadSpy(self.client)
        out = run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")
        self.assertIsNone(out["record_error"])
        self.assertEqual(private_snapshot(self.client), self.secrets)
        # Only the column-A search for 「実行日時」 (A58:A60) passes private cells.
        self.assertLessEqual(spy.cells() & set(private_cells()), {(57, 0), (58, 0), (59, 0)})
        self.assertNotIn(SECRET, json.dumps(out, ensure_ascii=False, default=str))
        self.assertEqual(cell(self.client, "F2"), "ホムラ")
        self.assertEqual(cell(self.client, "H2"), 1)                 # シュリンクあり件数
        self.assertEqual(cell(self.client, "K2"), "成功（success）")  # 取得状態
        self.assertEqual(cell(self.client, "A62"), "2026-12-11 09:00")
        self.assertTrue(any(r[2] == "全件取得" for r in logs(self.client)))
        # A..E of rows 1..57 still hold only what the operator put there.
        for r in range(57):
            for c in range(5):
                if (r, c) not in private_cells() and (r, c) != (0, 0):
                    self.assertIn(cell(self.client, f"{'ABCDE'[c]}{r + 1}"), ("", None))

    def test_off_store_is_skipped_and_its_prices_kept(self):
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        set_cell(self.client, "G2", "OFF")
        layout = read_layout(self.client)
        self.assertFalse(store_settings(layout, "ホムラ")["enabled"])
        out = run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 8000))})
        self.assertEqual(out["stores"]["ホムラ"]["state"], "skipped")
        self.assertEqual(private_snapshot(self.client), self.secrets)

    def test_count_drop_alert_goes_to_the_details_block(self):
        set_cell(self.client, "H2", 10)  # previous シュリンクあり count
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.assertIn("【発生中】", str(cell(self.client, "AH2")))
        self.assertEqual(private_snapshot(self.client), self.secrets)

    def test_full_log_trims_inside_a_f_only(self):
        grid = self.client.grids[G]
        stamp = "2026-12-01 09:00"
        for n in range(LOG_CAPACITY):
            r = LOG_ROW + n
            while len(grid) <= r:
                grid.append([])
            grid[r] += [""] * (6 - len(grid[r]))
            grid[r][:6] = [stamp, "ホムラ", "全件取得", "success", n, "x"]
        self.client.row_counts[G] = max(self.client.row_counts[G], len(grid) + 5)
        self.client.requests.clear()
        append_run_logs(self.client, [("全件取得", "success", 1, "new", "ホムラ")], now=T)
        self.assertEqual(private_snapshot(self.client), self.secrets)
        kinds = {next(iter(r)) for r in self.client.requests}
        self.assertFalse(kinds & {"deleteDimension", "insertDimension"})
        rows = [r for r in logs(self.client) if r[0]]
        self.assertEqual(rows[-1][5], "new")
        self.assertLessEqual(len(rows), LOG_CAPACITY)

    def test_store_order_is_read_from_l(self):
        # The stage-6 sheet always has 店舗表示順 in L1 (required): adding it
        # again changes nothing; the operator's numbers in L are used.
        self.assertEqual(add_store_order_setting(self.client, REQUESTED_ORDER),
                         {"added": False, "column": "L"})
        stores = read_layout(self.client)["stores"]
        from pokemon_box.shops import SHOP_BY_ID
        for n, shop_id in enumerate(REQUESTED_ORDER, start=1):
            set_cell(self.client, f"L{stores[SHOP_BY_ID[shop_id].label][0]}", n)
        self.assertEqual(read_store_order(self.client)["order"], REQUESTED_ORDER)
        self.assertEqual(private_snapshot(self.client), self.secrets)
        self.assertEqual(cell(self.client, "L13"), "")

    def test_add_settings_has_nothing_to_add_in_the_new_layout(self):
        # P1 / R1 / T1 are required headings of the new layout: present, so
        # add-official-settings writes nothing (and never into O..U blindly).
        before = [list(r) for r in self.client.grids[G]]
        out = add_settings(self.client)
        self.assertFalse(out["added"])
        self.assertEqual(out["cells"], [])
        self.assertEqual(self.client.grids[G], before)
        self.assertEqual(cell(self.client, "P1"), "新商品検知")

    def test_apply_layout_leaves_the_new_layout_widths(self):
        _, summary = layout_requests(self.client)
        self.assertIn("skipped", summary[G])

    def test_migration_plan_never_inserts_into_the_new_layout(self):
        steps = plan(self.client)
        self.assertEqual((steps["settings_columns"], steps["insert_rows"], steps["new_store_rows"]),
                         (None, 0, []))
        self.assertEqual(steps["log_row"], LOG_ROW)


class NewLayoutBackupTests(unittest.TestCase):
    def setUp(self):
        self.client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        add_private_formats(self.client)
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 9000))})
        self.secrets = private_snapshot(self.client)

    def test_backup_holds_only_the_github_blocks(self):
        spy = ReadSpy(self.client)
        document = create_backup(self.client, now=T)
        text = json.dumps(document, ensure_ascii=False)
        self.assertNotIn(SECRET, text)
        sheet = document["backup"]["sheets"][G]
        self.assertEqual(sheet["managed_ranges"],
                         [[0, 5, 12, 12], [0, 32, 12, 36], [0, 12, 1, 21], [60, 0, None, 6]])
        self.assertEqual(sheet["values"][1][5], "ホムラ")
        self.assertEqual(sheet["values"][LOG_ROW - 1][:6], LOG_HEADERS)
        self.assertEqual(sheet["data_validation"], {})
        self.assertEqual(sheet["conditional_formats"], [])
        self.assertFalse({(r, c) for r, c in spy.cells() if c < 44} & set(private_cells()))
        with tempfile.TemporaryDirectory() as tmp:
            path = save_backup(document, Path(tmp) / "b.json")
            self.assertEqual(check_backup_file(path), [])
            self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))

    def test_check_backup_file_flags_a_private_cell(self):
        document = create_backup(self.client, now=T)
        sheet = document["backup"]["sheets"][G]
        sheet["values"][19] = (sheet["values"][19] + [""] * 6)[:6]
        sheet["values"][19][2] = "0.777"  # C20: inside the rate table (dummy)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(check_backup_file(path))
            sheet["values"][19][2] = ""
            sheet["managed_ranges"][0] = [0, 0, 57, 12]  # a block over the private settings
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(any("overlaps" in p for p in check_backup_file(path)))

    def test_restore_puts_back_only_the_github_blocks(self):
        document = create_backup(self.client, now=T)
        run(self.client, {"homura": result(rec("homura", "ブラックボルト", "シュリンクあり", 7000))},
            now=datetime(2026, 12, 12, tzinfo=timezone.utc))
        # The operator changes a private rate after the backup: restore keeps it.
        set_cell(self.client, "C20", f"{SECRET}-changed")
        secrets = private_snapshot(self.client)
        steps = plan_restore(self.client, document)
        self.assertTrue(steps["changes"])
        self.assertFalse(any(SECRET in json.dumps(c, ensure_ascii=False) for c in steps["changes"]))
        with self.assertRaises(RestoreError):
            restore(self.client, document)
        restore(self.client, document, discard_changes=True)
        self.assertEqual(private_snapshot(self.client), secrets)
        self.assertEqual(self.client.meta[G]["validation"].get((1, 1))["condition"]["type"], "ONE_OF_LIST")
        self.assertEqual(len(self.client.meta[G]["rules"]), 1)
        self.assertEqual(read_layout(self.client)["stores"]["ホムラ"][1][7], 1)
        kinds = {next(iter(r)) for r in self.client.requests}
        self.assertFalse(kinds & {"deleteDimension", "insertDimension"})

    def test_restore_is_refused_when_the_log_moved(self):
        document = create_backup(self.client, now=T)
        grid = self.client.grids[G]
        grid.insert(LOG_ROW - 1, [])  # the log heading moves to row 62
        with self.assertRaises(RestoreError):
            plan_restore(self.client, document)


class ReviewFindingTests(unittest.TestCase):
    """Independent review (担当F) of dev7/layout."""

    def test_old_backup_wider_than_u_without_marker_is_flagged(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        document = create_backup(client, now=T)
        sheet = document["backup"]["sheets"][G]
        sheet["column_count"] = 30  # as if V.. existed without 当店買取設定
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(any("marker" in p for p in check_backup_file(path)))
        client.column_counts[G] = 30
        with self.assertRaises(BackupError):
            create_backup(client, now=T)

    def test_restore_refuses_a_backup_with_a_cell_outside_the_blocks(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        document = create_backup(client, now=T)
        body = document["backup"]
        body["sheets"][G]["formulas"]["19,2"] = "=1"  # C20: the rate table
        import hashlib
        text = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        document["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        secrets = private_snapshot(client)
        with self.assertRaises(RestoreError):
            restore(client, document, discard_changes=True)
        self.assertEqual(private_snapshot(client), secrets)

    def test_restore_keeps_the_operator_frozen_panes_and_rule_order(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        add_private_formats(client)
        sid = client.ids[G]
        github_rule = {"ranges": [{"sheetId": sid, "startRowIndex": 1, "endRowIndex": 12,
                                   "startColumnIndex": 10, "endColumnIndex": 11}],
                       "booleanRule": {"condition": {"type": "TEXT_CONTAINS", "values": [
                           {"userEnteredValue": "エラー"}]}, "format": {"backgroundColor": {"red": 1}}}}
        client.meta[G]["rules"].append(github_rule)
        document = create_backup(client, now=T)
        self.assertEqual(document["backup"]["sheets"][G]["conditional_formats"], [github_rule])
        client.meta[G]["rules"].remove(github_rule)
        client.meta[G]["frozen"] = (3, 2)
        operator_rules = [dict(r) for r in client.meta[G]["rules"]]
        restore(client, document, discard_changes=True)
        self.assertEqual(client.meta[G]["frozen"], (3, 2))
        self.assertEqual(client.meta[G]["rules"], operator_rules + [github_rule])

    def test_old_layout_switched_mid_process_is_located_again(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        self.assertEqual(read_settings(client).located.kind, OLD)
        new_layout(client)
        spy = ReadSpy(client)
        self.assertEqual(read_settings(client).located.kind, NEW)
        # Only A1:J1 is checked before the switch is noticed: never A2:U.
        self.assertFalse([r for r in spy.ranges if r.endswith(":U1104")])
        self.assertFalse({(r, c) for r, c in spy.cells() if 1 <= r < 57 and c < 5})

    def test_sort_setting_is_read_from_f1_u1(self):
        from pokemon_box.export import SORT_SETTING_RANGE
        self.assertEqual(SORT_SETTING_RANGE, f"'{G}'!F1:U1")
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        located = locate(client)
        self.assertTrue(all(located.is_managed(0, c) for c in range(5, 21)))


class NewLayoutRehearsalTests(unittest.TestCase):
    def test_dry_run_on_the_new_layout_never_writes_or_reports_private_cells(self):
        from collectors.common import CollectionResult
        from pokemon_box.dry_run import rehearse
        from test_multi_shop import T1
        live = new_client(master_row("ブラックボルト", "ブラックボルト"))
        before = live.snapshot()

        class Replay:
            def collect_with_report(self):
                return CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19500)],
                                        {"シュリンクあり": 1, "シュリンクなし": 0}, T1, {})
        report = rehearse(live, enable=(), factory=lambda shop: Replay())
        self.assertEqual(live.snapshot(), before)
        self.assertNotIn(SECRET, json.dumps(report, ensure_ascii=False, default=str))
        self.assertTrue(report["after_migration"]["run_log_kept"])
        self.assertEqual(report["restore"]["differences_after_restore"], [])
        self.assertEqual(report["restore"]["delete_rows"][G], [])


class OldLayoutBackupTests(unittest.TestCase):
    def test_old_layout_backup_is_unchanged_in_shape(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        sheet = create_backup(client, now=T)["backup"]["sheets"][G]
        self.assertNotIn("managed_ranges", sheet)
        self.assertEqual(sheet["values"][0][:len(SETTINGS_HEADERS)], SETTINGS_HEADERS)

    def test_converter_keeps_every_store(self):
        old = workbook().grids[G]
        grid = convert(old)
        self.assertEqual([r[5] for r in grid[1:8]], [r[0] for r in old[1:8]])


if __name__ == "__main__":
    unittest.main()


class ActionsOutputTests(unittest.TestCase):
    """What a job on the new layout leaves behind: the Actions log (stdout
    and stderr), GITHUB_STEP_SUMMARY, the collected-data artifact (CSV/JSON),
    the exception it exits with.  No private value may be in any of them,
    in a normal run and in a failing one."""

    def job(self, fail=lambda *a: False, book=None):
        from test_audit_paths import Job
        from test_category_sheets import workbook as category_workbook
        job = Job(fail, book=book or new_layout(category_workbook()))
        real_run_all = pipeline.run_all
        from test_audit_paths import Collector, box_result, category_result

        def run_all(client, **kwargs):
            return real_run_all(
                client, factory=lambda shop: Collector(box_result(shop.shop_id)),
                category_factory=lambda shop_id, box: (Collector(category_result())
                                                       if shop_id == "homura" else None),
                **kwargs)
        from test_audit_paths import CONFIG, OFFICIAL
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "collected-data"
            summary = Path(tmp) / "summary.md"
            argv = ["pipeline", "--mode", "publish", "--raw-dir", str(raw),
                    "--categories", "pokemon_sets,one_piece_box", *job.flags]
            env = {"SPREADSHEET_ID": OFFICIAL, "ACCESS_TOKEN": "token",
                   "GITHUB_STEP_SUMMARY": str(summary), "HISTORY_SPREADSHEETS": CONFIG,
                   "GITHUB_RUN_ID": job.run_id, "GITHUB_RUN_ATTEMPT": job.attempt}
            out = io.StringIO()
            raised = None
            with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
                    mock.patch("pokemon_box.sheets.SheetsClient",
                               lambda sid, token: job.client if sid == OFFICIAL
                               else job.histories[sid]), \
                    mock.patch.object(pipeline, "run_all", run_all), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    pipeline.main()
                except Exception as exc:
                    raised = exc
            files = {str(p.relative_to(tmp)): p.read_text(encoding="utf-8", errors="replace")
                     for p in Path(tmp).rglob("*") if p.is_file()}
        return job, out.getvalue(), files, raised

    def assert_clean(self, job, log, files, raised):
        self.assertNotIn(SECRET, log)
        for name, text in files.items():
            self.assertNotIn(SECRET, text, name)
        self.assertNotIn(SECRET, str(raised or ""))
        # The private cells themselves are untouched.
        self.assertEqual(private_snapshot(job.book), {
            k: v for k, v in private_cells().items()})

    def test_a_normal_run(self):
        job, log, files, raised = self.job()
        self.assertIsNone(raised)
        self.assertTrue(any(name.endswith(".csv") for name in files))   # the artifact exists
        self.assertTrue(any(name.endswith("summary.md") for name in files))
        self.assertTrue(job.histories)
        self.assert_clean(job, log, files, raised)

    def test_a_run_whose_writes_fail(self):
        from test_audit_paths import writes_to
        job, log, files, raised = self.job(writes_to(G))
        self.assertIn("::", log)  # warnings / errors were reported
        self.assert_clean(job, log, files, raised)

    def test_a_run_stopped_by_the_layout_check(self):
        from test_category_sheets import workbook as category_workbook
        book = new_layout(category_workbook())
        set_cell(book, "A1", "店舗")  # the two layouts mixed
        before = [list(r) for r in book.grids[G]]
        job, log, files, raised = self.job(book=book)
        self.assertIsInstance(raised, SettingsLayoutError)
        self.assertEqual(book.grids[G], before)  # nothing written
        self.assertNotIn(SECRET, log + str(raised))
        for name, text in files.items():
            self.assertNotIn(SECRET, text, name)
