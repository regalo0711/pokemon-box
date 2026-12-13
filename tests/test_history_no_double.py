"""History rows are never written twice on new writes (real append path).

Every case goes through ``pipeline.save_history`` -> ``history.publish`` ->
``history.append`` with the run's saved CSV, the way the workflow and the
recovery command call it.  Rows found doubled (e.g. pasted by hand) are only
reported; nothing is deleted or rewritten.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pokemon_box import history
from pokemon_box.pipeline import save_history

from test_history import (CONFIG, OFFICIAL, TODAY, FakeHistorySheet, homura_listing_result,
                          lounge_listing_result, run_stores)
from test_multi_shop import master_row, workbook


class LosingSheet(FakeHistorySheet):
    """The write lands, then the response is lost, on the given append calls
    (0-based), as with a timeout after Google has stored the rows."""

    def __init__(self, lose_on=()):
        super().__init__()
        self.lose_on = set(lose_on)
        self.calls = 0

    def append_values(self, range_a1, values):
        n = self.calls
        self.calls += 1
        super().append_values(range_a1, values)
        if n in self.lose_on:
            raise TimeoutError("response lost after the rows were written")
        return {}


def keys(sheet, prefix, third):
    return [(r["実行ID"], r["試行番号"], r[third]) for r in sheet.rows(prefix)]


class NoDoubleWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        run_stores(client, {"homura": homura_listing_result(),
                            "lounge": lounge_listing_result()}, self.tmp.name)

    def save(self, sheet):
        return save_history(self.folder, config=CONFIG, official_id=OFFICIAL,
                            client_for=lambda _: sheet, today=TODAY)

    def assert_once(self, sheet):
        obs = keys(sheet, "観測_", "行番号")
        runs = keys(sheet, "実行記録_", "店舗ID")
        self.assertEqual(len(obs), len(set(obs)))
        self.assertEqual(len(runs), len(set(runs)))
        self.assertEqual(len(obs), 4)
        self.assertEqual(len(runs), 2)

    def test_lost_response_on_the_observations_then_a_retry(self):
        sheet = LosingSheet(lose_on={0})
        state, detail, _ = self.save(sheet)
        self.assertEqual(state, "error")
        self.assertIn("TimeoutError", detail)
        state, _, result = self.save(sheet)  # recovery with the same run ID/attempt
        self.assertEqual(state, "saved")
        self.assertEqual((result["appended"], result["already_present"],
                          result["store_runs_appended"]), (0, 4, 2))
        self.assert_once(sheet)

    def test_lost_response_on_the_run_records_then_a_retry(self):
        sheet = LosingSheet(lose_on={1})  # observations fine, 実行記録 lost
        self.assertEqual(self.save(sheet)[0], "error")
        state, _, result = self.save(sheet)
        self.assertEqual((state, result["appended"], result["store_runs_appended"]),
                         ("saved", 0, 0))
        self.assert_once(sheet)

    def test_lost_response_in_the_middle_of_chunked_observations(self):
        sheet = LosingSheet(lose_on={0})
        with mock.patch.object(history, "APPEND_CHUNK", 3):
            self.assertEqual(self.save(sheet)[0], "error")  # chunk 1 stored, reply lost
            state, _, result = self.save(sheet)
        self.assertEqual((state, result["appended"], result["already_present"]),
                         ("saved", 1, 3))
        self.assert_once(sheet)

    def test_a_second_run_with_the_same_run_id_and_attempt_adds_nothing(self):
        sheet = FakeHistorySheet()
        self.assertEqual(self.save(sheet)[0], "saved")
        # The job repeated with the same run ID/attempt (e.g. the step run
        # again by hand): its rows are new data for the same keys -> not written.
        with tempfile.TemporaryDirectory() as tmp:
            client = workbook(master_row("ブラックボルト", "ブラックボルト"))
            run_stores(client, {"homura": homura_listing_result(price=19999),
                                "lounge": lounge_listing_result(price=20001)}, tmp)
            state, _, result = save_history(Path(tmp), config=CONFIG, official_id=OFFICIAL,
                                            client_for=lambda _: sheet, today=TODAY)
        self.assertEqual((state, result["appended"], result["store_runs_appended"]),
                         ("saved", 0, 0))
        self.assert_once(sheet)
        self.assertNotIn(19999, [r["採用価格"] for r in sheet.rows("観測_")])

    def test_three_retries_never_add_a_row(self):
        sheet = FakeHistorySheet()
        for _ in range(3):
            self.assertEqual(self.save(sheet)[0], "saved")
        self.assert_once(sheet)

    def test_doubled_run_records_are_warned_even_when_nothing_is_appended(self):
        sheet = FakeHistorySheet()
        self.save(sheet)
        name = next(n for n in sheet.sheets if n.startswith("実行記録_"))
        sheet.sheets[name].append(list(sheet.sheets[name][1]))  # pasted twice by hand
        before = [list(r) for r in sheet.sheets[name]]
        state, _, result = self.save(sheet)
        self.assertEqual((state, result["appended"], result["store_runs_appended"]),
                         ("saved", 0, 0))
        self.assertTrue(any("実行記録_" in w and "2回以上" in w for w in result["warnings"]))
        self.assertEqual(sheet.sheets[name], before)  # never deleted

    def test_doubled_observations_are_warned_and_kept(self):
        sheet = FakeHistorySheet()
        self.save(sheet)
        name = next(n for n in sheet.sheets if n.startswith("観測_"))
        sheet.sheets[name].append(list(sheet.sheets[name][2]))
        before = [list(r) for r in sheet.sheets[name]]
        state, _, result = self.save(sheet)
        self.assertEqual((state, result["appended"]), ("saved", 0))
        self.assertTrue(any("観測_" in w and "2回以上" in w for w in result["warnings"]))
        self.assertEqual(sheet.sheets[name], before)


if __name__ == "__main__":
    unittest.main()
