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


if __name__ == "__main__":
    unittest.main()
