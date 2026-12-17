"""Backup before migration, restore after a (failed) migration, re-migration,
failure colouring without a previous price, and per-condition count drops."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from collectors.common import CollectionResult
from pokemon_box.backup import BackupError, create_backup, load_backup, save_backup, verify_backup
from pokemon_box.export import ShopRun, publish_prices
from pokemon_box.migration import migrate, plan
from pokemon_box.models import FetchStatus
from pokemon_box.pipeline import migrate_with_backup, run_all
from pokemon_box.restore import RestoreError, compare, plan_restore, restore
from pokemon_box.sheet_schema import COMPARISON_SHEET, LOG_SHEET, MASTER_SHEET

from test_multi_shop import T1, cells, legacy_workbook, rec

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
CONDITION_STATUS_FORMULA = {"type": "CUSTOM_FORMULA",
                            "values": [{"userEnteredValue": '=$Q2="stale"'}]}


def decorated_legacy():
    """Legacy workbook with the structure a real sheet carries."""
    client = legacy_workbook()
    cid, lid = client.ids[COMPARISON_SHEET], client.ids[LOG_SHEET]
    client.meta[COMPARISON_SHEET]["hidden_columns"] = set(range(10, 28))
    client.meta[COMPARISON_SHEET]["frozen"] = (1, 1)
    client.meta[COMPARISON_SHEET]["rules"] = [{
        "ranges": [{"sheetId": cid, "startRowIndex": 1, "endRowIndex": 1000,
                    "startColumnIndex": 7, "endColumnIndex": 8}],
        "booleanRule": {"condition": CONDITION_STATUS_FORMULA,
                        "format": {"backgroundColor": {"red": 1}}}}]
    client.meta[LOG_SHEET]["validation"] = {(1, 1): {"condition": {
        "type": "ONE_OF_LIST", "values": [{"userEnteredValue": "ON"}, {"userEnteredValue": "OFF"}]}}}
    client.meta[LOG_SHEET]["protected"] = [{"protectedRangeId": 7, "range": {
        "sheetId": lid, "startRowIndex": 0, "endRowIndex": 1}, "warningOnly": True,
        "editors": {"users": ["someone@example.com"]}}]
    client.meta[LOG_SHEET]["hidden_rows"] = {2}
    row = client.grids[MASTER_SHEET][1]
    row += [""] * (12 - len(row))
    row[11] = "=LEN(A2)"  # a formula in the last master column
    return client


class BackupTests(unittest.TestCase):
    def test_backup_holds_values_formulas_and_structure_without_secrets(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        body = verify_backup(document)
        comparison, settings = body["sheets"][COMPARISON_SHEET], body["sheets"][LOG_SHEET]
        self.assertEqual(comparison["hidden_columns"], list(range(10, 28)))
        self.assertEqual((comparison["frozen_rows"], comparison["frozen_columns"]), (1, 1))
        self.assertEqual(len(comparison["conditional_formats"]), 1)
        self.assertIn("1,1", settings["data_validation"])
        self.assertEqual(settings["hidden_rows"], [2])
        self.assertEqual(settings["protected_ranges"][0]["editor_counts"], {"users": 1})
        self.assertEqual(body["sheets"][MASTER_SHEET]["formulas"], {"1,11": "=LEN(A2)"})
        self.assertEqual(settings["values"][1][0], "ホムラ")          # store settings
        self.assertIn("実行日時", settings["values"][4])               # run log
        self.assertTrue(comparison["values"][1][comparison["values"][0].index("商品ID")])
        text = json.dumps(document, ensure_ascii=False)
        for secret in ("someone@example.com", "ACCESS_TOKEN", "ya29.", "private_key"):
            self.assertNotIn(secret, text)

    def test_tampered_or_truncated_backup_is_rejected(self):
        document = create_backup(legacy_workbook(), now=NOW)
        document["backup"]["sheets"][COMPARISON_SHEET]["values"][1][0] = "改ざん"
        with self.assertRaises(BackupError):
            verify_backup(document)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.json"
            path.write_text('{"sha256": "x", "backup": {', encoding="utf-8")
            with self.assertRaises(BackupError):
                load_backup(path)

    def test_backup_read_failure_stops_migration_before_any_change(self):
        client = legacy_workbook()
        before = client.snapshot()

        def broken(_titles):
            raise OSError("network down")
        client.get_structure = broken
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(BackupError):
            migrate_with_backup(client, Path(tmp), now=NOW)
        self.assertEqual(client.snapshot(), before)
        self.assertEqual((client.writes, client.requests), ([], []))

    def test_backup_write_failure_stops_migration_before_any_change(self):
        client = legacy_workbook()
        before = client.snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            with self.assertRaises(BackupError):
                migrate_with_backup(client, blocker / "sub", now=NOW)
        self.assertEqual(client.snapshot(), before)
        self.assertEqual(client.writes, [])

    def test_migrate_with_backup_saves_verified_file_then_migrates(self):
        client = decorated_legacy()
        with tempfile.TemporaryDirectory() as tmp:
            result = migrate_with_backup(client, Path(tmp), now=NOW)
            self.assertTrue(result["migrated"])
            body = load_backup(Path(result["backup"]))
            self.assertEqual(len(body["sheets"][COMPARISON_SHEET]["values"][0]), 28)
            again = migrate_with_backup(client, Path(tmp), now=NOW)
            self.assertFalse(again["migrated"])
            self.assertEqual(len(list(Path(tmp).iterdir())), 1)


class RestoreTests(unittest.TestCase):
    def assert_equals_backup(self, client, document):
        self.assertEqual(compare(document["backup"], create_backup(client)["backup"]), [])

    def test_migrate_restore_remigrate_round_trip(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        migrate(client)
        steps = plan_restore(client, document)
        self.assertEqual(steps["changes"], [])
        self.assertGreater(steps["migration_cells"], 0)
        self.assertEqual(len(steps["delete_columns"][COMPARISON_SHEET]), 96)
        self.assertEqual(steps["delete_columns"][LOG_SHEET], ["H", "I"])
        writes_before = len(client.writes)
        plan_restore(client, document)  # dry run writes nothing
        self.assertEqual(len(client.writes), writes_before)

        result = restore(client, document)
        self.assertTrue(result["verified"])
        self.assert_equals_backup(client, document)
        self.assertIsNotNone(plan(client)["comparison"])  # legacy layout again
        migrate(client)  # re-migration works and verifies itself
        self.assertEqual(len(client.grids[COMPARISON_SHEET][0]), 124)

    def test_failure_at_every_migration_step_restores_exactly(self):
        probe = decorated_legacy()
        probe.fail_after_batches = 10**6
        migrate(probe)
        total = 10**6 - probe.fail_after_batches
        for k in range(total):
            with self.subTest(failed_before_batch=k):
                client = decorated_legacy()
                document = create_backup(client, now=NOW)
                client.fail_after_batches = k
                with self.assertRaises(RuntimeError):
                    migrate(client)
                client.fail_after_batches = None
                self.assertEqual(plan_restore(client, document)["changes"], [])
                restore(client, document)
                self.assert_equals_backup(client, document)
                migrate(client)

    def test_failure_during_restore_can_be_rerun(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        migrate(client)
        client.fail_after_batches = 2
        with self.assertRaises(RuntimeError):
            restore(client, document)
        client.fail_after_batches = None
        restore(client, document)
        self.assert_equals_backup(client, document)

    def test_changes_after_migration_are_listed_and_never_discarded_silently(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        migrate(client)
        publish_prices(client, [ShopRun("masai", [rec("masai", "ブラックボルト", "シュリンクあり", 18000)])])
        client.grids[LOG_SHEET][1][9] = "担当者メモ"   # an edit by a person
        before = client.snapshot()
        steps = plan_restore(client, document)
        cells_changed = {(c["sheet"], c["heading"]) for c in steps["changes"]}
        self.assertIn((COMPARISON_SHEET, "マサイ（有・未開封）"), cells_changed)  # published later
        self.assertIn((LOG_SHEET, "備考"), cells_changed)
        with self.assertRaises(RestoreError):
            restore(client, document)
        self.assertEqual(client.snapshot(), before)
        with tempfile.TemporaryDirectory() as tmp:
            restore(client, document, discard_changes=True, pre_restore_dir=Path(tmp))
            kept = load_backup(Path(tmp) / "pre-restore.json")
            self.assertIn("担当者メモ", json.dumps(kept, ensure_ascii=False))
        self.assert_equals_backup(client, document)

    def test_tampered_backup_or_other_spreadsheet_is_refused(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        migrate(client)
        bad = json.loads(json.dumps(document))
        bad["backup"]["sheets"][MASTER_SHEET]["values"][1][0] = "x"
        with self.assertRaises(BackupError):
            restore(client, bad)
        other = json.loads(json.dumps(document))
        other["backup"]["title"] = "別のシート"
        from pokemon_box.backup import _digest
        other["sha256"] = _digest(other["backup"])
        before = client.snapshot()
        with self.assertRaises(RestoreError):
            restore(client, other)
        self.assertEqual(client.snapshot(), before)


class FailureColourTests(unittest.TestCase):
    def setUp(self):
        self.client = legacy_workbook()
        migrate(self.client)

    def test_failure_without_previous_price_is_red_error_not_unlisted(self):
        publish_prices(self.client, [ShopRun("masai", [], {"シュリンクあり": "HTTP 503"}, T1)])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), ("", "error"))
        self.assertEqual(row["masai_first_issue"], "HTTP 503")
        # The other condition was fetched and simply not listed: blank, no colour.
        self.assertEqual(row["masai_second_status"], "unlisted")

    def test_previous_price_with_failure_is_error_and_excluded_from_summary(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 25000)])])
        publish_prices(self.client, [ShopRun("masai", [], {"シュリンクあり": "HTTP 503"}, T1)])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), (25000, "error"))
        self.assertEqual(row["first_highest"], 19000)  # only ホムラ's current price

    def test_listed_absence_with_previous_price_is_stale_and_suspension_is_distinct(self):
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクあり", 25000)])])
        publish_prices(self.client, [ShopRun("masai", [
            rec("masai", "ブラックボルト", "シュリンクなし", None, status=FetchStatus.SUSPENDED)])])
        row = cells(self.client, "ブラックボルト")
        self.assertEqual((row["masai_first_price"], row["masai_first_status"]), (25000, "stale"))
        self.assertEqual((row["masai_second_price"], row["masai_second_status"]), ("", "suspended"))

    def test_new_store_rules_colour_error_cells_red_and_stale_yellow(self):
        rules = self.client.meta[COMPARISON_SHEET]["rules"]
        price_col = self.client.grids[COMPARISON_SHEET][0].index("マサイ（有・未開封）")
        mine = [r for r in rules if r["ranges"][0]["startColumnIndex"] == price_col]
        formulas = {r["booleanRule"]["condition"]["values"][0]["userEnteredValue"][-8:]
                    for r in mine}
        self.assertEqual(formulas, {'="stale"', '="error"'})


class CountByConditionTests(unittest.TestCase):
    def collector(self, counts, failures=None):
        class Fake:
            def collect_with_report(self_inner):
                return CollectionResult([], counts, T1, failures or {})
        return Fake()

    def enable(self, client, label):
        for row in client.grids[LOG_SHEET]:
            if row and row[0] == label:
                row[1] = "ON"

    def test_unopened_count_drop_is_warned_from_logged_counts(self):
        client = legacy_workbook()
        migrate(client)
        self.enable(client, "ラウンジ")
        counts = [{"シュリンクなし": 34, "未開封": 203}, {"シュリンクなし": 34, "未開封": 100},
                  {"シュリンクなし": 34, "未開封": 0}]
        factory = lambda counts: (lambda shop: self.collector(counts))  # noqa: E731
        first = run_all(client, only=("lounge",), factory=factory(counts[0]))
        self.assertEqual(first["stores"]["ラウンジ"]["warnings"], [])
        second = run_all(client, only=("lounge",), factory=factory(counts[1]))
        details = " ".join(second["stores"]["ラウンジ"]["warnings"])
        self.assertIn("未開封", details)
        log = [r for r in client.grids[LOG_SHEET] if len(r) > 2 and r[2] == "状態別件数"]
        self.assertEqual([r[4] for r in log], [203, 100])
        self.assertTrue(all(r[5] == "未開封" for r in log))
        # Drop is a warning only: the store still publishes.
        self.assertEqual(second["stores"]["ラウンジ"]["state"], "warning")

    def test_failed_condition_is_not_compared_or_logged(self):
        client = legacy_workbook()
        migrate(client)
        self.enable(client, "ラウンジ")
        run_all(client, only=("lounge",), factory=lambda s: self.collector({"未開封": 203}))
        result = run_all(client, only=("lounge",), factory=lambda s: self.collector(
            {"未開封": 0}, {"未開封": "HTTP 503"}))
        self.assertFalse(any("未開封" in w for w in result["stores"]["ラウンジ"]["warnings"]))
        log = [r for r in client.grids[LOG_SHEET] if len(r) > 2 and r[2] == "状態別件数"]
        self.assertEqual(len(log), 1)


class ColumnOrderTests(unittest.TestCase):
    EXPECTED = {"A": "商品名", "B": "最高値（有・未開封）", "C": "最高値（無・カット）",
                "D": "ホムラ（有・未開封）", "E": "ホムラ（無・カット）",
                "F": "北斎（有・未開封）", "H": "メゾン（有・未開封）", "J": "番長（有・未開封）",
                "L": "だるま長野（有・未開封）", "N": "マサイ（有・未開封）",
                "P": "ラウンジ（有・未開封）", "Q": "ラウンジ（無・カット）",
                "R": "中央値（有・未開封）", "S": "中央値（無・カット）", "T": "商品種別",
                "U": "発売日", "V": "更新日時", "W": "商品ID", "DT": "ラウンジ・第2異常理由"}

    def check_layout(self, client):
        # The legacy migration builds the frozen layout v1 (then migrate-v2).
        from pokemon_box.sheet_schema import COMPARISON_HEADERS_V1, column_letter
        header = client.grids[COMPARISON_SHEET][0]
        self.assertEqual(header, COMPARISON_HEADERS_V1)
        self.assertEqual(len(header), 124)
        letters = {column_letter(i): h for i, h in enumerate(header)}
        for letter, heading in self.EXPECTED.items():
            self.assertEqual(letters[letter], heading, letter)
        self.assertEqual(client.meta[COMPARISON_SHEET]["hidden_columns"], set(range(22, 124)))
        rules = client.meta[COMPARISON_SHEET]["rules"]
        self.assertEqual(len(rules), 1 + 7 * 2 * 2)
        highlight = [r for r in rules if r["booleanRule"]["condition"]["type"] == "NUMBER_GREATER"]
        self.assertEqual([(r["ranges"][0]["startColumnIndex"], r["ranges"][0]["endColumnIndex"])
                          for r in highlight], [(1, 3)])
        for rule in rules:
            if rule["booleanRule"]["condition"]["type"] != "CUSTOM_FORMULA":
                continue
            price = header[rule["ranges"][0]["startColumnIndex"]]
            formula = rule["booleanRule"]["condition"]["values"][0]["userEnteredValue"]
            status_letter = formula[2:formula.index("2=")]
            shop = price.split("（")[0]
            ordinal = "第1" if "有・未開封" in price else "第2"
            self.assertEqual(letters[status_letter], f"{shop}・{ordinal}取得状態", formula)

    def test_live_order_migrates_to_specified_order_with_values_and_rules(self):
        client = decorated_legacy()

        def by_heading():
            header, row = client.grids[COMPARISON_SHEET][0], client.grids[COMPARISON_SHEET][1]
            return {h: (row[i] if i < len(row) else "") for i, h in enumerate(header)}
        before = by_heading()
        migrate(client)
        self.check_layout(client)
        after = by_heading()
        for heading, value in before.items():
            self.assertEqual(after[heading], value, heading)
        self.assertEqual(after["発売日"], 45000)  # kept, now column U

    def test_any_order_of_the_legacy_headings_is_accepted(self):
        client = legacy_workbook()
        grid = client.grids[COMPARISON_SHEET]
        order = list(reversed(range(len(grid[0]))))
        for i, row in enumerate(grid):
            row += [""] * (28 - len(row))
            grid[i] = [row[j] for j in order]
        migrate(client)
        self.check_layout(client)
        self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19000)

    def test_unknown_conditional_format_is_refused_before_any_change(self):
        client = decorated_legacy()
        client.meta[COMPARISON_SHEET]["rules"].append({
            "ranges": [{"sheetId": client.ids[COMPARISON_SHEET], "startColumnIndex": 0,
                        "endColumnIndex": 1}],
            "booleanRule": {"condition": {"type": "TEXT_CONTAINS",
                                          "values": [{"userEnteredValue": "x"}]}, "format": {}}})
        before = client.snapshot()
        with self.assertRaises(ValueError):
            migrate(client)
        self.assertEqual(client.snapshot(), before)

    def test_restore_moves_columns_back_and_release_order_sort_still_works(self):
        from pokemon_box.export import sort_comparison
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        migrate(client)
        sort_comparison(client)
        restore(client, document, discard_changes=True)
        self.assertEqual(compare(document["backup"], create_backup(client)["backup"]), [])
        migrate(client)
        self.check_layout(client)

    def test_restore_marks_the_update_time_under_the_product_name_as_restored(self):
        client = decorated_legacy()
        document = create_backup(client, now=NOW)
        migrate(client)
        restore(client, document, discard_changes=True)
        stamps = [r["repeatCell"] for r in client.requests
                  if isinstance(r, dict) and "repeatCell" in r
                  and "note" in r["repeatCell"]["cell"]]
        self.assertTrue(stamps)
        for cell in (s["cell"] for s in stamps):
            self.assertIn("復元", cell["note"])
            self.assertTrue(cell["userEnteredFormat"]["numberFormat"]["pattern"].startswith('@"\n復元：'))
        self.assertEqual(client.grids[COMPARISON_SHEET][0][0], "商品名")


class BackupBeforeMigrationTests(unittest.TestCase):
    def test_backup_records_source_and_migration_refuses_if_sheet_changed(self):
        import os
        from unittest import mock
        from pokemon_box.backup import run_source
        from pokemon_box.pipeline import migrate_from_backup, save_pre_migration_backup
        client = decorated_legacy()
        env = {"GITHUB_RUN_ID": "123", "GITHUB_SHA": "abc", "GITHUB_REF_NAME": "main"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
            path = save_pre_migration_backup(client, Path(tmp), now=NOW, source=run_source())
            self.assertEqual(load_backup(path)["source"],
                             {"run_id": "123", "commit": "abc", "ref": "main"})
            self.assertEqual(client.writes, [])
            client.grids[LOG_SHEET][1][7] = "バックアップ後の編集"
            with self.assertRaises(BackupError):
                migrate_from_backup(client, path)
            self.assertEqual(len(client.grids[COMPARISON_SHEET][0]), 28)
            path = save_pre_migration_backup(client, Path(tmp), now=NOW)
            result = migrate_from_backup(client, path)
            self.assertTrue(result["migrated"])
            self.assertEqual(len(client.grids[COMPARISON_SHEET][0]), 124)


class RehearsalTests(unittest.TestCase):
    def test_dry_run_never_writes_and_reports_everything(self):
        from pokemon_box.dry_run import rehearse
        live = decorated_legacy()
        before = live.snapshot()
        results = {
            "homura": CollectionResult([rec("homura", "ブラックボルト", "シュリンクあり", 19500)],
                                       {"シュリンクあり": 1, "シュリンクなし": 0}, T1, {}),
            "masai": CollectionResult([rec("masai", "ブラックボルト", "シュリンクあり", 20000),
                                       rec("masai", "イーブイヒーローズ", "シュリンクあり", 90000)],
                                      {"シュリンクあり": 2, "シュリンクなし": 0}, T1, {}),
            "lounge": CollectionResult([rec("lounge", "ブラックボルト", "未開封", 30000),
                                        rec("lounge", "ブラックボルト", "シュリンクなし", 17000)],
                                       {"未開封": 1, "シュリンクなし": 1}, T1, {})}

        class Replay:
            def __init__(self, result):
                self.result = result

            def collect_with_report(self):
                return self.result
        report = rehearse(live, factory=lambda shop: Replay(results[shop.shop_id]))
        self.assertEqual(live.snapshot(), before)
        self.assertEqual((live.writes, live.requests), ([], []))
        self.assertTrue(report["after_migration"]["headings_match_spec"])
        self.assertEqual(report["after_migration"]["existing_value_changes"], [])
        self.assertTrue(report["after_migration"]["master_unchanged"])
        self.assertTrue(report["after_migration"]["run_log_kept"])
        self.assertEqual(report["publish"]["matched"], {"ホムラ": 1, "マサイ": 1, "ラウンジ": 2})
        self.assertEqual(report["publish"]["new_master_rows"], ["イーブイヒーローズ"])
        self.assertEqual(report["publish"]["existing_master_rows_changed"], [])
        self.assertEqual(report["publish"]["lounge_first_prices_published"], 1)
        self.assertEqual(report["publish"]["lounge_first_raw_conditions"], ["未開封"])
        self.assertEqual(report["publish"]["lounge_second_raw_conditions"], ["シュリンクなし"])
        self.assertEqual(report["publish"]["summary_mismatches"], [])
        self.assertTrue(report["publish"]["release_order_ok"])
        self.assertEqual(report["restore"]["differences_after_restore"], [])
        self.assertEqual(report["restore"]["refused_without_discard"], "RestoreError")
        self.assertTrue(report["restore"]["remigrated_headings_match_spec"])


if __name__ == "__main__":
    unittest.main()
