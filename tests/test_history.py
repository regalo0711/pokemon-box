"""Price history: rows of what was fetched, appended once per run, safely."""
import gzip
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collectors.common import CollectionResult, RawListing, raw_from_record, TARGET_BOX, PACK
from collectors.hokusai import HokusaiCollector
from collectors.masai import store_updated
from pokemon_box import history, history_import, pipeline
from pokemon_box.models import FetchStatus
from pokemon_box.pipeline import run_all, save_history

from test_multi_shop import FakeCollector, T2, cells, master_row, rec, workbook

OFFICIAL = "OFFICIAL_SHEET_ID_0123456789abcdef"
H2026 = "HISTORY_2026H2_ID_0123456789abcdef"
H2027 = "HISTORY_2027H1_ID_0123456789abcdef"
CONFIG = json.dumps({"2026下期": H2026, "2027上期": H2027})
TODAY = datetime(2026, 12, 11, 12, tzinfo=history.JST)


class FakeHistorySheet:
    """The parts of the Sheets API the history uses, with failure injection."""

    def __init__(self, title="BOX買取価格履歴_2026下期", *, fail_appends_after=None,
                 lose_response_once=False):
        self.title = title
        self.sheets: dict[str, list[list]] = {"シート1": []}
        self.grid = {"シート1": (1000, 26)}
        self.fail_appends_after = fail_appends_after
        self.lose_response_once = lose_response_once
        self.appends = 0

    def metadata(self):
        return {"properties": {"title": self.title}, "sheets": [
            {"properties": {"title": name, "gridProperties": {
                "rowCount": self.grid[name][0], "columnCount": self.grid[name][1]}}}
            for name in self.sheets]}

    def get_values(self, range_a1, render="UNFORMATTED_VALUE"):
        name, cells_ = range_a1.split("!")
        rows = self.sheets[name.strip("'")]
        if cells_ == "1:1":
            return rows[:1]
        return [r[:3] for r in rows[1:]]

    def batch_update(self, requests):
        for request in requests:
            props = request["addSheet"]["properties"]
            grid = props["gridProperties"]
            if grid.get("frozenRowCount", 0) >= grid["rowCount"]:
                # Real API: "You can't freeze all visible rows on the sheet."
                raise RuntimeError("Sheets API HTTP 400: can't freeze all visible rows")
            self.sheets[props["title"]] = []
            self.grid[props["title"]] = (grid["rowCount"], grid["columnCount"])
        return {}

    def update_values(self, range_a1, values):
        name = range_a1.split("!")[0].strip("'")
        self.sheets[name][:1] = [list(values[0])]
        return {}

    def append_values(self, range_a1, values):
        if self.fail_appends_after is not None and self.appends >= self.fail_appends_after:
            raise RuntimeError("Sheets API HTTP 503")
        self.appends += 1
        name = range_a1.split("!")[0].strip("'")
        self.sheets[name] += [list(v) for v in values]
        rows, cols = self.grid[name]
        self.grid[name] = (rows + len(values), cols)
        if self.lose_response_once:
            self.lose_response_once = False
            raise TimeoutError("response lost after the rows were written")
        return {}

    def rows(self, prefix):
        name = next(n for n in self.sheets if n.startswith(prefix))
        header, *body = self.sheets[name]
        return [dict(zip(header, row)) for row in body]


def lounge_listing_result(at=T2, price=19500):
    plain = rec("lounge", "ブラックボルト", "未開封", price, at=at)
    unknown = rec("lounge", "未知の新弾", "未開封", 8000, at=at)
    raw = [raw_from_record(plain, str(price), store_item_id="pid-1"),
           raw_from_record(unknown, "8000", store_item_id="pid-2"),
           RawListing("lounge", "ブラックボルト（パック）", "300", "未開封",
                      "https://lounge.example/p", at, PACK, note="パック",
                      store_item_id="pid-3")]
    return CollectionResult([plain, unknown], {"未開封": 2}, at, {}, raw)


def homura_listing_result(at=T2, price=19400):
    first = rec("homura", "ブラックボルト", "シュリンクあり", price, at=at)
    return CollectionResult([first], {"シュリンクあり": 1, "シュリンクなし": 0}, at, {},
                            [raw_from_record(first, price, store_item_id="777")])


def run_stores(client, results, tmp, run_id="100", attempt="1", errors=None):
    fakes = {k: FakeCollector(v) for k, v in results.items()}
    fakes.update({k: FakeCollector(error=e) for k, e in (errors or {}).items()})
    return run_all(client, only=tuple(fakes), factory=lambda s: fakes[s.shop_id],
                   now=lambda: T2, raw_dir=Path(tmp),
                   run_info={"run_id": run_id, "run_attempt": attempt, "mode": "publish"})


def saved(tmp):
    return history.load_csv(Path(tmp) / "history")


class BuildTests(unittest.TestCase):
    def test_every_listing_is_one_row_with_the_published_raw_values(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result(),
                                "lounge": lounge_listing_result()}, tmp)
            observations, runs = saved(tmp)
        self.assertEqual([o["seq"] for o in observations], [1, 2, 3, 4])
        homura, plain, unknown, pack = observations
        self.assertEqual((homura["store_item_id"], homura["raw_price"], homura["price"],
                          homura["comparable"], homura["group"]),
                         ("777", "19400", 19400, 1, "シュリンクあり"))
        self.assertEqual(homura["observed_at"], "2026-12-11T09:00:00+09:00")  # JST
        self.assertEqual(homura["store_updated_at"], "")  # the store shows none
        self.assertTrue(homura["product_id"].startswith("homura-"))
        self.assertEqual((plain["raw_condition"], plain["group"]), ("未開封", "シュリンクあり"))
        # Unmatched: kept with everything needed to match it later, never compared.
        self.assertEqual((unknown["product_id"], unknown["match"], unknown["comparable"],
                          unknown["raw_name"], unknown["store_item_id"], unknown["price"]),
                         ("", "未照合", 0, "未知の新弾", "pid-2", 8000))
        self.assertEqual((pack["category"], pack["match"], pack["comparable"], pack["price"]),
                         (PACK, history.NOT_TARGET, 0, ""))
        by_store = {r["store_id"]: r for r in runs}
        self.assertEqual((by_store["lounge"]["listings"], by_store["lounge"]["valid"],
                          by_store["lounge"]["unmatched"], by_store["lounge"]["rows"]),
                         (3, 1, 1, 3))
        self.assertEqual(by_store["homura"]["run_attempt"], 1)

    def test_unchanged_prices_are_observed_again_in_the_next_run(self):
        sheet = FakeHistorySheet()
        for run_id in ("100", "101"):
            client = workbook(master_row("ブラックボルト", "ブラックボルト"))
            with tempfile.TemporaryDirectory() as tmp:
                run_stores(client, {"homura": homura_listing_result()}, tmp, run_id=run_id)
                history.append(sheet, *saved(tmp), expected_title=sheet.title, month="2026-12")
        rows = sheet.rows("観測_")
        self.assertEqual([(r["実行ID"], r["採用価格"]) for r in rows],
                         [("100", 19400), ("101", 19400)])

    def test_a_failed_store_has_no_observations_and_keeps_its_reason(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result()}, tmp)
            client_cells = cells(client, "ブラックボルト")
            self.assertEqual(client_cells["homura_first_price"], 19400)
            # Next run: ホムラ fails.  The sheet keeps 19,400 (previous price) …
            run_stores(client, {}, tmp, run_id="101",
                       errors={"homura": RuntimeError("site down")})
            self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19400)
            observations, runs = saved(tmp)
        # … but the history never records it as observed in run 101.
        self.assertEqual(observations, [])
        self.assertEqual(runs[0]["state"], "error")
        self.assertIn("site down", runs[0]["errors"])
        self.assertEqual(runs[0]["rows"], 0)

    def test_a_scope_failure_is_recorded_with_the_rows_that_were_fetched(self):
        result = homura_listing_result()
        result = CollectionResult(result.records, result.counts, T2,
                                  {"シュリンクなし": "pagination changed"}, result.raw)
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": result}, tmp)
            observations, runs = saved(tmp)
        self.assertEqual(len(observations), 1)
        self.assertEqual(runs[0]["state"], "warning")
        self.assertIn("シュリンクなし: pagination changed", runs[0]["errors"])

    def test_history_is_kept_unmatched_when_publishing_stops(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        client.grids["商品マスタ"].append(list(client.grids["商品マスタ"][1]))  # broken master
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                run_stores(client, {"homura": homura_listing_result()}, tmp)
            observations, _ = saved(tmp)
        self.assertEqual(observations[0]["match"], history.NOT_MATCHED_YET)
        self.assertEqual((observations[0]["product_id"], observations[0]["comparable"]), ("", 0))

    def test_store_update_times_keep_the_shown_precision(self):
        self.assertEqual(store_updated('<p>2026/12/10 13:58<!-- --> 現在</p>'),
                         ("2026-12-10T13:58+09:00", "2026/12/10 13:58 現在"))
        self.assertEqual(store_updated("<p>更新時刻の表示なし</p>"), ("", ""))
        two = "<p>2026/12/10 13:58 現在</p><p>2026/12/11 09:00 現在</p>"
        self.assertEqual(store_updated(two), ("", ""))  # ambiguous: not guessed
        fixture = Path(__file__).parent / "fixtures" / "hokusai"
        page = next(fixture.glob("*.html")).read_text(encoding="utf-8")

        class Fetcher:
            def get_text(self, url):
                return page
        result = HokusaiCollector(Fetcher()).collect_with_report()
        self.assertRegex(result.store_updated_at, r"^\d{4}-\d{2}-\d{2}$")  # a date, no time
        self.assertTrue(result.store_updated_text.endswith("更新"))

    def test_csv_round_trip_and_collected_json_keep_ids_and_update_times(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        result = homura_listing_result()
        result = CollectionResult(result.records, result.counts, T2, {}, result.raw,
                                  "2026-12-11T08:55+09:00", "2026/12/11 08:55 現在")
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": result}, tmp)
            raw = gzip.decompress((Path(tmp) / "history/observations.csv.gz").read_bytes())
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(raw.decode("utf-8-sig").splitlines()[0].split(","), history.OBS_HEADER)
            observations, runs = saved(tmp)
            document = json.loads((Path(tmp) / "raw/collected.json").read_text(encoding="utf-8"))
        self.assertEqual(observations[0]["store_updated_at"], "2026-12-11T08:55+09:00")
        self.assertNotEqual(observations[0]["store_updated_at"], observations[0]["observed_at"])
        self.assertEqual(runs[0]["store_updated_text"], "2026/12/11 08:55 現在")
        store = document["stores"]["homura"]
        self.assertEqual((store["store_updated_at"], store["listings"][0]["store_item_id"]),
                         ("2026-12-11T08:55+09:00", "777"))


def one_run(run_id="100", attempt="1", at=T2):
    client = workbook(master_row("ブラックボルト", "ブラックボルト"))
    with tempfile.TemporaryDirectory() as tmp:
        run_stores(client, {"homura": homura_listing_result(at),
                            "lounge": lounge_listing_result(at)}, tmp, run_id, attempt)
        return saved(tmp)


class AppendTests(unittest.TestCase):
    def test_new_month_sheets_are_exactly_as_wide_as_the_columns(self):
        sheet = FakeHistorySheet()
        result = history.append(sheet, *one_run(), expected_title=sheet.title, month="2026-12")
        self.assertEqual((result.appended, result.already_present, result.run_rows_appended),
                         (4, 0, 2))
        # Heading + one spare row (Sheets cannot freeze every row) + appended rows.
        self.assertEqual(sheet.grid["観測_2026-12"], (6, len(history.OBS_HEADER)))
        self.assertEqual(sheet.grid["実行記録_2026-12"], (4, len(history.RUN_HEADER)))
        self.assertEqual(sheet.sheets["観測_2026-12"][0], history.OBS_HEADER)

    def test_writing_the_same_run_again_adds_nothing(self):
        sheet = FakeHistorySheet()
        rows = one_run()
        history.append(sheet, *rows, expected_title=sheet.title, month="2026-12")
        again = history.append(sheet, *rows, expected_title=sheet.title, month="2026-12")
        self.assertEqual((again.appended, again.already_present, again.run_rows_appended),
                         (0, 4, 0))
        self.assertEqual(len(sheet.rows("観測_")), 4)
        self.assertEqual(len(sheet.rows("実行記録_")), 2)

    def test_a_new_attempt_is_a_new_observation_not_a_duplicate(self):
        sheet = FakeHistorySheet()
        history.append(sheet, *one_run(attempt="1"), expected_title=sheet.title, month="2026-12")
        history.append(sheet, *one_run(attempt="2", at=T2 + timedelta(minutes=5)),
                       expected_title=sheet.title, month="2026-12")
        rows = sheet.rows("観測_")
        self.assertEqual(sorted({(r["試行番号"], r["取得日時"]) for r in rows}),
                         [(1, "2026-12-11T09:00:00+09:00"), (2, "2026-12-11T09:05:00+09:00")])

    def test_a_retry_after_a_partial_write_completes_without_duplicates(self):
        observations, runs = one_run()
        sheet = FakeHistorySheet(fail_appends_after=1)
        with unittest.mock.patch.object(history, "APPEND_CHUNK", 3):
            with self.assertRaises(RuntimeError):  # 3 of 4 rows written, then an outage
                history.append(sheet, observations, runs, expected_title=sheet.title,
                               month="2026-12")
            self.assertEqual(len(sheet.rows("観測_")), 3)
            sheet.fail_appends_after = None
            result = history.append(sheet, observations, runs, expected_title=sheet.title,
                                    month="2026-12")
        self.assertEqual((result.appended, result.already_present), (1, 3))
        self.assertEqual(sorted(r["行番号"] for r in sheet.rows("観測_")), [1, 2, 3, 4])

    def test_a_lost_response_is_retried_without_duplicates(self):
        observations, runs = one_run()
        sheet = FakeHistorySheet(lose_response_once=True)
        with self.assertRaises(TimeoutError):
            history.append(sheet, observations, runs, expected_title=sheet.title, month="2026-12")
        history.append(sheet, observations, runs, expected_title=sheet.title, month="2026-12")
        self.assertEqual(len(sheet.rows("観測_")), 4)

    def test_wrong_destinations_are_refused_before_any_write(self):
        rows = one_run()
        wrong = FakeHistorySheet(title="Github自動取得データ")
        with self.assertRaises(history.HistoryDestinationError):
            history.append(wrong, *rows, expected_title="BOX買取価格履歴_2026下期", month="2026-12")
        self.assertEqual(set(wrong.sheets), {"シート1"})
        with self.assertRaises(history.HistoryDestinationError):
            history.destinations(json.dumps({"2026下期": OFFICIAL}), official_id=OFFICIAL)
        with self.assertRaises(history.HistoryDestinationError):
            history.destinations(json.dumps({"2026年": H2026}), official_id=OFFICIAL)
        with self.assertRaises(history.HistoryDestinationError):
            history.destinations(json.dumps({"2026下期": H2026, "2027上期": H2026}),
                                 official_id=OFFICIAL)

    def test_a_sheet_with_other_columns_is_not_written(self):
        sheet = FakeHistorySheet()
        sheet.sheets["観測_2026-12"] = [["実行ID", "別の列"]]
        sheet.grid["観測_2026-12"] = (1, len(history.OBS_HEADER))
        with self.assertRaises(history.HistoryStructureError):
            history.append(sheet, *one_run(), expected_title=sheet.title, month="2026-12")
        self.assertEqual(sheet.sheets["観測_2026-12"], [["実行ID", "別の列"]])

    def test_cell_use_is_warned_and_writing_stops_before_the_limit(self):
        sheet = FakeHistorySheet()
        sheet.grid["シート1"] = (700_000, 21)  # 14.7M cells
        result = history.append(sheet, *one_run(), expected_title=sheet.title, month="2026-12")
        self.assertTrue(result.warnings and result.warnings[0].startswith("注意"))
        sheet.grid["シート1"] = (905_000, 21)  # 19.0M cells
        with self.assertRaises(history.HistoryCapacityError):
            history.append(sheet, *one_run("101"), expected_title=sheet.title, month="2026-12")

    def test_months_and_half_years_choose_their_own_sheet_and_file(self):
        self.assertEqual([history.period_of(m) for m in ("2026-12", "2027-01", "2027-06", "2027-07")],
                         ["2026下期", "2027上期", "2027上期", "2027下期"])
        files = {H2026: FakeHistorySheet(), H2027: FakeHistorySheet("BOX買取価格履歴_2027上期")}
        for at in (datetime(2026, 11, 30, 10, tzinfo=timezone.utc),   # 19:00 JST 11/30
                   datetime(2026, 12, 31, 10, tzinfo=timezone.utc),
                   datetime(2027, 1, 1, 0, 7, tzinfo=timezone.utc)):  # 09:07 JST 1/1
            client = workbook(master_row("ブラックボルト", "ブラックボルト"))
            with tempfile.TemporaryDirectory() as tmp:
                run_stores(client, {"homura": homura_listing_result(at)}, tmp,
                           run_id=at.strftime("%m%d"))
                history.publish(Path(tmp) / "history", config=CONFIG, official_id=OFFICIAL,
                                client_for=files.__getitem__, today=at)
        self.assertEqual(sorted(files[H2026].sheets),
                         ["シート1", "実行記録_2026-11", "実行記録_2026-12",
                          "観測_2026-11", "観測_2026-12"])
        self.assertEqual(sorted(files[H2027].sheets), ["シート1", "実行記録_2027-01", "観測_2027-01"])

    def test_quarters_can_replace_half_years_by_settings_only(self):
        table = history.destinations(json.dumps({"2026下期": H2026, "2027Q1": H2027,
                                                 "2027Q2": "HISTORY_2027Q2_ID_0123456789abcd"}),
                                     official_id=OFFICIAL)
        self.assertEqual([history.period_for(table, m) for m in ("2026-12", "2027-03", "2027-04")],
                         ["2026下期", "2027Q1", "2027Q2"])
        with self.assertRaisesRegex(history.HistoryDestinationError, "同じ月"):
            history.destinations(json.dumps({"2027上期": H2026, "2027Q2": H2027}),
                                 official_id=OFFICIAL)
        files = {H2027: FakeHistorySheet("BOX買取価格履歴_2027Q1")}
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        at = datetime(2027, 2, 1, 0, 7, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result(at)}, tmp)
            result = history.publish(Path(tmp) / "history", config=json.dumps(
                {"2027Q1": H2027}), official_id=OFFICIAL, client_for=files.__getitem__, today=at)
        self.assertEqual(result["file"], "BOX買取価格履歴_2027Q1")

    def test_a_missing_next_half_year_is_warned_two_weeks_ahead(self):
        table = {"2026下期": H2026}
        self.assertIn("2027上期", history.next_period_warning(
            table, "2026-12", datetime(2026, 12, 20, tzinfo=history.JST)))
        self.assertEqual(history.next_period_warning(
            table, "2026-12", datetime(2026, 12, 1, tzinfo=history.JST)), "")
        with tempfile.TemporaryDirectory() as tmp:
            client = workbook(master_row("ブラックボルト", "ブラックボルト"))
            at = datetime(2027, 1, 1, 0, 7, tzinfo=timezone.utc)
            run_stores(client, {"homura": homura_listing_result(at)}, tmp)
            with self.assertRaisesRegex(history.HistoryDestinationError, "2027上期"):
                history.publish(Path(tmp) / "history", config=json.dumps(table),
                                official_id=OFFICIAL, client_for=lambda _: FakeHistorySheet())


class PublishStepTests(unittest.TestCase):
    def test_a_history_failure_leaves_the_published_prices_in_place(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result()}, tmp)
            broken = FakeHistorySheet(fail_appends_after=0)
            state, detail, _ = save_history(Path(tmp), config=CONFIG, official_id=OFFICIAL,
                                            client_for=lambda _: broken, today=TODAY)
            self.assertEqual(state, "error")
            self.assertIn("503", detail)
            self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19400)
            self.assertTrue((Path(tmp) / "history/observations.csv.gz").exists())  # recoverable
            # Recovery from the saved CSV: the same rows, once.
            good = FakeHistorySheet()
            state, _, result = save_history(Path(tmp), config=CONFIG, official_id=OFFICIAL,
                                            client_for=lambda _: good, today=TODAY)
            self.assertEqual((state, result["appended"]), ("saved", 1))

    def test_an_unset_destination_is_a_warning_by_hand_and_an_error_when_scheduled(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(save_history(Path(tmp), config="", official_id=OFFICIAL,
                                          client_for=None)[0], "skipped")
            self.assertEqual(save_history(Path(tmp), config="", official_id=OFFICIAL,
                                          client_for=None, required=True)[0], "error")

    def test_the_result_is_logged_in_the_summary_and_settings_log(self):
        client = workbook()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.md"
            with unittest.mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(path)}):
                pipeline.report_history("error", "Sheets API HTTP 403", {}, client)
            text = path.read_text(encoding="utf-8")
        self.assertIn("## 価格履歴", text)
        self.assertIn("最新価格の反映は完了", text)
        log = [row for row in client.grids["設定・ログ"] if "価格履歴" in row]
        self.assertEqual(log[-1][3:6], ["error", 0, "Sheets API HTTP 403"])


class ImportTests(unittest.TestCase):
    def test_saved_runs_are_imported_once_with_their_own_times(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            first, copy, out = Path(tmp, "a"), Path(tmp, "b"), Path(tmp, "out")
            run_stores(client, {"homura": homura_listing_result(),
                                "lounge": lounge_listing_result()}, first)
            import shutil
            shutil.copytree(first, copy)  # the same fetch saved twice (artifact + local)
            (first / "history").rename(Path(tmp, "live-history"))
            report = history_import.import_runs([first, copy], out)
            observations, runs = history.load_csv(out / "100" / "history")
            live, _ = history.load_csv(Path(tmp, "live-history"))
        self.assertEqual(len(report["imported"]), 1)
        self.assertEqual({s["reason"] for s in report["skipped"]},
                         {"同じ取得結果を取込済み（同一の取得日時）"})
        self.assertEqual({o["source_kind"] for o in observations}, {history_import.AT_THE_TIME})
        # Same rows as the live record of that run, apart from the kind.
        strip = lambda rows: [{k: v for k, v in r.items() if k != "source_kind"} for r in rows]  # noqa
        self.assertEqual(strip(observations), strip(live))
        self.assertEqual(observations[0]["observed_at"], "2026-12-11T09:00:00+09:00")

    def test_an_artifact_zip_is_read_with_the_run_id_of_its_folder(self):
        import shutil
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp, "collected-data")
            run_stores(client, {"homura": homura_listing_result()}, data, run_id="")
            document = json.loads((data / "raw/collected.json").read_text(encoding="utf-8"))
            document["run"].pop("run_id", None)  # older artifacts may not carry it
            (data / "raw/collected.json").write_text(json.dumps(document), encoding="utf-8")
            folder = Path(tmp, "artifacts", "48741062611")
            folder.mkdir(parents=True)
            shutil.make_archive(str(folder / "collected-data"), "zip", data)
            report = history_import.import_runs([folder / "collected-data.zip"], Path(tmp, "out"))
            observations, _ = history.load_csv(Path(tmp, "out", "48741062611", "history"))
        self.assertEqual(report["imported"][0]["run_id"], "48741062611")
        self.assertEqual(observations[0]["source_kind"], history_import.AT_THE_TIME)

    def test_rows_without_a_fetch_time_are_not_imported(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "x", "raw")
            folder.mkdir(parents=True)
            (folder / "collected.json").write_text(json.dumps({"run": {}, "stores": {
                "homura": {"state": "success", "listings": [], "fetched_at": ""}}}))
            report = history_import.import_runs([folder.parent], Path(tmp, "out"))
        self.assertEqual(report["imported"], [])
        self.assertTrue(report["skipped"])


class ScheduleTests(unittest.TestCase):
    def test_runs_at_09_12_15_19_jst_only(self):
        import re
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/sheets-test.yml"
                    ).read_text(encoding="utf-8")
        crons = re.findall(r"- cron: '([^']+)'", workflow)
        if not crons:
            self.skipTest("schedule not added in this commit")
        self.assertEqual(crons, ["7 0,3,6,10 * * *"])
        minute, hours, *_ = crons[0].split()
        jst = sorted(((int(h) + 9) % 24, int(minute)) for h in hours.split(","))
        self.assertEqual(jst, [(9, 7), (12, 7), (15, 7), (19, 7)])
        self.assertFalse({0, 4, 21} & {h for h, _ in jst})


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
