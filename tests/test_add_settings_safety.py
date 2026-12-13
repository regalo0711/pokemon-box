"""add-official-settings is safe to run any number of times (production run
#61, 2026-12-13: appending N..T copied M1's 表示順 dropdown into N1:T1 and the
check stopped the run after the write)."""
import os
import tempfile
import unittest
from pathlib import Path

from pokemon_box import official_check as oc
from pokemon_box.backup import BackupError, create_backup
from pokemon_box.pipeline import (add_official_settings_from_backup, save_pre_migration_backup,
                                  settings_change_problems)
from pokemon_box.restore import restore

from test_api_calls import scenario

LOG = "設定・ログ"
SORT_RULE = {"condition": {"type": "ONE_OF_LIST", "values": [
    {"userEnteredValue": v} for v in ("発売日が新しい順", "発売日が古い順", "商品名順",
                                      "最高買取価格が高い順")]},
    "showCustomUi": True, "strict": True}
OTHER_RULE = {"condition": {"type": "BOOLEAN"}, "strict": True}


def production_like():
    """設定・ログ as in production before #61: 13 columns (A..M), 表示順 in L1
    with its dropdown in M1, one unrelated rule on B2."""
    client = scenario()
    client.column_counts[LOG] = 13
    client.meta[LOG]["validation"][(0, 12)] = dict(SORT_RULE)
    client.meta[LOG]["validation"][(1, 1)] = dict(OTHER_RULE)
    return client


def run_mode(client):
    with tempfile.TemporaryDirectory() as tmp:
        path = save_pre_migration_backup(client, Path(tmp))
        backup = create_backup(client)
        return add_official_settings_from_backup(client, path), backup


def row1(client):
    return client.grids[LOG][0]


def rules(client):
    return client.meta[LOG]["validation"]


def set_switches(client, detect, register, approval):
    row = row1(client)
    row[row.index(oc.DETECT_HEADER) + 1] = detect
    row[row.index(oc.REGISTER_HEADER) + 1] = register
    row[row.index(oc.APPROVAL_HEADER) + 1] = approval


class AddSettingsSafetyTest(unittest.TestCase):
    def test_the_fake_sheet_copies_the_last_columns_rule_like_google_sheets(self):
        client = production_like()
        client.batch_update([{"appendDimension": {"sheetId": client.ids[LOG],
                                                  "dimension": "COLUMNS", "length": 7}}])
        self.assertEqual({c for (r, c) in rules(client) if r == 0}, set(range(12, 20)))

    def test_first_run_adds_settings_and_leaves_no_copied_dropdown(self):
        client = production_like()
        result, _ = run_mode(client)
        self.assertTrue(result["added"])
        self.assertEqual(result["columns_added"], 7)
        self.assertEqual(result["validation_cleared"], ["N1", "O1", "P1", "Q1", "R1", "S1", "T1"])
        self.assertEqual((row1(client) + [""] * 20)[13:20],
                         ["", oc.DETECT_HEADER, "OFF", oc.REGISTER_HEADER, "OFF",
                          oc.APPROVAL_HEADER, ""])
        self.assertEqual(result["written"]["0,18"], oc.APPROVAL_HEADER)
        self.assertEqual(result["written"]["0,19"], "")
        self.assertEqual(rules(client), {(0, 12): SORT_RULE, (1, 1): OTHER_RULE})

    def test_rerun_on_complete_settings_keeps_on_and_approval_and_writes_nothing(self):
        client = production_like()
        run_mode(client)
        set_switches(client, "ON", "ON", "PEB-01")
        writes = len(client.writes)
        result, _ = run_mode(client)
        self.assertFalse(result["added"])
        self.assertEqual(result["reason"], "already present")
        self.assertEqual(len(client.writes), writes)
        sw = oc.switches(row1(client))
        self.assertEqual((sw.detect, sw.register, sw.approved), (True, True, ["PEB-01"]))

    def test_rerun_repairs_the_production_state_of_run_61(self):
        """Settings ON/ON/PEB-01 with M1's dropdown copied into N1:T1 (now)."""
        client = production_like()
        client.column_counts[LOG] = 20
        row1(client)[13:20] = ["", oc.DETECT_HEADER, "ON", oc.REGISTER_HEADER, "ON",
                               oc.APPROVAL_HEADER, "PEB-01"]
        for c in range(13, 20):
            rules(client)[(0, c)] = dict(SORT_RULE)
        result, _ = run_mode(client)
        self.assertFalse(result["added"])
        self.assertEqual(result["validation_cleared"], ["N1", "O1", "P1", "Q1", "R1", "S1", "T1"])
        self.assertEqual(rules(client), {(0, 12): SORT_RULE, (1, 1): OTHER_RULE})
        sw = oc.switches(row1(client))
        self.assertEqual((sw.detect, sw.register, sw.approved), (True, True, ["PEB-01"]))

    def test_only_missing_settings_are_added_and_existing_values_kept(self):
        client = production_like()
        client.column_counts[LOG] = 20
        row1(client)[13:16] = ["", oc.DETECT_HEADER, "ON"]
        result, _ = run_mode(client)
        self.assertEqual(result["settings_added"], [oc.REGISTER_HEADER, oc.APPROVAL_HEADER])
        self.assertEqual(result["kept"], [oc.DETECT_HEADER])
        sw = oc.switches(row1(client))
        self.assertEqual((sw.detect, sw.register, sw.approved), (True, False, []))

    def test_an_occupied_cell_for_a_missing_setting_stops_before_any_write(self):
        client = production_like()
        client.column_counts[LOG] = 20
        row1(client)[13:17] = ["", oc.DETECT_HEADER, "ON", "メモ"]
        writes = len(client.writes)
        with self.assertRaises(ValueError):
            run_mode(client)
        self.assertEqual(len(client.writes), writes)

    def test_a_different_rule_in_the_settings_area_is_not_touched(self):
        client = production_like()
        client.column_counts[LOG] = 20
        row1(client)[13:20] = ["", oc.DETECT_HEADER, "ON", oc.REGISTER_HEADER, "ON",
                               oc.APPROVAL_HEADER, "PEB-01"]
        rules(client)[(0, 15)] = {"condition": {"type": "ONE_OF_LIST", "values": [
            {"userEnteredValue": "ON"}, {"userEnteredValue": "OFF"}]}, "strict": True}
        result, _ = run_mode(client)
        self.assertEqual(result["validation_cleared"], [])
        self.assertIn((0, 15), rules(client))

    def test_unreported_changes_are_named_by_cell(self):
        client = production_like()
        before = create_backup(client)["backup"]
        client.grids[LOG][4][2] = "999"
        rules(client)[(0, 13)] = dict(SORT_RULE)
        after = create_backup(client)["backup"]
        problems = settings_change_problems(before, after, {"cells": [], "columns_added": 0})
        self.assertTrue(any(p.startswith("設定・ログ!C5 値") for p in problems), problems)
        self.assertIn("設定・ログ!N1 入力規則", problems)
        # a rule the step did not report as removed is still a problem
        problems = settings_change_problems(after, before, {"cells": [], "columns_added": 0})
        self.assertIn("設定・ログ!N1 入力規則", problems)

    def test_a_change_after_the_backup_stops_the_run_without_writing(self):
        client = production_like()
        with tempfile.TemporaryDirectory() as tmp:
            path = save_pre_migration_backup(client, Path(tmp))
            client.grids[LOG][1][9] = "定期実行が書いた"  # e.g. another run in between
            writes = len(client.writes)
            with self.assertRaises(BackupError):
                add_official_settings_from_backup(client, path)
            self.assertEqual(len(client.writes), writes)

    def test_runs_never_overlap_in_the_workflow(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / ".github/workflows/sheets-test.yml").read_text(encoding="utf-8")
        self.assertIn("concurrency:\n  group: pokemon-box-official-sheet\n  cancel-in-progress: false",
                      text)

    def test_the_backup_taken_before_restores_the_13_column_sheet_exactly(self):
        client = production_like()
        _, backup = run_mode(client)
        set_switches(client, "ON", "ON", "PEB-01")
        restore(client, backup, discard_changes=True)
        self.assertEqual(client.column_counts[LOG], 13)
        self.assertEqual(rules(client), {(0, 12): SORT_RULE, (1, 1): OTHER_RULE})
        self.assertEqual(create_backup(client)["backup"]["sheets"], backup["backup"]["sheets"])


class AddSettingsAuditCasesTest(unittest.TestCase):
    """Cases from the independent audit (担当C)."""

    def test_copies_on_other_rows_of_column_m_are_removed_too(self):
        client = production_like()
        rules(client)[(4, 12)] = dict(OTHER_RULE)  # M5
        result, _ = run_mode(client)
        self.assertIn("N5", result["validation_cleared"])
        self.assertIn("T5", result["validation_cleared"])
        self.assertEqual(rules(client), {(0, 12): SORT_RULE, (1, 1): OTHER_RULE,
                                         (4, 12): OTHER_RULE})

    def test_only_the_approval_missing_on_a_narrow_sheet(self):
        client = production_like()
        client.column_counts[LOG] = 18
        row1(client)[13:18] = ["", oc.DETECT_HEADER, "ON", oc.REGISTER_HEADER, "ON"]
        result, _ = run_mode(client)
        self.assertEqual(result["settings_added"], [oc.APPROVAL_HEADER])
        self.assertEqual(result["columns_added"], 2)
        self.assertEqual(client.column_counts[LOG], 20)
        sw = oc.switches(row1(client))
        self.assertEqual((sw.detect, sw.register, sw.approved), (True, True, []))
        self.assertNotIn((0, 18), rules(client))
        self.assertNotIn((0, 19), rules(client))

    def test_without_the_sort_heading_appended_columns_are_still_cleaned(self):
        client = production_like()
        row1(client)[11] = ""  # no 表示順 heading
        result, _ = run_mode(client)
        self.assertTrue(result["added"])
        self.assertEqual({c for (r, c) in rules(client) if r == 0}, {12})

    def test_a_written_cell_changed_by_someone_else_is_reported(self):
        client = production_like()
        before = create_backup(client)["backup"]
        result = oc.add_settings(client)
        row1(client)[19] = "XYZ"  # T1 edited between the write and the check
        after = create_backup(client)["backup"]
        problems = settings_change_problems(before, after, result)
        self.assertTrue(any(p.startswith("設定・ログ!T1 値") for p in problems), problems)
        row1(client)[19] = ""
        self.assertEqual(settings_change_problems(before, create_backup(client)["backup"],
                                                  result), [])


class PublishNeverAddsSettingsTest(unittest.TestCase):
    def test_publish_all_does_not_call_add_settings(self):
        from unittest import mock
        from test_official_check import publish
        client = production_like()
        run_mode(client)
        set_switches(client, "ON", "ON", "PEB-01")
        with mock.patch.object(oc, "add_settings", side_effect=AssertionError("called")):
            publish(client)
        sw = oc.switches(row1(client))
        self.assertEqual((sw.detect, sw.register, sw.approved), (True, True, ["PEB-01"]))
        self.assertEqual(rules(client), {(0, 12): SORT_RULE, (1, 1): OTHER_RULE})


if __name__ == "__main__":
    unittest.main()
