"""Local history rows reach the import job through a restricted staging
spreadsheet, never through the public repository."""
import csv
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pokemon_box import history, history_bulk, history_staging

from test_history import H2026, OFFICIAL, homura_listing_result, lounge_listing_result, run_stores
from test_history_bulk import FakeBook, as_sheet_rows
from test_multi_shop import master_row, workbook

STAGING = "1StagingSheetIdForTestsOnly0000000000000"
CONFIG = json.dumps({"2026下期": H2026})


class FakeStaging:
    """A CSV uploaded to Drive and converted: one text cell per line."""

    def __init__(self, lines):
        self.cells = [[line] for line in lines]

    def metadata(self):
        return {"properties": {"title": "local_rows"},
                "sheets": [{"properties": {"title": "local_rows"}}]}

    def get_values(self, range_a1):
        assert range_a1 == "'local_rows'!A1:A", range_a1
        return self.cells


def local_folders(tmp):
    client = workbook(master_row("ブラックボルト", "ブラックボルト"))
    folders = []
    for n, run_id in enumerate(("local-20261211T075524Z", "local-20261211T083837Z")):
        out = Path(tmp, run_id)
        run_stores(client, {"homura": homura_listing_result(), "lounge": lounge_listing_result()},
                   out, run_id=run_id)
        observations, runs = history.load_csv(out / "history")
        for row in observations + runs:   # each local run has its own fetch time
            for key in ("observed_at", "fetched_at", "run_at"):
                if row.get(key):
                    row[key] = row[key][:11] + f"1{6 + n}:55:24+09:00"
        for row in runs:
            row["mode"] = "local-read-only"
        history._write_csv(out / "history", observations, runs)
        folders.append(out / "history")
    return folders


class EncodeTests(unittest.TestCase):
    def test_round_trip_through_a_csv_file_keeps_every_value_and_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            folders = local_folders(tmp)
            out = Path(tmp, "local_rows.csv")
            with mock.patch("sys.argv", ["x", *map(str, folders), "--out", str(out)]), \
                    mock.patch("builtins.print"):
                history_staging.main()
            with out.open(encoding="utf-8", newline="") as handle:
                cells = [row[0] for row in csv.reader(handle)]
            observations, runs = history_staging.decode(cells)
            expected = [history.load_csv(f) for f in folders]
        self.assertTrue(all(re.fullmatch(r"PBH1M?:[A-Za-z0-9_=-]+", c) for c in cells))
        self.assertEqual(observations, [o for e in expected for o in e[0]])
        self.assertEqual(runs, [r for e in expected for r in e[1]])
        self.assertIsInstance(observations[0]["price"], int)   # numbers stay numbers
        self.assertIsInstance(observations[0]["raw_price"], str)   # 原価格 stays text

    def test_only_local_runs_and_an_intact_file_are_accepted(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result()}, tmp, run_id="48966573974")
            with self.assertRaises(history_staging.StagingError):
                history_staging.encode([Path(tmp, "history")])
            lines = history_staging.encode(local_folders(tmp))
        decode = history_staging.decode
        for broken in (lines[1:],                                   # no manifest
                       lines[:-1],                                  # a line lost
                       lines[:2] + lines[3:] + lines[2:3],          # reordered
                       lines[:1] + [lines[1][:-4] + "AAAA"] + lines[2:],   # altered
                       lines + lines[1:2]):                         # a line twice
            with self.assertRaises(history_staging.StagingError):
                decode(broken)
        self.assertEqual(len(decode(lines + ["", ""])[0]), len(decode(lines)[0]))  # blank rows


class ImportTests(unittest.TestCase):
    def run_it(self, book, lines, *, apply=True, sheet_id=STAGING):
        clients = {H2026: book, sheet_id: FakeStaging(lines)}
        units, problems = history_bulk.load_staging(sheet_id, config=CONFIG, official_id=OFFICIAL,
                                                    client_for=clients.__getitem__)
        report = history_bulk.run_import(units, config=CONFIG, official_id=OFFICIAL,
                                         client_for=clients.__getitem__, apply=apply,
                                         problems=history_bulk.source_problems("", units, []) + problems)
        return units, report

    def test_staged_local_rows_are_imported_once_with_their_class_and_trial_rows_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = history_staging.encode(local_folders(tmp))
        book = FakeBook()
        observations, _ = history_staging.decode(lines)
        trial = observations[:3]                       # the 20-row trial of 2026-12-12
        book.add("観測_2026-12", history.OBS_HEADER, as_sheet_rows(None, history.OBS_COLUMNS, trial))
        units, first = self.run_it(book, lines)
        self.assertEqual([u.how for u in units], [history_bulk.STAGING_HOW] * 2)
        self.assertEqual(first["problems"], [])
        self.assertTrue(first["verify"]["ok"])
        self.assertEqual(first["written"]["observations"], len(observations) - 3)
        self.assertEqual(set(first["classes"]), {"ローカル取得"})
        _, again = self.run_it(book, lines)
        self.assertEqual((again["written"], again["problems"]),
                         ({"observations": 0, "store_runs": 0}, []))
        self.assertEqual(len(book.keys("観測_")), len(observations))

    def test_a_staged_fetch_already_saved_under_an_artifact_run_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            lines = history_staging.encode(local_folders(tmp))
        observations, runs = history_staging.decode(lines)
        first_run = observations[0]["run_id"]
        artifact = [dict(o, run_id="48741062611", source_kind="取込（取得時の照合）")
                    for o in observations if o["run_id"] == first_run and o["store_id"] == "homura"]
        book = FakeBook()
        book.add("観測_2026-12", history.OBS_HEADER, as_sheet_rows(None, history.OBS_COLUMNS, artifact))
        _, report = self.run_it(book, lines)
        self.assertEqual(report["problems"], [])
        entry = next(r for r in report["runs"] if r["run_id"] == first_run)
        self.assertTrue(any("48741062611" in s for s in entry["skipped_stores"]))
        self.assertTrue(report["verify"]["ok"])

    def test_the_official_or_a_history_file_is_never_read_as_staging(self):
        for sheet_id in (OFFICIAL, H2026, "short"):
            units, problems = history_bulk.load_staging(sheet_id, config=CONFIG, official_id=OFFICIAL,
                                                        client_for=lambda _: FakeStaging([]))
            self.assertEqual(units, [])
            self.assertEqual(len(problems), 1)
        units, problems = history_bulk.load_staging(STAGING, config=CONFIG, official_id=OFFICIAL,
                                                    client_for=lambda _: FakeStaging(["x"]))
        self.assertTrue(problems and "読めません" in problems[0])


class WorkflowTests(unittest.TestCase):
    def test_the_staging_id_reaches_the_job_through_env_only(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/sheets-test.yml"
                ).read_text(encoding="utf-8")
        self.assertIn("IMPORT_STAGING_SHEET: ${{ inputs.import_staging_sheet }}", text)
        self.assertNotRegex(text, r"run:.*\$\{\{ inputs.import_staging_sheet")
        self.assertIn('--staging-sheet "$IMPORT_STAGING_SHEET"', text)
        # no artifact or upload of the staged rows
        self.assertNotIn("local_rows", text)


if __name__ == "__main__":
    unittest.main()
