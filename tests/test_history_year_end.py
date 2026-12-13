"""Year-end switch of the price-history file to 2027Q1 (JST month boundary).

The month of a run is the JST month of its first store fetch, so a run at
2026-12-31 23:59 JST (14:59 UTC) belongs to 2026下期 and one at
2027-01-01 00:00 JST (15:00 UTC) to 2027Q1.  Whatever happens to the history
file, the prices are published and the rows stay in the artifact's history/,
from which the history-import mode adds them later.
"""
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

from pokemon_box import history, history_bulk
from pokemon_box.pipeline import save_history

from test_history import (H2026, OFFICIAL, homura_listing_result, lounge_listing_result,
                          run_stores)
from test_history_bulk import FakeBook
from test_multi_shop import cells, master_row, workbook

HQ1 = "HISTORY_2027Q1_ID_0123456789abcdef"
Q1_TITLE = "BOX買取価格履歴_2027Q1"
WITH_Q1 = json.dumps({"2026下期": H2026, "2027Q1": HQ1})
ONLY_2026 = json.dumps({"2026下期": H2026})
LAST_MINUTE = datetime(2026, 12, 31, 14, 59, tzinfo=timezone.utc)   # 23:59 JST
NEW_YEAR = datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc)      # 2027-01-01 00:00 JST


class NotShared:
    """A file the service account cannot open (Sheets API answers 403)."""

    def metadata(self):
        raise RuntimeError("Sheets API HTTP 403: The caller does not have permission")


def _run(tmp, stores, run_id="49100000000"):
    client = workbook(master_row("ブラックボルト", "ブラックボルト"))
    run_stores(client, stores, tmp, run_id=run_id)
    return client


class BoundaryTests(unittest.TestCase):
    def test_2359_jst_goes_to_december_and_0000_jst_to_2027q1(self):
        for at, month, title in ((LAST_MINUTE, "2026-12", "BOX買取価格履歴_2026下期"),
                                 (NEW_YEAR, "2027-01", Q1_TITLE)):
            with self.subTest(at=at.isoformat()), tempfile.TemporaryDirectory() as tmp:
                _run(tmp, {"homura": homura_listing_result(at)})
                books = {H2026: FakeBook(), HQ1: FakeBook(Q1_TITLE)}
                state, _, result = save_history(Path(tmp), config=WITH_Q1, official_id=OFFICIAL,
                                                client_for=books.__getitem__, required=True,
                                                today=at)
                self.assertEqual((state, result["file"], result["month"]), ("saved", title, month))
                other = books[HQ1] if month == "2026-12" else books[H2026]
                self.assertEqual(other.sheets, {})                  # the other file untouched

    def test_a_run_crossing_midnight_stays_in_one_month_sheet(self):
        # First store at 23:59:50 JST, second at 00:00:20 JST: the whole run
        # (keys 実行ID-試行-行番号) belongs to the month of its first fetch.
        first = LAST_MINUTE.replace(second=50)
        second = NEW_YEAR.replace(second=20)
        with tempfile.TemporaryDirectory() as tmp:
            _run(tmp, {"homura": homura_listing_result(first),
                       "lounge": lounge_listing_result(second)})
            books = {H2026: FakeBook(), HQ1: FakeBook(Q1_TITLE)}
            state, _, result = save_history(Path(tmp), config=WITH_Q1, official_id=OFFICIAL,
                                            client_for=books.__getitem__, today=second)
        self.assertEqual((state, result["month"]), ("saved", "2026-12"))
        self.assertEqual(set(books[H2026].sheets), {"観測_2026-12", "実行記録_2026-12"})
        self.assertEqual(len(books[H2026].sheets["観測_2026-12"]) - 1, 4)   # 1 + 3 listings
        self.assertEqual(books[HQ1].sheets, {})


class UpcomingQ1Tests(unittest.TestCase):
    def check(self, config, books, today):
        return history.upcoming_warnings(config, official_id=OFFICIAL, month="2026-12",
                                         client_for=books.__getitem__, today=today)

    def test_the_q1_file_is_checked_from_12_18_jst(self):
        opened = []
        good = FakeBook(Q1_TITLE)
        books = {HQ1: good}

        class Counting(dict):
            def __getitem__(self, key):
                opened.append(key)
                return super().__getitem__(key)
        before = datetime(2026, 12, 17, 14, 59, tzinfo=timezone.utc)   # 12/17 23:59 JST
        self.assertEqual(self.check(WITH_Q1, Counting(books), before), [])
        self.assertEqual(opened, [])                                  # not opened yet
        start = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)    # 12/18 00:00 JST
        self.assertEqual(self.check(WITH_Q1, Counting(books), start), [])
        self.assertEqual(opened, [HQ1])                               # one metadata read

    def test_missing_misnamed_and_unshared_q1_are_warned(self):
        day = datetime(2026, 12, 20, 0, 7, tzinfo=timezone.utc)
        missing = self.check(ONLY_2026, {}, day)
        self.assertEqual(len(missing), 1)
        self.assertIn("未設定", missing[0])
        self.assertIn(Q1_TITLE, missing[0])                           # quarter name offered
        for title in ("BOX買取価格履歴_2027上期", "無題のスプレッドシート", "BOX買取価格履歴_2027Q1 "):
            with self.subTest(title=title):
                warning = self.check(WITH_Q1, {HQ1: FakeBook(title)}, day)
                self.assertEqual(len(warning), 1)
                self.assertIn("名前", warning[0])
                self.assertIn(Q1_TITLE, warning[0])
        unshared = self.check(WITH_Q1, {HQ1: NotShared()}, day)
        self.assertIn("共有", unshared[0])
        self.assertIn("2027-01-01", unshared[0])

    def test_broken_settings_are_warned_not_raised(self):
        day = datetime(2026, 12, 20, 0, 7, tzinfo=timezone.utc)
        for config in ('{"2026下期": "%s", "2027Q1": }' % H2026,            # JSON typo
                       json.dumps({"2026下期": H2026, "2027上期": HQ1,
                                   "2027Q1": "HISTORY_OTHER_ID_0123456789abcdef"})):  # overlap
            with self.subTest(config=config):
                warning = self.check(config, {}, day)
                self.assertEqual(len(warning), 1)
                self.assertIn("HISTORY_SPREADSHEETS", warning[0])


class JanuaryFailureTests(unittest.TestCase):
    """2027-01 run when 2027Q1 is missing / misnamed / not shared: the prices
    are published, the scheduled job fails, nothing is written anywhere, and
    the rows wait in history/ for the history-import mode."""

    def test_prices_publish_and_nothing_is_written(self):
        at = datetime(2027, 1, 1, 0, 7, tzinfo=timezone.utc)          # 09:07 JST
        cases = {"未設定": (ONLY_2026, lambda: FakeBook(Q1_TITLE), "2027上期"),
                 "名前違い": (WITH_Q1, lambda: FakeBook("BOX買取価格履歴_2027上期"), "ファイル名"),
                 "未共有": (WITH_Q1, NotShared, "403")}
        for name, (config, make, said) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                client = _run(tmp, {"homura": homura_listing_result(at)})
                books = {H2026: FakeBook(), HQ1: make()}
                state, detail, _ = save_history(Path(tmp), config=config, official_id=OFFICIAL,
                                                client_for=books.__getitem__, required=True,
                                                today=at)
                self.assertEqual(state, "error")
                self.assertIn(said, detail)
                self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19400)
                self.assertTrue(Path(tmp, "history", "observations.csv.gz").exists())
                self.assertEqual(books[H2026].sheets, {})
                if isinstance(books[HQ1], FakeBook):
                    self.assertEqual(books[HQ1].sheets, {})


class ImportAfterFixTests(unittest.TestCase):
    """End to end with fakes: the workflow's history-import step
    (``python3 -m pokemon_box.history_bulk --expect-runs … [--apply]
    history-import-source/*/``) on artifacts laid out as ``gh run download``
    leaves them, after 2027Q1 was set up late."""

    def _main(self, tmp, books, config, *args):
        sources = sorted(str(p) + "/" for p in Path(tmp, "history-import-source").iterdir())
        summary = Path(tmp, f"summary-{len(list(Path(tmp).glob('summary-*')))}.md")
        env = {"ACCESS_TOKEN": "test-token", "SPREADSHEET_ID": OFFICIAL,
               "HISTORY_SPREADSHEETS": config, "GITHUB_STEP_SUMMARY": str(summary)}
        argv = ["history_bulk", *args, *sources]
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(sys, "argv", argv), \
                unittest.mock.patch("pokemon_box.sheets.SheetsClient",
                                    lambda sheet_id, token: books[sheet_id]), \
                unittest.mock.patch("builtins.print"):
            code = history_bulk.main()
        return code, summary.read_text(encoding="utf-8")

    def test_january_runs_are_imported_once_after_q1_is_set(self):
        jan1 = datetime(2027, 1, 1, 0, 7, tzinfo=timezone.utc)
        jan2 = datetime(2027, 1, 1, 3, 7, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp, "history-import-source")
            for run_id, at in (("49100000001", jan1), ("49100000002", jan2)):
                folder = base / run_id                       # gh run download --dir <src>/<ID>
                _run(folder, {"homura": homura_listing_result(at),
                              "lounge": lounge_listing_result(at)}, run_id=run_id)
                # the scheduled run failed to save (2027Q1 not set yet)
                state, _, _ = save_history(folder, config=ONLY_2026, official_id=OFFICIAL,
                                           client_for=lambda _: FakeBook(), required=True,
                                           today=at)
                self.assertEqual(state, "error")
            ids = "49100000001,49100000002"

            # Still not set: the import stops before any write.
            books = {H2026: FakeBook(), HQ1: FakeBook(Q1_TITLE)}
            code, text = self._main(tmp, books, ONLY_2026, "--expect-runs", ids)
            self.assertEqual(code, 1)
            self.assertIn("2027上期", text)

            # Set up: the dry run plans 8 rows and writes nothing.
            code, text = self._main(tmp, books, WITH_Q1, "--expect-runs", ids)
            self.assertEqual(code, 0)
            self.assertIn("確認のみ", text)
            self.assertIn("追記する観測行：8行", text)
            self.assertEqual((books[HQ1].appends, books[HQ1].sheets), (0, {}))

            # Apply: written to 観測_2027-01 / 実行記録_2027-01 and read back.
            code, text = self._main(tmp, books, WITH_Q1, "--expect-runs", ids, "--apply")
            self.assertEqual(code, 0)
            self.assertIn("読み戻し確認：一致", text)
            self.assertEqual(set(books[HQ1].sheets), {"観測_2027-01", "実行記録_2027-01"})
            self.assertEqual(len(books[HQ1].keys("観測_")), 8)
            self.assertEqual(len(set(books[HQ1].keys("実行記録_"))), 4)    # 2 stores × 2 runs
            self.assertEqual(books[H2026].sheets, {})

            # Again: nothing more is written.
            before = books[HQ1].appends
            code, text = self._main(tmp, books, WITH_Q1, "--expect-runs", ids, "--apply")
            self.assertEqual(code, 0)
            self.assertEqual(books[HQ1].appends, before)
            self.assertIn("追記する観測行：0行", text)


if __name__ == "__main__":
    unittest.main()
