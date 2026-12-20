"""Bulk import of earlier runs into the price history (workflow history-import)."""
import json
import re
import shutil
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

from pokemon_box import history, history_bulk
from pokemon_box.pipeline import save_history

from test_history import (CONFIG, H2026, H2027, OFFICIAL, homura_listing_result,
                          lounge_listing_result, run_stores)
from test_multi_shop import cells, master_row, workbook

TITLE = "BOX買取価格履歴_2026下期"


def _col(letters: str) -> int:
    return ord(letters) - ord("A") + 1


class FakeBook:
    """A history spreadsheet: ranged reads like the API (trailing blanks cut)."""

    def __init__(self, title=TITLE, *, lose_response_at=None, fail_at=None,
                 drop_rows=False, write_twice=False):
        self.title = title
        self.sheets: dict[str, list[list]] = {}
        self.grid: dict[str, tuple[int, int]] = {}
        self.lose_response_at, self.fail_at = lose_response_at, fail_at
        self.drop_rows, self.write_twice = drop_rows, write_twice
        self.appends = self.reads = 0

    def add(self, name, header, rows):
        self.sheets[name] = [list(header)] + [list(r) for r in rows]
        self.grid[name] = (len(self.sheets[name]), len(header))

    def metadata(self):
        return {"properties": {"title": self.title}, "sheets": [
            {"properties": {"title": n, "gridProperties": {
                "rowCount": self.grid[n][0], "columnCount": self.grid[n][1]}}}
            for n in self.sheets]}

    def get_values(self, range_a1, render="UNFORMATTED_VALUE"):
        self.reads += 1
        name, cells_ = range_a1.split("!")
        rows = self.sheets[name.strip("'")]
        if cells_ == "1:1":
            return rows[:1]
        m = re.fullmatch(r"A(\d+):([A-Z])(\d*)", cells_)
        first, width = int(m.group(1)), _col(m.group(2))
        last = int(m.group(3)) if m.group(3) else len(rows)
        out = []
        for row in rows[first - 1:last]:
            row = list(row[:width])
            while row and row[-1] in ("", None):
                row.pop()
            out.append(row)
        while out and not out[-1]:
            out.pop()
        return out

    def batch_update(self, requests):
        for request in requests:
            props = request["addSheet"]["properties"]
            self.sheets[props["title"]] = []
            self.grid[props["title"]] = (props["gridProperties"]["rowCount"],
                                         props["gridProperties"]["columnCount"])

    def update_values(self, range_a1, values):
        self.sheets[range_a1.split("!")[0].strip("'")][:1] = [list(values[0])]

    def append_values(self, range_a1, values):
        self.appends += 1
        if self.fail_at == self.appends:
            raise RuntimeError("Sheets API HTTP 503")
        name = range_a1.split("!")[0].strip("'")
        if self.drop_rows:
            values = values[:-1]
        if self.write_twice:
            values = values + values
        # RAW: numbers stay numbers (read back as 1.0 is possible too)
        self.sheets[name] += [list(v) for v in values]
        rows, cols = self.grid[name]
        self.grid[name] = (max(rows, len(self.sheets[name])), cols)
        if self.lose_response_at == self.appends:
            raise TimeoutError("the rows were written but the response was lost")

    def keys(self, prefix):
        name = next(n for n in self.sheets if n.startswith(prefix))
        return [tuple(str(int(v)) if isinstance(v, (int, float)) else str(v) for v in r[:3])
                for r in self.sheets[name][1:]]


def make_unit(run_id, *, stores=("homura", "masai"), per_store=3,
              at="2026-12-11T09:00:00+09:00", kind="取込（取得時の照合）", mode=None):
    mode = mode or ("local-read-only" if run_id.startswith("local-") else "publish")
    observations, runs = [], []
    for store in stores:
        for n in range(per_store):
            observations.append({"run_id": run_id, "run_attempt": 1, "seq": 0,
                                 "source_kind": kind, "observed_at": at, "store_id": store,
                                 "raw_name": f"{store}-{n}", "raw_price": "1000",
                                 "price": 1000, "comparable": 1})
        runs.append({"run_id": run_id, "run_attempt": 1, "store_id": store, "source_kind": kind,
                     "run_at": at, "fetched_at": at, "state": "success", "rows": per_store,
                     "mode": mode})
    for seq, row in enumerate(observations, 1):
        row["seq"] = seq
    return history_bulk.Unit(f"artifacts/{run_id}", "test", observations, runs)


def as_sheet_rows(unit, columns, rows):
    return [[row.get(k, "") for k, _ in columns] for row in rows]


def do(units, book, *, apply, config=None):
    return history_bulk.run_import(units, config=config or json.dumps({"2026下期": H2026}),
                                   official_id=OFFICIAL, client_for=lambda _: book, apply=apply)


class PlanTests(unittest.TestCase):
    def test_dry_run_plans_against_the_trial_rows_and_writes_nothing(self):
        a, b = make_unit("48741062611"), make_unit("48742159859", at="2026-12-11T17:08:00+09:00")
        book = FakeBook()
        trial = a.observations[:2]  # e.g. the 20-row trial of an earlier import
        book.add("観測_2026-12", history.OBS_HEADER, as_sheet_rows(a, history.OBS_COLUMNS, trial))
        report = do([a, b], book, apply=False)
        self.assertEqual(report["problems"], [])
        self.assertEqual(book.appends, 0)
        self.assertEqual(set(book.sheets), {"観測_2026-12"})   # nothing created either
        runs = {r["run_id"]: r for r in report["runs"]}
        self.assertEqual((runs["48741062611"]["obs_present"], runs["48741062611"]["obs_write"]), (2, 4))
        self.assertEqual(runs["48742159859"]["obs_write"], 6)
        planned = report["files"][0]
        # 10 new observation rows + 4 store rows + the 実行記録 sheet (heading + spare row)
        self.assertEqual(planned["cells_planned"] - planned["cells_before"], (10 + 4 + 2) * 21)
        self.assertIn("確認のみ", history_bulk.summary(report))

    def test_apply_writes_only_missing_rows_in_few_requests_and_verifies(self):
        units = [make_unit(f"4874{n:07d}", per_store=250, at=f"2026-12-11T1{n}:00:00+09:00")
                 for n in range(4)]  # 2,000 observation rows
        book = FakeBook()
        book.add("観測_2026-12", history.OBS_HEADER,
                 as_sheet_rows(units[0], history.OBS_COLUMNS, units[0].observations[:20]))
        with unittest.mock.patch.object(history_bulk, "BULK_CHUNK", 1000):
            report = do(units, book, apply=True)
        self.assertEqual(report["problems"], [])
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(report["written"], {"observations": 1980, "store_runs": 8})
        self.assertEqual(report["write_requests"], 3)          # 2 × 1,000 obs rows... + 1 run block
        keys = book.keys("観測_")
        self.assertEqual(len(keys), 2000)
        self.assertEqual(len(set(keys)), 2000)

    def test_a_partial_earlier_import_is_completed(self):
        unit = make_unit("48759106692")
        book = FakeBook()
        book.add("観測_2026-12", history.OBS_HEADER,
                 as_sheet_rows(unit, history.OBS_COLUMNS, unit.observations[:4]))
        book.add("実行記録_2026-12", history.RUN_HEADER,
                 as_sheet_rows(unit, history.RUN_COLUMNS, unit.runs[:1]))
        report = do([unit], book, apply=True)
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(report["written"], {"observations": 2, "store_runs": 1})
        self.assertEqual(sorted(book.keys("観測_")), sorted(
            ("48759106692", "1", str(n)) for n in range(1, 7)))

    def test_a_rerun_after_a_lost_response_adds_nothing(self):
        unit = make_unit("48763354119")
        book = FakeBook(lose_response_at=1)
        first = do([unit], book, apply=True)
        self.assertTrue(any("途中で止まりました" in p for p in first["problems"]))
        self.assertEqual(first["verify"]["missing"], 2)       # the store rows were not sent
        again = do([unit], book, apply=True)
        self.assertEqual(again["problems"], [])
        self.assertEqual(again["written"], {"observations": 0, "store_runs": 2})
        self.assertTrue(again["verify"]["ok"])
        third = do([unit], book, apply=True)
        self.assertEqual((third["written"], third["write_requests"]),
                         ({"observations": 0, "store_runs": 0}, 0))
        self.assertEqual(len(book.keys("観測_")), 6)

    def test_lost_or_doubled_rows_are_reported_by_the_read_back(self):
        lost = do([make_unit("48764006871")], FakeBook(drop_rows=True), apply=True)
        self.assertFalse(lost["verify"]["ok"])
        self.assertEqual(lost["verify"]["missing"], 2)    # one row of each append dropped
        self.assertIn("読み戻し確認：不一致", history_bulk.summary(lost))
        doubled = do([make_unit("48764006871")], FakeBook(write_twice=True), apply=True)
        self.assertEqual(doubled["verify"]["duplicated"], 8)

    def test_other_content_under_the_same_key_stops_before_writing(self):
        unit = make_unit("48935493760")
        book = FakeBook()
        other = dict(unit.observations[0], observed_at="2026-12-12T14:18:00+09:00")
        book.add("観測_2026-12", history.OBS_HEADER,
                 as_sheet_rows(unit, history.OBS_COLUMNS, [other]))
        report = do([unit], book, apply=True)
        self.assertTrue(any("内容が違います" in p for p in report["problems"]))
        self.assertEqual(book.appends, 0)

    def test_a_key_already_twice_or_rows_from_another_build_stop_the_import(self):
        unit = make_unit("48935636246")
        book = FakeBook()
        row = as_sheet_rows(unit, history.OBS_COLUMNS, unit.observations[:1])
        book.add("観測_2026-12", history.OBS_HEADER, row + row)
        report = do([unit], book, apply=True)
        self.assertTrue(any("重複" in p for p in report["problems"]))
        extra = dict(unit.observations[0], seq=99)
        book = FakeBook()
        book.add("観測_2026-12", history.OBS_HEADER, as_sheet_rows(unit, history.OBS_COLUMNS, [extra]))
        report = do([unit], book, apply=True)
        self.assertTrue(any("取込データにない行" in p for p in report["problems"]))
        self.assertEqual(book.appends, 0)

    def test_the_same_fetch_under_another_run_id_is_not_doubled(self):
        local = make_unit("local-20261211T075524Z")
        artifact = make_unit("48741062611", stores=("homura", "lounge"))  # homura: same fetch
        book = FakeBook()
        book.add("観測_2026-12", history.OBS_HEADER,
                 as_sheet_rows(local, history.OBS_COLUMNS, local.observations))
        report = do([artifact], book, apply=True)
        self.assertEqual(report["problems"], [])
        entry = report["runs"][0]
        self.assertEqual((entry["obs_write"], entry["runs_write"]), (3, 1))
        self.assertIn("local-20261211T075524Z", entry["skipped_stores"][0])
        self.assertTrue(report["verify"]["ok"])
        # Twice in one import (artifact zip and its unpacked folder): used once.
        twice = do([make_unit("48742159859"), make_unit("48742159859")], FakeBook(), apply=True)
        self.assertEqual(twice["written"]["observations"], 6)

    def test_wrong_file_missing_period_and_capacity_stop_everything(self):
        unit = make_unit("48741062611")
        wrong = FakeBook(title="Github自動取得データ")
        self.assertTrue(any("ファイル名" in p for p in do([unit], wrong, apply=True)["problems"]))
        self.assertEqual(wrong.appends, 0)
        january = make_unit("49999999999", at="2027-01-01T09:07:00+09:00")
        report = do([january], FakeBook(), apply=True)
        self.assertTrue(any("2027上期" in p for p in report["problems"]))
        full = FakeBook()
        full.add("シート1", ["x"] * 21, [[""] * 21] * 905_000)
        with unittest.mock.patch.object(history_bulk, "READ_WINDOW", 10**6):
            self.assertTrue(any("停止" in p for p in do([unit], full, apply=True)["problems"]))
        self.assertEqual(full.appends, 0)
        self.assertTrue(do([unit], FakeBook(), apply=True, config="{}")["problems"])

    def test_months_go_to_their_own_period_file(self):
        dec = make_unit("48966573974", at="2026-12-31T19:07:00+09:00")
        jan = make_unit("49000000001", at="2027-01-01T09:07:00+09:00")
        books = {H2026: FakeBook(), H2027: FakeBook("BOX買取価格履歴_2027上期")}
        report = history_bulk.run_import([dec, jan], config=CONFIG, official_id=OFFICIAL,
                                         client_for=books.__getitem__, apply=True)
        self.assertTrue(report["verify"]["ok"])
        self.assertIn("観測_2026-12", books[H2026].sheets)
        self.assertEqual(set(books[H2027].sheets), {"観測_2027-01", "実行記録_2027-01"})


class ClassAndCountTests(unittest.TestCase):
    """Each written row is 本番反映 / 確認のみ / ローカル取得 / 反映失敗, the
    row counts are printed before and after, and a second run adds nothing."""

    def units(self):
        return [make_unit("48742159859", at="2026-12-11T17:08:40+09:00"),                 # publish
                make_unit("48741062611", at="2026-12-11T17:01:05+09:00", mode="dry-run"),
                make_unit("local-20261211T075524Z", at="2026-12-11T16:55:24+09:00"),
                make_unit("48954569454", at="2026-12-12T17:52:00+09:00")]                  # stopped

    def test_classes_row_counts_and_a_second_run_that_adds_nothing(self):
        book = FakeBook()
        book.add("観測_2026-12", history.OBS_HEADER, [["49052547483", 1, n] + [""] * 18
                                                     for n in range(1, 6)])   # 5 scheduled rows
        first = history_bulk.run_import(self.units(), config=json.dumps({"2026下期": H2026}),
                                        official_id=OFFICIAL, client_for=lambda _: book,
                                        apply=True, failed_runs={"48954569454"})
        self.assertEqual(first["problems"], [])
        self.assertTrue(first["verify"]["ok"])
        self.assertEqual(first["classes"], {"本番反映": 6, "確認のみ": 6, "ローカル取得": 6, "反映失敗": 6})
        counts = {c["sheet"]: c for c in first["sheets"]}
        self.assertEqual((counts["観測_2026-12"]["before"], counts["観測_2026-12"]["added"],
                          counts["観測_2026-12"]["after"]), (5, 24, 29))
        self.assertEqual((counts["実行記録_2026-12"]["before"], counts["実行記録_2026-12"]["after"]), (0, 8))
        modes = {(r[0], r[2]): r[7] for r in book.sheets["実行記録_2026-12"][1:]}
        self.assertEqual(modes[("48954569454", "homura")], "publish-failed")
        self.assertEqual(modes[("48741062611", "homura")], "dry-run")
        self.assertEqual({history.observation_class(r[0], r[7]) for r in book.sheets["実行記録_2026-12"][1:]},
                         {"本番反映", "確認のみ", "ローカル取得", "反映失敗"})
        text = history_bulk.summary(first)
        self.assertIn("本番反映 6行、確認のみ 6行、ローカル取得 6行、反映失敗 6行", text)
        self.assertIn("| 観測_2026-12 | 5 | 24 | 29 | 29 |", text)
        self.assertIn("コピー", text)
        appends = book.appends
        again = history_bulk.run_import(self.units(), config=json.dumps({"2026下期": H2026}),
                                        official_id=OFFICIAL, client_for=lambda _: book,
                                        apply=True, failed_runs={"48954569454"})
        self.assertEqual((again["problems"], again["written"], book.appends),
                         ([], {"observations": 0, "store_runs": 0}, appends))
        self.assertTrue(again["verify"]["ok"])
        self.assertEqual({(c["before"], c["after"]) for c in again["sheets"]}, {(29, 29), (8, 8)})
        self.assertEqual(again["notes"], [])

    def test_an_already_saved_run_with_another_mode_is_reported_not_rewritten(self):
        unit = make_unit("48954569454")
        book = FakeBook()
        do([unit], book, apply=True)                       # saved as publish earlier
        report = history_bulk.run_import([make_unit("48954569454")],
                                         config=json.dumps({"2026下期": H2026}), official_id=OFFICIAL,
                                         client_for=lambda _: book, apply=True,
                                         failed_runs={"48954569454"})
        self.assertEqual(report["problems"], [])
        self.assertEqual(len(report["notes"]), 2)          # one per store row
        self.assertIn("書き換えていません", report["notes"][0])
        self.assertEqual({r[7] for r in book.sheets["実行記録_2026-12"][1:]}, {"publish"})

    def test_failed_marks_only_publish_runs_that_were_requested(self):
        report = history_bulk.run_import(
            [make_unit("48741062611", mode="dry-run")], config=json.dumps({"2026下期": H2026}),
            official_id=OFFICIAL, client_for=lambda _: FakeBook(), apply=True,
            failed_runs={"48741062611", "48999999999"})
        self.assertEqual(len(report["problems"]), 2)
        self.assertEqual(report["written"]["observations"], 0)

    def test_an_unknown_mode_stops_the_import(self):
        book = FakeBook()
        report = do([make_unit("48741062611", mode="something")], book, apply=True)
        self.assertTrue(any("判別できません" in p for p in report["problems"]))
        self.assertEqual(book.appends, 0)

    def test_a_mode_changed_on_the_way_or_an_extra_row_fails_the_read_back(self):
        class Garbling(FakeBook):
            def append_values(self, range_a1, values):
                if "実行記録" in range_a1:
                    values = [row[:7] + ["publish"] + row[8:] for row in values]
                super().append_values(range_a1, values)
        book = Garbling()
        report = do([make_unit("48741062611", mode="dry-run")], book, apply=True)
        self.assertFalse(report["verify"]["ok"])
        self.assertEqual(report["verify"]["different"], 2)
        doubled = do([make_unit("48764006871")], FakeBook(write_twice=True), apply=True)
        self.assertFalse(all(c["ok"] for c in doubled["sheets"]))
        self.assertIn("**不一致**", history_bulk.summary(doubled))

    def test_a_rebuilt_dry_run_artifact_stays_a_dry_run(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp, "src", "48741062611")
            run_stores(client, {"lounge": lounge_listing_result()}, old, run_id="")
            shutil.rmtree(old / "history")
            document = json.loads((old / "raw/collected.json").read_text(encoding="utf-8"))
            document["run"] = {"run_attempt": "1", "trigger": "workflow_dispatch", "mode": "dry-run"}
            (old / "raw/collected.json").write_text(json.dumps(document), encoding="utf-8")
            units, skipped = history_bulk.load_sources([old], Path(tmp, "scratch"))
        self.assertEqual(skipped, [])
        self.assertEqual({r["mode"] for r in units[0].runs}, {"dry-run"})
        report = do(units, FakeBook(), apply=False)
        self.assertEqual(set(report["classes"]), {"確認のみ"})


class SourceTests(unittest.TestCase):
    def test_new_artifacts_keep_their_saved_rows_and_old_ones_are_rebuilt(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        with tempfile.TemporaryDirectory() as tmp:
            new = Path(tmp, "src", "48966573974")
            run_stores(client, {"homura": homura_listing_result()}, new, run_id="48966573974")
            old = Path(tmp, "src", "48741062611")
            run_stores(client, {"lounge": lounge_listing_result()}, old, run_id="")
            shutil.rmtree(old / "history")             # artifacts before 2026-12-12
            document = json.loads((old / "raw/collected.json").read_text(encoding="utf-8"))
            document["run"].pop("run_id", None)
            (old / "raw/collected.json").write_text(json.dumps(document), encoding="utf-8")
            units, skipped = history_bulk.load_sources([new, old], Path(tmp, "scratch"))
        self.assertEqual(skipped, [])
        self.assertEqual([(u.run_id, u.attempt) for u in units],
                         [("48966573974", "1"), ("48741062611", "1")])
        self.assertEqual({o["source_kind"] for o in units[0].observations}, {history.LIVE})
        self.assertEqual({o["source_kind"] for o in units[1].observations}, {"取込（取得時の照合）"})


    def test_a_requested_run_without_rows_stops_the_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "src", "48742159859").mkdir(parents=True)   # gh left an empty folder
            units, skipped = history_bulk.load_sources([Path(tmp, "src", "48742159859")],
                                                       Path(tmp, "scratch"))
        problems = history_bulk.source_problems("48741062611, 48742159859", units, skipped)
        self.assertEqual(len([p for p in problems if p.startswith("実行")]), 2)
        self.assertTrue(any(p.startswith("読めないデータ") for p in problems))
        self.assertEqual(history_bulk.source_problems("", [], []),
                         ["取り込む実行IDが指定されていません"])
        unit = make_unit("48741062611")
        self.assertEqual(history_bulk.source_problems("48741062611", [unit], []), [])


class YearEndTests(unittest.TestCase):
    def test_the_next_file_is_opened_two_weeks_ahead_and_problems_are_warned(self):
        def check(books, day):
            return history.upcoming_warnings(CONFIG, official_id=OFFICIAL, month="2026-12",
                                             client_for=books.__getitem__,
                                             today=datetime(2026, 12, day, 12, tzinfo=history.JST))
        good = {H2026: FakeBook(), H2027: FakeBook("BOX買取価格履歴_2027上期")}
        self.assertEqual(check(good, 20), [])
        self.assertEqual(check({}, 1), [])             # too early: nothing is opened
        misnamed = {H2026: FakeBook(), H2027: FakeBook("コピー ～ BOX買取価格履歴_2026下期")}
        self.assertIn("名前", check(misnamed, 20)[0])

        class NotShared:
            def metadata(self):
                raise RuntimeError("Sheets API HTTP 403: The caller does not have permission")
        warning = check({H2026: FakeBook(), H2027: NotShared()}, 20)[0]
        self.assertIn("共有", warning)
        self.assertIn("2027-01-01", warning)
        only_this = history.upcoming_warnings(json.dumps({"2026下期": H2026}), official_id=OFFICIAL,
                                              month="2026-12", client_for=None,
                                              today=datetime(2026, 12, 20, tzinfo=history.JST))
        self.assertIn("BOX買取価格履歴_2027上期", only_this[0])

    def test_january_without_its_file_publishes_prices_keeps_the_csv_and_fails_loudly(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        at = datetime(2027, 1, 1, 0, 7, tzinfo=timezone.utc)           # 09:07 JST
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result(at)}, tmp, run_id="49100000000")
            state, detail, _ = save_history(Path(tmp), config=json.dumps({"2026下期": H2026}),
                                            official_id=OFFICIAL, required=True,
                                            client_for=lambda _: FakeBook(), today=at)
            self.assertEqual(state, "error")                           # the scheduled job fails
            self.assertIn("2027上期", detail)
            self.assertEqual(cells(client, "ブラックボルト")["homura_first_price"], 19400)
            self.assertTrue(Path(tmp, "history", "observations.csv.gz").exists())
            # Once the file is set, the same run is imported from its artifact.
            books = {H2026: FakeBook(), H2027: FakeBook("BOX買取価格履歴_2027上期")}
            units, _ = history_bulk.load_sources([Path(tmp)], Path(tmp, "scratch"))
            report = history_bulk.run_import(units, config=CONFIG, official_id=OFFICIAL,
                                             client_for=books.__getitem__, apply=True)
        self.assertTrue(report["verify"]["ok"])
        self.assertEqual(report["written"]["observations"], 1)

    def test_a_failed_append_still_warns_about_the_next_period(self):
        client = workbook(master_row("ブラックボルト", "ブラックボルト"))
        at = datetime(2026, 12, 20, 0, 7, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            run_stores(client, {"homura": homura_listing_result(at)}, tmp)
            state, _, result = save_history(
                Path(tmp), config=json.dumps({"2026下期": H2026}), official_id=OFFICIAL,
                client_for=lambda _: FakeBook(fail_at=1), today=at)
        self.assertEqual(state, "error")
        self.assertIn("2027上期", result["warnings"][0])


class AppendVerificationTests(unittest.TestCase):
    """H3: the live append's check counts rows, so a doubled row is an error."""

    def test_a_doubled_row_is_reported_not_hidden_by_a_set(self):
        unit = make_unit("48966573974")
        # Reported (never deleted or hidden); the price run is not failed by it.
        result = history.append(FakeBook(write_twice=True), unit.observations, unit.runs,
                                expected_title=TITLE, month="2026-12")
        self.assertTrue(any("2回以上" in w for w in result.warnings))


class WorkflowTests(unittest.TestCase):
    def test_the_import_modes_share_the_publish_concurrency_group(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/sheets-test.yml"
                ).read_text(encoding="utf-8")
        self.assertIn("history-import-dry-run", text)
        self.assertRegex(text, r"options: \[[^\]]*history-import[^\]]*\]")
        # one group for the whole workflow: an import never runs during a publish
        self.assertEqual(re.findall(r"^concurrency:\n  group: (\S+)", text, re.M),
                         ["pokemon-box-official-sheet"])
        self.assertIn("actions: read", text)
        # the run IDs reach the shell through env only, and are checked as digits
        self.assertNotRegex(text, r"run:.*\$\{\{ inputs.import_run_ids")
        self.assertIn("IMPORT_RUN_IDS: ${{ inputs.import_run_ids }}", text)
        self.assertIn("gh run download", text)
        self.assertIn("pokemon_box.history_bulk", text)
        # 「ID:failed」: downloaded by its ID, recorded as publish-failed
        self.assertIn("'^[0-9]{8,}(:failed)?$'", text)
        self.assertIn('id="${token%:failed}"', text)
        self.assertIn('--failed-runs "$failed"', text)
        inputs = re.search(r"inputs:\n(.*?)\n\n", text, re.S).group(1)
        # GitHub's limit for workflow_dispatch inputs (10 until 2025-12-04, now 25).
        self.assertLessEqual(len(re.findall(r"^      \w+:$", inputs, re.M)), 25)


if __name__ == "__main__":
    unittest.main()
