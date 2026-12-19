"""SNS 一括処理（job.run_job）の段階の分離と流れ。OCR は差し替え（画像処理の環境は不要）。"""
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pokemon_box.sns_ocr import job
from pokemon_box.sns_ocr.models import Review
from pokemon_box.sns_ocr.source import LocalSource

from test_sns_export import obs
from test_sns_publish import NOW, workbook


class JobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "drive" / "maison").mkdir(parents=True)
        self.client = workbook()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_job(self, **kw):
        return job.run_job(client=self.client, source=LocalSource(self.tmp / "drive"), work=self.tmp / "work",
                           now=kw.pop("now", NOW), log=lambda *a: None, **kw)

    def test_full_run_creates_two_review_tabs_and_reports_counts_only(self):
        fake = obs("maison", "ブラックボルト", job_condition(), 5000, review=Review.PENDING)
        with mock.patch("pokemon_box.sns_ocr.run.run", return_value=(None, [{"observations": [fake],
                                                                             "images": []}])):
            report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertIn("SNS確認", self.client.grids)
        self.assertIn("SNS投稿", self.client.grids)
        self.assertEqual(report["steps"]["確認待ち表示"]["rows"], 1)
        self.assertNotIn("5000", str(report))            # 公開ログに価格を出さない
        self.assertNotIn("ブラックボルト", str(report))

    def test_ocr_failure_does_not_stop_publishing(self):
        with mock.patch("pokemon_box.sns_ocr.run.run", side_effect=RuntimeError("tesseract missing")):
            report = self.run_job()
        self.assertTrue(report["steps"]["読み取り"]["failed"])
        self.assertIn("価格反映", report["steps"])
        self.assertNotIn("failed", report["steps"]["価格反映"])
        self.assertNotIn("確認待ち表示", report["steps"])   # 読めなかった回は確認待ちを書き換えない

    def test_expire_only_does_not_read_images_or_ocr(self):
        with mock.patch("pokemon_box.sns_ocr.run.run", side_effect=AssertionError("OCR した")):
            report = self.run_job(mode="expire-only", now=NOW + timedelta(hours=30))
        self.assertEqual(report["errors"], [])
        self.assertEqual(list(report["steps"]), ["期限切れ除外"])

    def test_restore_failure_stops_after_expiry_and_never_saves(self):
        state = mock.Mock()
        state.load.side_effect = RuntimeError("download failed")
        with mock.patch("pokemon_box.sns_ocr.run.run", side_effect=AssertionError("OCR した")):
            report = self.run_job(state=state)
        self.assertEqual(list(report["steps"]), ["期限切れ除外", "復元"])
        state.save.assert_not_called()

    def test_expiry_runs_first_even_if_master_cannot_be_read(self):
        del self.client.grids["商品マスタ"]
        report = self.run_job()
        self.assertNotIn("failed", report["steps"]["期限切れ除外"])
        self.assertTrue(report["steps"]["商品マスタ"]["failed"])

    def test_ocr_check_reads_everything_without_touching_sheets_or_state(self):
        state = mock.Mock()
        before = {k: [r[:] for r in v] for k, v in self.client.grids.items()}
        with mock.patch("pokemon_box.sns_ocr.run.run", return_value=(None, [])) as run:
            report = self.run_job(mode="ocr-check", state=state)
        run.assert_called_once()
        self.assertEqual(report["errors"], [])
        self.assertEqual({k: v for k, v in self.client.grids.items()}, before)
        state.load.assert_not_called()
        state.save.assert_not_called()

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_job(mode="publish-everything")


def job_condition():
    from pokemon_box.models import Condition
    return Condition.SEALED


if __name__ == "__main__":
    unittest.main()
