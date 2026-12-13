"""Every history row tells what became of its prices: 本番反映 / 確認のみ /
ローカル取得 / 反映失敗 (実行記録 実行モード + 実行ID)."""
import gzip
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pokemon_box import history, pipeline

from test_history import homura_listing_result, run_stores
from test_multi_shop import master_row, workbook


class ClassTests(unittest.TestCase):
    def test_the_four_classes_and_unknown(self):
        c = history.observation_class
        self.assertEqual(c("48966573974", "publish"), "本番反映")
        self.assertEqual(c("48966573974", "dry-run"), "確認のみ")
        self.assertEqual(c("48954569454", "publish-failed"), "反映失敗")
        self.assertEqual(c("local-20261211T075524Z", "local-read-only"), "ローカル取得")
        self.assertEqual(c("local-20261212T061432Z", "collector-cli"), "ローカル取得")
        # a local run ID wins over its mode; an unknown mode is never guessed
        self.assertEqual(c("local-20261211T075524Z", "publish"), "ローカル取得")
        self.assertEqual(c("48741062611", ""), "不明")
        self.assertEqual(set(history.CLASSES),
                         {"本番反映", "確認のみ", "ローカル取得", "反映失敗", "不明"})

    def test_a_stopped_publish_is_marked_and_its_observations_kept_as_they_were(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result()}, tmp, run_id="48954569454")
            folder = Path(tmp) / "history"
            before = gzip.decompress((folder / "observations.csv.gz").read_bytes())
            self.assertEqual({r["mode"] for r in history.load_csv(folder)[1]}, {"publish"})
            self.assertEqual(history.mark_publish_failed(folder), 1)
            observations, runs = history.load_csv(folder)
            self.assertEqual({r["mode"] for r in runs}, {"publish-failed"})
            self.assertEqual(gzip.decompress((folder / "observations.csv.gz").read_bytes()), before)
            self.assertEqual(history.mark_publish_failed(folder), 0)   # once is enough
            self.assertEqual(history.mark_publish_failed(Path(tmp) / "none"), 0)

    def test_a_dry_run_is_never_marked_failed(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result()}, tmp)
            folder = Path(tmp) / "history"
            observations, runs = history.load_csv(folder)
            for row in runs:
                row["mode"] = "dry-run"
            history._write_csv(folder, observations, runs)
            self.assertEqual(history.mark_publish_failed(folder), 0)
            self.assertEqual({r["mode"] for r in history.load_csv(folder)[1]}, {"dry-run"})


class PublishStopTests(unittest.TestCase):
    def test_the_history_of_a_stopped_publish_is_recorded_as_failed(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "collected-data"

            def stopped(*_args, **_kwargs):
                run_stores(client, {"homura": homura_listing_result()}, raw, run_id="48954569454")
                raise RuntimeError("quota exceeded")   # after the CSV, during the sheet write

            argv = ["pipeline", "--mode", "publish", "--raw-dir", str(raw)]
            env = {"SPREADSHEET_ID": "x", "ACCESS_TOKEN": "y",
                   "GITHUB_STEP_SUMMARY": str(Path(tmp) / "s.md"), "HISTORY_SPREADSHEETS": ""}
            with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
                    mock.patch("pokemon_box.sheets.SheetsClient"), \
                    mock.patch.object(pipeline, "run_all", side_effect=stopped), \
                    mock.patch("builtins.print"):
                with self.assertRaises(RuntimeError):
                    pipeline.main()
            _, runs = history.load_csv(raw / "history")
        self.assertEqual({r["mode"] for r in runs}, {"publish-failed"})
        self.assertEqual({history.observation_class(r["run_id"], r["mode"]) for r in runs},
                         {"反映失敗"})

    def test_a_completed_publish_stays_published(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "collected-data"

            def done(*_args, **_kwargs):
                run_stores(client, {"homura": homura_listing_result()}, raw, run_id="48966573974")
                return {"publish": {}, "stores": {}}

            argv = ["pipeline", "--mode", "publish", "--raw-dir", str(raw)]
            env = {"SPREADSHEET_ID": "x", "ACCESS_TOKEN": "y",
                   "GITHUB_STEP_SUMMARY": str(Path(tmp) / "s.md"), "HISTORY_SPREADSHEETS": ""}
            with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
                    mock.patch("pokemon_box.sheets.SheetsClient"), \
                    mock.patch.object(pipeline, "run_all", side_effect=done), \
                    mock.patch("builtins.print"):
                self.assertEqual(pipeline.main(), 0)
            _, runs = history.load_csv(raw / "history")
        self.assertEqual({r["mode"] for r in runs}, {"publish"})


if __name__ == "__main__":
    unittest.main()
