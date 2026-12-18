"""設定・ログ in the old and the new (stage 6) layout: GitHub finds its blocks
by heading, reads and writes only them, and refuses an ambiguous layout.

All private values are dummies containing SECRET (no real rate or price)."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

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
        set_cell(client, "R1", "店舗")
        set_cell(client, "S1", "取得ON/OFF")
        self.assert_refused(client, "appears again")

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
        set_cell(client, "P1", "件数急減警告")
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

    def test_a_misplaced_store_order_only_disables_the_order(self):
        client = new_client(master_row("ブラックボルト", "ブラックボルト"))
        set_cell(client, "L1", "メモ")
        located = locate(client)
        self.assertTrue(located.order_problem)
        self.assertFalse(located.is_managed(1, 11))  # L is not GitHub's then
        with self.assertRaises(ValueError):
            read_store_order(client)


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
        new, old = Counting(new_client()), Counting(workbook())
        read_settings(new)
        read_settings(old)
        self.assertEqual((new.calls, old.calls), (3, 3))   # first read of a run
        read_settings(new)
        read_settings(old)
        self.assertEqual((new.calls, old.calls), (5, 5))   # then A1 (A1:J1) + one read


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

    def test_store_order_is_added_in_l_and_read_back(self):
        result_ = add_store_order_setting(self.client, REQUESTED_ORDER)
        self.assertEqual(result_["column"], "L")
        self.assertEqual(cell(self.client, "L1"), "店舗表示順")
        self.assertEqual(read_store_order(self.client)["order"], REQUESTED_ORDER)
        self.assertEqual(private_snapshot(self.client), self.secrets)
        self.assertEqual(cell(self.client, "L13"), "")

    def test_add_settings_writes_only_missing_row1_settings(self):
        out = add_settings(self.client)
        self.assertTrue(out["added"])
        self.assertEqual(out["columns_added"], 0)
        for a1 in out["cells"]:
            self.assertRegex(a1, r"!(O|P|Q|R|S|T)1:(O|P|Q|R|S|T)1$")
        self.assertEqual(cell(self.client, "O1"), "新商品検知")
        self.assertEqual(private_snapshot(self.client), self.secrets)
        again = add_settings(self.client)
        self.assertFalse(again["added"])
        self.assertEqual(again["cells"], [])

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
        sheet["values"][19][2] = "0.85"  # C20: inside the rate table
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
