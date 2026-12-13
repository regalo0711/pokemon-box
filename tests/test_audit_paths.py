"""End-to-end audit of the publish job's failure paths (round 3).

Everything goes through ``pipeline.main`` and the real ``run_all``; only the
store collectors and the Sheets transport are replaced.  A failing Sheets call
is sent through a real ``SheetsClient`` whose HTTP layer answers 429 every
time, so the error is the one a scheduled run sees after the 15/30/60 s
resends (``RuntimeError: Sheets API HTTP 429: ...``), raised from the same
call site as in production.  Nothing is patched inside the pipeline.

Checked per case: what reached the comparison sheets, the class recorded in
the history (publish / publish-failed), whether the history was still saved,
the job's exit, the summary and annotations, and rerun duplicate prevention.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from collectors.common import CollectionResult, RawListing
from pokemon_box import history, pipeline, sheets
from pokemon_box.sheet_schema import BOX_SPEC, ONE_PIECE_SPEC, SET_SPEC, header_index

from test_category_sheets import AT, URL, Collector, box_result, op_rec, rows_of, set_rec, workbook
from test_history import FakeHistorySheet

RealSheetsClient = sheets.SheetsClient
OFFICIAL = "OFFICIAL_SHEET_ID_0123456789abcdef"
H2026 = "HISTORY_2026H2_ID_0123456789abcdef"
H2027 = "HISTORY_2027H1_ID_0123456789abcdef"
CONFIG = json.dumps({"2026下期": H2026, "2027上期": H2027})
LOG = "設定・ログ"
API = {"metadata", "get_values", "batch_get_values", "get_structure", "batch_update_values",
       "update_values", "append_values", "batch_update", "format_number_columns",
       "resize_columns"}
READS = {"metadata", "get_values", "batch_get_values", "get_structure"}


def _http_429(*_a, **_k):
    raise urllib.error.HTTPError("https://sheets.googleapis.com", 429, "Too Many Requests",
                                 {}, io.BytesIO(b'{"error": {"code": 429}}'))


def exhausted_429(method, *args, **kwargs):
    """The real client's call, answered 429 every time: raises after 15/30/60 s."""
    real = RealSheetsClient("FAULTY", "token")
    waits = []
    real.sleep = waits.append
    with mock.patch("urllib.request.urlopen", _http_429):
        try:
            getattr(real, method)(*args, **kwargs)
        finally:
            assert waits == [15, 30, 60], waits
    raise AssertionError("unreachable: the real client returned after 429s")


def sheets_of(method, args, kwargs, inner):
    """Sheet names a call touches (by range or sheetId)."""
    names = set()
    if method in ("get_values", "update_values", "append_values"):
        names.add(str(args[0] if args else kwargs.get("range_a1")).split("!")[0].strip("'"))
    elif method == "batch_get_values":
        names |= {r.split("!")[0].strip("'") for r in (args[0] if args else kwargs["ranges"])}
    elif method == "batch_update_values":
        names |= {d["range"].split("!")[0].strip("'") for d in (args[0] if args else kwargs["data"])}
    elif method in ("batch_update", "format_number_columns", "resize_columns"):
        ids = {s["properties"]["sheetId"]: s["properties"]["title"]
               for s in inner.metadata()["sheets"]}
        text = json.dumps(args[0] if args else kwargs, default=str)
        if method != "batch_update":
            names.add(ids.get(args[0]))
        else:
            names |= {title for sid, title in ids.items() if f'"sheetId": {sid}' in text}
    return names


class FaultyBook:
    """MemorySheets with a 429-exhausted failure on chosen calls."""

    def __init__(self, inner, fail):
        self.inner, self.fail = inner, fail
        self.spreadsheet_id = OFFICIAL
        self.failed: list[tuple[str, tuple]] = []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name not in API:
            return attr

        def call(*args, **kwargs):
            touched = sheets_of(name, args, kwargs, self.inner)
            if self.fail(name, touched, self):
                self.failed.append((name, tuple(sorted(t for t in touched if t))))
                exhausted_429(name, *args, **kwargs)
            return attr(*args, **kwargs)
        return call


def writes_to(sheet):
    return lambda method, touched, _: method not in READS and sheet in touched


def category_result():
    listings = [RawListing("homura", "スペシャルBOX ヒロシマ", 9000, "未開封", URL, AT,
                           "スペシャルBOX", price_group="first", status="success"),
                RawListing("homura", "x【op-18】", 5800, "テープ付", URL, AT, "ワンピースBOX",
                           price_group="first", status="success")]
    return CollectionResult([set_rec("homura", "スペシャルBOX ヒロシマ", 9000),
                             op_rec("homura", "op-18", "テープ付", 5800)], {}, AT, {}, listings)


class Job:
    """One scheduled publish job (``--fail-on-store-error --require-history``)."""

    def __init__(self, fail=lambda *a: False, *, book=None, histories=None,
                 run_id="49000000001", attempt="1", flags=("--fail-on-store-error",
                                                           "--require-history")):
        self.book = book or workbook()
        self.client = FaultyBook(self.book, fail)
        self.histories = histories if histories is not None else {
            H2026: FakeHistorySheet("BOX買取価格履歴_2026下期"),
            H2027: FakeHistorySheet("BOX買取価格履歴_2027上期")}
        self.run_id, self.attempt, self.flags = run_id, attempt, flags

    def run(self):
        real_run_all = pipeline.run_all

        def run_all(client, **kwargs):
            return real_run_all(
                client, factory=lambda shop: Collector(box_result(shop.shop_id)),
                category_factory=lambda shop_id, box: (Collector(category_result())
                                                       if shop_id == "homura" else None),
                **kwargs)

        def client_for(sheet_id, token):
            return self.client if sheet_id == OFFICIAL else self.histories[sheet_id]

        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "collected-data"
            summary = Path(tmp) / "summary.md"
            argv = ["pipeline", "--mode", "publish", "--raw-dir", str(raw),
                    "--categories", "pokemon_sets,one_piece_box", *self.flags]
            env = {"SPREADSHEET_ID": OFFICIAL, "ACCESS_TOKEN": "token",
                   "GITHUB_STEP_SUMMARY": str(summary), "HISTORY_SPREADSHEETS": CONFIG,
                   "GITHUB_RUN_ID": self.run_id, "GITHUB_RUN_ATTEMPT": self.attempt}
            out = io.StringIO()
            self.raised = None
            with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
                    mock.patch("pokemon_box.sheets.SheetsClient", client_for), \
                    mock.patch.object(pipeline, "run_all", run_all), \
                    contextlib.redirect_stdout(out):
                try:
                    self.code = pipeline.main()
                except Exception as exc:  # what the job's process exits with
                    self.code, self.raised = 1, exc
            self.stdout = out.getvalue()
            self.summary = summary.read_text(encoding="utf-8") if summary.exists() else ""
            self.saved_runs = history.load_csv(raw / "history")[1]
        return self

    # --- what reached the sheets ---------------------------------------
    def box_price(self, shop="homura"):
        rows, idx = rows_of(self.book, BOX_SPEC)
        return rows["メガブレイブ"][idx[f"{shop}_first_price"]]

    def category_rows(self, spec):
        return rows_of(self.book, spec)[0]

    def history_rows(self):
        sheet = self.histories[H2026]
        names = [n for n in sheet.sheets if n.startswith(history.RUN_PREFIX)]
        return sheet.rows(history.RUN_PREFIX) if names else []

    def history_observations(self):
        sheet = self.histories[H2026]
        names = [n for n in sheet.sheets if n.startswith(history.OBS_PREFIX)]
        return sheet.rows(history.OBS_PREFIX) if names else []

    def log_rows(self):
        grid = self.book.grids[LOG]
        start = next(i for i, r in enumerate(grid) if r[:2] == ["実行日時", "店舗"])
        return [r for r in grid[start + 1:] if any(v not in ("", None) for v in r)]


def modes(rows):
    """実行モード of saved CSV rows (``mode``) or history sheet rows (実行モード)."""
    return {r["mode"] if "mode" in r else r["実行モード"] for r in rows}


class LogWriteFailsAfterPublish(unittest.TestCase):
    """Prices are on the sheets; only 設定・ログ cannot be written (429 exhausted)."""

    def test_every_log_write_fails(self):
        job = Job(writes_to(LOG)).run()
        self.assertIsNone(job.raised)
        self.assertTrue(job.client.failed)
        # the prices reached all three comparison sheets
        self.assertEqual(job.box_price(), 7100)
        self.assertIn("スペシャルbox ヒロシマ".lower(), {k.lower() for k in job.category_rows(SET_SPEC)})
        self.assertIn("op-18", job.category_rows(ONE_PIECE_SPEC))
        # ... so the history says 本番反映, and it was still saved
        self.assertEqual(modes(job.saved_runs), {"publish"})
        self.assertEqual({history.observation_class(r["run_id"], r["mode"]) for r in job.saved_runs},
                         {"本番反映"})
        self.assertTrue(job.history_observations())
        self.assertEqual(modes(job.history_rows()), {"publish"})
        # the job fails and says why
        self.assertEqual(job.code, 1)
        self.assertIn("::error title=設定・ログ 記録異常::", job.stdout)
        self.assertIn("HTTP 429", job.stdout)
        self.assertIn("店舗の状態を記録できませんでした**（価格は反映済み）", job.summary)
        self.assertIn("## 価格履歴", job.summary)
        self.assertIn("**保存**", job.summary)

    def test_only_the_batch_write_fails_the_log_rows_still_arrive(self):
        state = {"n": 0}

        def first_log_batch(method, touched, _):
            if method == "batch_update_values" and LOG in touched and state["n"] == 0:
                state["n"] += 1
                return True
            return False
        job = Job(first_log_batch).run()
        self.assertIsNone(job.raised)
        self.assertEqual(modes(job.saved_runs), {"publish"})
        kinds = [r[2] for r in job.log_rows()]
        self.assertIn("記録異常", kinds)
        self.assertIn("全件取得", kinds)
        self.assertEqual(job.code, 1)
        self.assertIn("::error title=設定・ログ 記録異常::", job.stdout)

    def test_the_log_reread_fails(self):
        """設定・ログ is read again right before the final write; every read
        of 設定・ログ alone fails once the BOX prices are on the sheet."""
        def reread(method, touched, book):
            rows, idx = rows_of(book.inner, BOX_SPEC)
            published = rows["メガブレイブ"][idx["homura_first_price"]] == 7100
            return method in READS and touched == {LOG} and published
        job = Job(reread).run()
        self.assertIsNone(job.raised)
        self.assertTrue(job.client.failed)
        self.assertEqual(job.box_price(), 7100)
        self.assertIn("op-18", job.category_rows(ONE_PIECE_SPEC))
        self.assertEqual(modes(job.saved_runs), {"publish"})
        self.assertEqual(modes(job.history_rows()), {"publish"})
        self.assertEqual(job.code, 1)
        self.assertIn("::error title=設定・ログ 記録異常::", job.stdout)

    def test_without_the_scheduled_flag_the_job_still_succeeds(self):
        job = Job(writes_to(LOG), flags=("--require-history",)).run()
        self.assertEqual((job.raised, job.code), (None, 0))
        self.assertIn("::error title=設定・ログ 記録異常::", job.stdout)


class PricePublishFails(unittest.TestCase):
    def test_success_is_recorded_as_published(self):
        job = Job().run()
        self.assertEqual((job.raised, job.code), (None, 0))
        self.assertEqual(job.box_price(), 7100)
        self.assertEqual(modes(job.saved_runs), {"publish"})
        self.assertEqual(modes(job.history_rows()), {"publish"})
        self.assertNotIn("::error", job.stdout)

    def test_box_write_fails(self):
        job = Job(writes_to(BOX_SPEC.sheet)).run()
        self.assertIsInstance(job.raised, RuntimeError)
        self.assertIn("HTTP 429", str(job.raised))
        self.assertEqual(job.code, 1)
        self.assertEqual(job.box_price(), 7000)                  # old price kept
        self.assertEqual(modes(job.saved_runs), {"publish-failed"})
        self.assertEqual(modes(job.history_rows()), {"publish-failed"})   # still saved
        self.assertIn("::error title=書き込み停止::", job.stdout)
        self.assertIn("**書き込み停止**", job.summary)
        self.assertIn("## 価格履歴", job.summary)
        self.assertIn("書き込み停止", [r[2] for r in job.log_rows()])
        # the category sheets are separate and were still published ...
        self.assertIn("op-18", job.category_rows(ONE_PIECE_SPEC))
        # ... so the notice must not say that every old price is still there
        self.assertNotIn("前回の価格はそのまま残っています", job.summary)
        self.assertIn("反映済みの場合があります", job.summary)

    def test_the_box_readback_fails_after_the_write(self):
        """The BOX values were written; the verifying read-back hits 429."""
        def readback(method, touched, book):
            rows, idx = rows_of(book.inner, BOX_SPEC)
            written = rows["メガブレイブ"][idx["homura_first_price"]] == 7100
            return method in READS and BOX_SPEC.sheet in touched and written
        job = Job(readback).run()
        self.assertIsInstance(job.raised, RuntimeError)
        self.assertEqual(job.box_price(), 7100)                 # it did reach the sheet
        self.assertEqual(modes(job.saved_runs), {"publish-failed"})  # 一部反映済みの可能性あり
        self.assertEqual(modes(job.history_rows()), {"publish-failed"})
        self.assertIn("::error title=書き込み停止::", job.stdout)
        self.assertNotIn("前回の価格はそのまま残っています", job.summary)

    def test_box_write_fails_and_the_log_too(self):
        job = Job(lambda m, t, b: m not in READS and (BOX_SPEC.sheet in t or LOG in t)).run()
        self.assertIsInstance(job.raised, RuntimeError)
        self.assertEqual(modes(job.saved_runs), {"publish-failed"})
        self.assertEqual(modes(job.history_rows()), {"publish-failed"})
        self.assertIn("::error title=書き込み停止::", job.stdout)

    def test_category_sheet_fails_box_published(self):
        job = Job(writes_to(ONE_PIECE_SPEC.sheet)).run()
        self.assertIsNone(job.raised)
        self.assertEqual(job.box_price(), 7100)
        self.assertIn("スペシャルBOX ヒロシマ".lower(), {k.lower() for k in job.category_rows(SET_SPEC)})
        self.assertNotIn("op-18", job.category_rows(ONE_PIECE_SPEC))
        self.assertEqual(job.code, 1)
        self.assertIn(f"::error title={ONE_PIECE_SPEC.sheet} 反映停止::", job.stdout)
        self.assertIn("**反映停止**", job.summary)
        self.assertIn("カテゴリ反映停止", [r[2] for r in job.log_rows()])
        # The run is 本番反映 (BOX and sets are live); the listing whose sheet
        # stopped is recorded as not compared, so the history matches the sheets.
        self.assertEqual(modes(job.saved_runs), {"publish"})
        compared = {o["掲載名"]: o["比較対象"] for o in job.history_observations()
                    if o["店舗ID"] == "homura"}
        self.assertEqual(compared, {"メガブレイブ": 1, "スペシャルBOX ヒロシマ": 1, "x【op-18】": 0})

    def test_history_sheet_fails(self):
        histories = {H2026: FakeHistorySheet("BOX買取価格履歴_2026下期", fail_appends_after=0),
                     H2027: FakeHistorySheet("BOX買取価格履歴_2027上期")}
        job = Job(histories=histories).run()
        self.assertIsNone(job.raised)
        self.assertEqual(job.box_price(), 7100)
        self.assertEqual(modes(job.saved_runs), {"publish"})
        self.assertEqual(job.code, 1)
        self.assertIn("::error title=価格履歴の保存失敗::", job.stdout)
        self.assertIn("**保存失敗**", job.summary)


class PublishedButLogWriteFailed(unittest.TestCase):
    """Round-2 probe (audit I) on the real path: the final 設定・ログ batch
    write of ``write_run_records`` hits 429 after the client's three resends
    (the original probe patched ``pipeline.write_run_records`` itself and so
    skipped the wrapper that turns this into ``record_error``)."""

    def test_prices_published_then_settei_log_write_fails_is_not_publish_failed(self):
        from test_multi_shop import master_row, workbook as box_workbook
        from test_history import homura_listing_result, run_stores
        client = FaultyBook(box_workbook(master_row("ブラックボルト", "ブラックボルト")),
                            lambda m, t, b: m == "batch_update_values" and LOG in t)
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "collected-data"

            def real_run(*_a, **_k):
                return run_stores(client, {"homura": homura_listing_result()}, raw,
                                  run_id="48966573974")

            argv = ["pipeline", "--mode", "publish", "--raw-dir", str(raw),
                    "--fail-on-store-error"]
            env = {"SPREADSHEET_ID": "x", "ACCESS_TOKEN": "y",
                   "GITHUB_STEP_SUMMARY": str(Path(tmp) / "s.md"), "HISTORY_SPREADSHEETS": ""}
            with mock.patch.dict(os.environ, env), mock.patch("sys.argv", argv), \
                    mock.patch("pokemon_box.sheets.SheetsClient"), \
                    mock.patch.object(pipeline, "run_all", side_effect=real_run), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                code = pipeline.main()
            _, runs = history.load_csv(raw / "history")
        self.assertIn(("batch_update_values", (LOG,)), client.failed)
        self.assertEqual(code, 1)
        self.assertIn("::error title=設定・ログ 記録異常::", out.getvalue())
        # the BOX sheet was written (prices are live) ...
        self.assertEqual({r["mode"] for r in runs}, {"publish"})


class Rerun(unittest.TestCase):
    def test_the_same_attempt_again_adds_no_history_rows(self):
        histories = {H2026: FakeHistorySheet("BOX買取価格履歴_2026下期"),
                     H2027: FakeHistorySheet("BOX買取価格履歴_2027上期")}
        first = Job(histories=histories).run()
        count = len(first.history_observations())
        self.assertGreater(count, 0)
        second = Job(histories=histories, book=first.book).run()
        self.assertEqual(second.code, 0)
        self.assertEqual(len(second.history_observations()), count)
        self.assertIn("追記 0行", second.summary)

    def test_a_lost_append_response_then_rerun_writes_each_row_once(self):
        histories = {H2026: FakeHistorySheet("BOX買取価格履歴_2026下期", lose_response_once=True),
                     H2027: FakeHistorySheet("BOX買取価格履歴_2027上期")}
        first = Job(histories=histories).run()
        self.assertEqual(first.code, 1)              # the lost response is an error
        second = Job(histories=histories, book=first.book).run()
        self.assertEqual(second.code, 0)
        keys = [(o["実行ID"], o["試行番号"], o["行番号"]) for o in second.history_observations()]
        self.assertEqual(len(keys), len(set(keys)))

    def test_publish_failed_then_rerun_attempt_two(self):
        histories = {H2026: FakeHistorySheet("BOX買取価格履歴_2026下期"),
                     H2027: FakeHistorySheet("BOX買取価格履歴_2027上期")}
        first = Job(writes_to(BOX_SPEC.sheet), histories=histories).run()
        self.assertEqual(modes(first.history_rows()), {"publish-failed"})
        second = Job(histories=histories, book=first.book, attempt="2").run()
        self.assertEqual(second.code, 0)
        by_attempt = {}
        for r in second.history_rows():
            by_attempt.setdefault(str(r["試行番号"]), set()).add(r["実行モード"])
        self.assertEqual(by_attempt, {"1": {"publish-failed"}, "2": {"publish"}})



# --- Round-2 probes (audit I) kept as regression tests ---------------------

class HistoryImportRerun(unittest.TestCase):
    def test_third_import_after_a_lost_response_writes_nothing(self):
        from test_history_bulk import FakeBook, do, make_unit
        book = FakeBook(lose_response_at=1)
        units = [make_unit("48742159859"),
                 make_unit("48759352229", at="2026-12-11T10:00:00+09:00")]
        do(units, book, apply=True)
        do(units, book, apply=True)
        third = do(units, book, apply=True)
        self.assertEqual(third["write_requests"], 0)
        self.assertTrue(third["verify"]["ok"])


class OfficialPolicy(unittest.TestCase):
    def _rec(self, n, text):
        from pokemon_box import official_pokemon as op
        d, status = op.parse_release_date(text)
        return {"official_name": f"拡張パック「テスト{n}」", "short_name": f"テスト{n}",
                "category": "box", "release_date": d, "release_date_status": status,
                "release_date_text": text, "official_key": f"k{n}"}

    def test_a_past_date_still_labelled_yotei_is_not_auto(self):
        from datetime import date
        from pokemon_box import official_pokemon as op
        policy = op.registration_policy({"new": [self._rec(1, "2026年3月7日発売予定")]},
                                        today=date(2026, 12, 13))
        self.assertEqual(policy["auto_register"], [])

    def test_many_auto_candidates_in_one_run_are_capped_like_onepiece(self):
        from datetime import date
        from pokemon_box import official_onepiece as oo, official_pokemon as op
        recs = [self._rec(n, "発売日未定") for n in range(40)]
        policy = op.registration_policy({"new": recs}, today=date(2026, 12, 13))
        self.assertLessEqual(len(policy["auto_register"]), oo.MAX_AUTO_PER_RUN)

    def test_onepiece_check_never_raises_on_garbage(self):
        from pokemon_box import official_onepiece as oo
        for bad in (lambda u, t: None, lambda u, t: 1 / 0, lambda u, t: "<html></html>"):
            r = oo.daily_check([], opener=bad, sleep=lambda s: None,
                               now="2026-12-13T09:00:00+09:00")
            self.assertFalse(r["ok"])

    def test_pokemon_check_never_raises_on_garbage(self):
        from datetime import date
        from pokemon_box import official_pokemon as op
        for bad in (lambda u: None, lambda u: 1 / 0, lambda u: b"{}", lambda u: b"[]"):
            r = op.run_check([], opener=bad, sleep=lambda s: None, mode="daily",
                             today=date(2026, 12, 13))
            self.assertNotEqual(r["status"], "ok")


class OfficialRegistration(unittest.TestCase):
    def test_approval_never_registers_from_an_incomplete_fetch(self):
        from datetime import date
        from pokemon_box import official_onepiece as oo
        from test_official_check import fetchers, op_record, publish, setup
        rec = op_record("ZZ-01", "架空")
        det = oo.detect_new_products([rec], [], run_date=date(2026, 12, 13), fetch_ok=False)
        self.assertEqual(det["new"][0]["registration"]["action"], "review")
        client = setup(approval="ZZ")
        op = {"ok": False, "error": "取得失敗（2ページ目）: URLError", "requests": 2,
              "fetch": {"ok": False, "records": [rec]}, "detection": det}
        with contextlib.redirect_stdout(io.StringIO()):
            result = publish(client, fetch=fetchers(op=op))
        self.assertEqual(result["official"]["registered"], [])

    def test_switches_absent_never_fetch_or_log(self):
        from test_api_calls import scenario
        from test_official_check import LOG as LOG_SHEET, fetchers, log_rows, publish
        client = scenario()
        client.column_counts[LOG_SHEET] = 26
        calls = []
        result = publish(client, fetch=fetchers(calls=calls))
        self.assertEqual(calls, [])
        self.assertFalse(result["official"]["ran"])
        self.assertEqual([r for r in log_rows(client)
                          if r[2] in ("公式確認", "設定異常", "新商品", "要確認")], [])

    def test_a_row_inserted_by_staff_between_plan_and_write_is_kept(self):
        from pokemon_box.export import product_id
        from pokemon_box.sheet_schema import MASTER_COLUMNS
        from test_official_check import fetchers, master_by_id, one_piece_result, op_record, \
            publish, setup
        client = setup()
        before = master_by_id(client)
        original = client.batch_update_values
        state = {"done": False}

        def racing(data, *a, **k):
            if not state["done"] and any("商品マスタ" in d["range"] for d in data):
                state["done"] = True
                grid = client.grids["商品マスタ"]
                grid.insert(1, list(grid[1]))    # staff inserts a row at the top
                idx = header_index(grid[0], MASTER_COLUMNS)
                grid[1][idx["product_id"]] = product_id(grid[1][idx["game_type"]],
                                                        grid[1][idx["product_type"]], "てにゅうりょく")
                grid[1][idx["normalized_name"]] = "てにゅうりょく"
                grid[1][idx["display_name"]] = "手入力の新規行"
            return original(data, *a, **k)
        client.batch_update_values = racing
        with contextlib.redirect_stdout(io.StringIO()):
            publish(client, fetch=fetchers(one_piece_result((op_record("OP-19", "応答"), "auto", ""))))
        self.assertEqual(set(before) - set(master_by_id(client)), set())


class LogTrimAndRestore(unittest.TestCase):
    def test_todays_official_success_marker_survives_a_trim(self):
        from pokemon_box import sheet_logging as sl
        logs = [["2026-12-10 09:07", "全店舗", "件数急減", "warning", 0, f"w{n}"] for n in range(900)]
        logs += [["2026-12-13 09:07", "公式サイト", "公式確認", "success", 0, "ok"]]
        logs += [["2026-12-13 09:07", "全店舗", "要確認", "warning", 1, f"r{n}"] for n in range(80)]
        kept = sl._retained_log(logs, 980 - 100)
        self.assertTrue(any(r[2] == "公式確認" and r[3] == "success" for r in kept))

    def _flip(self, header, value):
        from pokemon_box.backup import create_backup
        from test_official_check import LOG as LOG_SHEET, setup
        client = setup(detect="OFF", register="OFF", approval="")
        backup = create_backup(client)
        row = client.grids[LOG_SHEET][0]
        row[row.index(header) + 1] = value
        return client, backup

    def test_backup_restores_after_the_official_switches_change(self):
        from pokemon_box import official_check as oc
        from pokemon_box.restore import plan_restore
        for header, value, cell in ((oc.DETECT_HEADER, "ON", "P1"),
                                    (oc.APPROVAL_HEADER, "EB", "T1"),
                                    (oc.REGISTER_HEADER, "ON", "R1")):
            with self.subTest(cell=cell):
                client, backup = self._flip(header, value)
                steps = plan_restore(client, backup)
                self.assertIn(cell, {c["cell"] for c in steps["changes"]})


if __name__ == "__main__":
    unittest.main()
