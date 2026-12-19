"""Scheduled publish-all (JST 09:07・12:07・15:07・19:07) and run visibility."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collectors.common import CollectionResult
from pokemon_box import pipeline
from pokemon_box.pipeline import actions_report, run_all
from test_hokusai_pipeline import MASTERS, homura, hokusai_fixture, turn_on
from test_multi_shop import T2, cells, workbook

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github" / "workflows"
            / "sheets-test.yml").read_text(encoding="utf-8")


def step(name: str) -> str:
    """The YAML text of one workflow step (up to the next step)."""
    start = WORKFLOW.index(f"- name: {name}")
    end = WORKFLOW.find("\n      - name:", start + 1)
    return WORKFLOW[start:end if end != -1 else None]


class WorkflowScheduleTests(unittest.TestCase):
    def test_manual_runs_keep_every_existing_input(self):
        self.assertIn("workflow_dispatch:", WORKFLOW)
        for name in ("publish_homura", "sort_only", "store_mode", "backup_run_id",
                     "discard_changes"):
            self.assertIn(f"      {name}:", WORKFLOW)
        # Every earlier option is kept, in order; later ones are only appended.
        self.assertIn("options: [none, dry-run, migrate-dry-run, migrate, publish-all, "
                      "restore-dry-run, restore, add-category-sheets, add-store-order, "
                      "apply-layout, history-import-dry-run, history-import, backup-only, "
                      "publish-all-official-check, add-official-settings, migrate-v2-dry-run, migrate-v2, "
                      "migrate-v3-dry-run, migrate-v3]", WORKFLOW)

    def test_scheduled_runs_publish_every_category_in_one_job(self):
        # Scheduled: BOX + both category sheets in the same publish-all job.
        # Manual: only the categories typed in (empty = BOX only).
        # GAS launch: a normal update slot publishes the same; resale is BOX only.
        self.assertIn("CATEGORIES: ${{ (github.event_name == 'schedule' || "
                      "startsWith(inputs.launch, 'normal')) && "
                      "'pokemon_sets,one_piece_box' || inputs.categories }}", WORKFLOW)
        self.assertEqual(WORKFLOW.count("CATEGORIES:"), 1)
        self.assertNotIn("--categories", WORKFLOW)  # the pipeline reads CATEGORIES itself
        self.assertEqual(WORKFLOW.count("cron:"), 1)  # no extra trigger
        self.assertNotIn("push:", WORKFLOW)

    def test_runs_never_overlap_and_a_running_one_is_never_cancelled(self):
        block = WORKFLOW[WORKFLOW.index("concurrency:"):WORKFLOW.index("permissions:")]
        self.assertRegex(block, r"group: \S+")
        self.assertIn("cancel-in-progress: false", block)
        self.assertNotIn("${{", block)  # one fixed group for manual and scheduled runs

    def test_scheduled_runs_publish_and_manual_runs_use_the_chosen_mode(self):
        self.assertIn("STORE_MODE: ${{ (github.event_name == 'schedule' || inputs.launch != '') "
                      "&& 'publish-all' || inputs.store_mode }}", WORKFLOW)
        # A GAS launch on a temporary copy writes no history, so it is not "scheduled"
        # (no --require-history); its timing still comes from LAUNCH.
        self.assertIn("SCHEDULED: ${{ github.event_name == 'schedule' || (inputs.launch != '' "
                      "&& inputs.test_spreadsheet_id == '') }}", WORKFLOW)
        # Every step decides by the resolved mode; inputs.store_mode is empty on a schedule.
        self.assertEqual(WORKFLOW.count("inputs.store_mode"), 1)

    def test_raw_data_is_kept_for_90_days_after_scheduled_runs(self):
        keep = step("Keep the collected raw data")
        self.assertIn("env.STORE_MODE == 'publish-all'", keep)
        self.assertIn("always()", keep)
        self.assertIn("retention-days: 90", keep)

    def run_case(self, mode: str, scheduled: str) -> str:
        """Run the step's shell script with a stub python3 that echoes its arguments."""
        script = step("Multi-store dry run, migration or publish")
        body = script[script.index("run: |") + len("run: |"):]
        body = "\n".join(line[10:] for line in body.splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "python3"
            stub.write_text('#!/bin/sh\necho "$@"\n', encoding="utf-8")
            stub.chmod(0o755)
            env = {"PATH": f"{tmp}:/usr/bin:/bin", "STORE_MODE": mode, "SCHEDULED": scheduled,
                   "DISCARD": ""}
            return subprocess.run(["bash", "-c", body], env=env, capture_output=True,
                                  text=True, check=True).stdout.strip()

    def test_only_scheduled_publish_fails_the_job_on_a_store_error(self):
        self.assertEqual(self.run_case("publish-all", "true"),
                         "-m pokemon_box.pipeline --mode publish --fail-on-store-error --require-history"
                         " --official-check auto")
        # Manual: the official check runs only when asked for (store_mode at the end).
        self.assertEqual(self.run_case("publish-all-official-check", "false"),
                         "-m pokemon_box.pipeline --mode publish --official-check force")
        self.assertEqual(self.run_case("publish-all", "false"),
                         "-m pokemon_box.pipeline --mode publish")
        self.assertEqual(self.run_case("dry-run", "false"), "-m pokemon_box.pipeline --mode dry-run")

    def test_backup_only_saves_the_backup_artifact_and_writes_nothing(self):
        # E7: a quick backup before hand work.  The backup steps run (read-only
        # backup, artifact sheets-backup usable by restore); the main step only
        # prints a line and calls no pipeline mode.
        for name in ("Back up the sheets before changing their layout",
                     "Keep the pre-migration backup before changing the sheet"):
            self.assertIn("env.STORE_MODE == 'backup-only'", step(name))
        self.assertIn("name: sheets-backup", step("Keep the pre-migration backup"))
        self.assertIn("--mode backup --backup-dir backups", step("Back up the sheets"))
        out = self.run_case("backup-only", "false")
        self.assertNotIn("pokemon_box", out)
        self.assertIn("バックアップのみ", out)
        for name in ("Keep the collected raw data", "Keep the pre-restore state",
                     "Apply store and product display order", "Download backup for restore"):
            self.assertNotIn("backup-only", step(name))


class ScheduledPublishBehaviourTests(unittest.TestCase):
    """The scheduled run is publish-all: the same safety rules apply."""

    def setUp(self):
        self.client = workbook(*MASTERS)
        turn_on(self.client, "北斎")
        self.homura = homura(("ハドウシーカー", "シュリンクあり", 6500),
                             ("ハドウシーカー", "シュリンクなし", 6300))

    def publish_all(self, hokusai):
        fakes = {"homura": self.homura, "hokusai": hokusai}
        return run_all(self.client, only=("homura", "hokusai", "maison"),
                       factory=lambda shop: fakes[shop.shop_id], now=lambda: T2)

    def test_a_failed_store_keeps_its_price_out_of_the_summary_and_is_reported(self):
        first = self.publish_all(hokusai_fixture())
        self.assertEqual(first["stores"]["北斎"]["state"], "success")
        self.assertEqual(cells(self.client, "ハドウシーカー")["hokusai_first_price"], 6800)

        class Broken:
            def collect_with_report(self):
                raise ConnectionError("timed out")

        self.homura = homura(("ハドウシーカー", "シュリンクあり", 6600),
                             ("ハドウシーカー", "シュリンクなし", 6400))
        out = self.publish_all(Broken())
        hadou = cells(self.client, "ハドウシーカー")
        self.assertEqual(out["stores"]["北斎"]["state"], "error")
        self.assertEqual(out["stores"]["ホムラ"]["state"], "success")  # not stopped
        self.assertEqual(hadou["homura_first_price"], 6600)
        self.assertEqual(hadou["hokusai_first_price"], 6800)      # previous price kept
        self.assertEqual(hadou["hokusai_first_status"], "error")
        self.assertEqual(hadou["first_highest"], 6600)
        self.assertEqual(out["stores"]["メゾン"]["state"], "skipped")  # OFF is respected

        text, notes, failed = actions_report(out)
        self.assertEqual(failed, ["北斎"])
        self.assertTrue(any(n.startswith("::error title=北斎 取得失敗::") for n in notes))
        self.assertIn("| 北斎 | エラー（error） |", text)
        self.assertIn("| ホムラ | 成功（success） |", text)

    def test_a_count_drop_is_a_warning_not_a_failure(self):
        self.publish_all(hokusai_fixture())
        few = hokusai_fixture().collect_with_report()
        shrunk = CollectionResult(few.records[:5], {"シュリンクあり": 3, "シュリンクなし": 2},
                                  few.fetched_at, {}, few.raw[:5])
        out = self.publish_all(type("Few", (), {"collect_with_report": lambda self: shrunk})())
        self.assertEqual(out["stores"]["北斎"]["state"], "warning")
        _, notes, failed = actions_report(out)
        self.assertEqual(failed, [])
        self.assertTrue(any(n.startswith("::warning title=北斎 要確認::") for n in notes))


class MainExitCodeTests(unittest.TestCase):
    def publish(self, result, *flags, error=None):
        argv = ["pipeline", "--mode", "publish", *flags]
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {"SPREADSHEET_ID": "x", "ACCESS_TOKEN": "y", "GITHUB_STEP_SUMMARY": str(summary)}
            run = mock.Mock(side_effect=error) if error else mock.Mock(return_value=result)
            with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
                    mock.patch("pokemon_box.sheets.SheetsClient"), \
                    mock.patch.object(pipeline, "run_all", run), \
                    mock.patch("builtins.print"):
                try:
                    code = pipeline.main()
                except Exception as exc:  # noqa: BLE001
                    code = exc
            return code, summary.read_text(encoding="utf-8")

    def result(self, state):
        return {"publish": {"records": 3, "products": 2, "new_products": 0, "matched": {"ホムラ": 3}},
                "stores": {"ホムラ": {"state": "success", "detail": "", "counts": {"シュリンクあり": 2},
                                    "failures": {}, "warnings": [], "item_errors": 0},
                           "北斎": {"state": state, "detail": "取得失敗: ConnectionError",
                                  "counts": {}, "failures": {}, "warnings": [], "item_errors": 0}}}

    def test_manual_publish_keeps_exit_code_zero(self):
        code, summary = self.publish(self.result("error"))
        self.assertEqual(code, 0)
        self.assertIn("| 北斎 | エラー（error） |", summary)

    def test_scheduled_publish_fails_after_publishing_when_a_store_failed(self):
        self.assertEqual(self.publish(self.result("error"), "--fail-on-store-error")[0], 1)
        self.assertEqual(self.publish(self.result("success"), "--fail-on-store-error")[0], 0)

    def test_history_is_required_only_on_scheduled_runs(self):
        code, summary = self.publish(self.result("success"))
        self.assertEqual(code, 0)  # by hand: an unset destination is a warning
        self.assertIn("## 価格履歴", summary)
        code, summary = self.publish(self.result("success"), "--fail-on-store-error",
                                     "--require-history")
        self.assertEqual(code, 1)  # scheduled: prices were published, history was not
        self.assertIn("最新価格の反映は完了しています", summary)

    def test_a_stopped_sheet_write_is_reported_and_fails_the_job(self):
        code, summary = self.publish(None, "--fail-on-store-error",
                                     error=RuntimeError("quota exceeded"))
        self.assertIsInstance(code, RuntimeError)
        self.assertIn("書き込み停止", summary)
        self.assertIn("止まったシートは前回の価格のまま、または一部だけ更新されています", summary)


if __name__ == "__main__":
    unittest.main()
