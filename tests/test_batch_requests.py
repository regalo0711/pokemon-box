"""values:batchGet / values:batchUpdate helpers, the 429 resend through them,
and the combined 設定・ログ write that never overwrites hand edits."""
import io
import json
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from unittest import mock

from pokemon_box.sheet_logging import (TRIM_ROOM, log_capacity, _log_header_row, append_run_logs,
                                       read_layout, store_settings, write_run_records)
from pokemon_box.sheet_logging import latest_log_detail, previous_label_counts
from pokemon_box.sheet_schema import LOG_SHEET, SORT_OPTIONS
from pokemon_box.sheets import SheetsClient, get_many

from test_multi_shop import workbook

T = datetime(2026, 12, 13, 3, tzinfo=timezone.utc)


def _http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b'{"error": {}}'))


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Recording:
    """urlopen stand-in: records requests, replies from a queue."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return _Response(json.dumps(reply).encode("utf-8"))


def client():
    c = SheetsClient("abc", "token")
    c.waits = []
    c.sleep = c.waits.append
    return c


RANGES = ["'設定・ログ'!A1:Z1", "'BOX価格比較'!A1:DT1000", "'観測_2026-12'!A2:C"]


class BatchGetTests(unittest.TestCase):
    def test_request_shape_and_range_encoding(self):
        opener = Recording({"valueRanges": [{"values": [["表示順"]]}, {"values": [[1, 2]]}, {}]})
        with mock.patch("urllib.request.urlopen", opener):
            out = client().batch_get_values(RANGES)
        self.assertEqual(out, [[["表示順"]], [[1, 2]], []])  # a range without values: []
        (request,) = opener.requests
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        url = urllib.parse.urlsplit(request.full_url)
        self.assertEqual(url.path, "/v4/spreadsheets/abc/values:batchGet")
        # Every special character of a range is percent-encoded (no raw ' ! : or spaces).
        self.assertNotRegex(url.query, r"[' !:]")
        self.assertIn("ranges=%27%E8%A8%AD", url.query)
        query = urllib.parse.parse_qs(url.query)
        self.assertEqual(query["ranges"], RANGES)  # order kept
        self.assertEqual(query["valueRenderOption"], ["UNFORMATTED_VALUE"])

    def test_formula_render_and_bad_arguments(self):
        opener = Recording({"valueRanges": [{"values": [["=A1"]]}]})
        with mock.patch("urllib.request.urlopen", opener):
            self.assertEqual(client().batch_get_values(RANGES[:1], "FORMULA"), [[["=A1"]]])
        self.assertIn("valueRenderOption=FORMULA", opener.requests[0].full_url)
        with self.assertRaises(ValueError):
            client().batch_get_values([])
        with self.assertRaises(ValueError):
            client().batch_get_values(RANGES, "FORMATTED_VALUE")

    def test_a_short_reply_is_an_error_not_a_shifted_result(self):
        with mock.patch("urllib.request.urlopen", Recording({"valueRanges": [{}]})):
            with self.assertRaisesRegex(RuntimeError, "1 of 3"):
                client().batch_get_values(RANGES)

    def test_get_many_uses_one_request_or_falls_back_range_by_range(self):
        class Plain:
            def __init__(self):
                self.calls = []

            def get_values(self, range_a1):
                self.calls.append(range_a1)
                return [[range_a1]]
        plain = Plain()
        self.assertEqual(get_many(plain, RANGES), [[[r]] for r in RANGES])
        self.assertEqual(plain.calls, RANGES)
        opener = Recording({"valueRanges": [{}, {}, {}]})
        with mock.patch("urllib.request.urlopen", opener):
            get_many(client(), RANGES)
        self.assertEqual(len(opener.requests), 1)


class BatchUpdateTests(unittest.TestCase):
    def test_request_shape(self):
        opener = Recording({"totalUpdatedCells": 2})
        data = [{"range": "'設定・ログ'!F2", "values": [["success"]]},
                {"range": "'設定・ログ'!A20:F20", "values": [["t", "全店舗", "x", "info", 0, "d"]]}]
        with mock.patch("urllib.request.urlopen", opener):
            client().batch_update_values(data)
        (request,) = opener.requests
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/v4/spreadsheets/abc/values:batchUpdate"))
        self.assertEqual(json.loads(request.data), {"valueInputOption": "RAW", "data": data})


class RateLimitThroughBatchesTests(unittest.TestCase):
    def test_batch_get_is_sent_again_after_429(self):
        c = client()
        opener = Recording(_http_error(429), _http_error(429),
                           {"valueRanges": [{"values": [[1]]}]})
        with mock.patch("urllib.request.urlopen", opener):
            self.assertEqual(c.batch_get_values(RANGES[:1]), [[[1]]])
        self.assertEqual(c.waits, [15, 30])
        self.assertEqual(len({r.full_url for r in opener.requests}), 1)  # the same request

    def test_batch_update_is_sent_again_after_429(self):
        c = client()
        opener = Recording(_http_error(429), {})
        with mock.patch("urllib.request.urlopen", opener):
            c.batch_update_values([{"range": "'設定・ログ'!F2", "values": [["ok"]]}])
        self.assertEqual(c.waits, [15])
        self.assertEqual(opener.requests[0].data, opener.requests[1].data)

    def test_batch_calls_give_up_after_15_30_60(self):
        for call in (lambda c: c.batch_get_values(RANGES),
                     lambda c: c.batch_update_values([{"range": "'x'!A1", "values": [[1]]}])):
            c = client()
            opener = Recording(*[_http_error(429)] * 4)
            with mock.patch("urllib.request.urlopen", opener):
                with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                    call(c)
            self.assertEqual(c.waits, [15, 30, 60])
            self.assertEqual(len(opener.requests), 4)

    def test_other_errors_are_not_retried(self):
        c = client()
        opener = Recording(_http_error(400))
        with mock.patch("urllib.request.urlopen", opener):
            with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
                c.batch_get_values(RANGES)
        self.assertEqual((len(opener.requests), c.waits), (1, []))


class Counting:
    def __init__(self, inner):
        self.inner, self.reads, self.writes = inner, 0, 0

    def get_values(self, *a, **k):
        self.reads += 1
        return self.inner.get_values(*a, **k)

    def batch_get_values(self, *a, **k):
        self.reads += 1
        return self.inner.batch_get_values(*a, **k)

    def metadata(self):
        self.reads += 1
        return self.inner.metadata()

    def batch_update_values(self, *a, **k):
        self.writes += 1
        return self.inner.batch_update_values(*a, **k)

    def update_values(self, *a, **k):
        self.writes += 1
        return self.inner.update_values(*a, **k)


class RunRecordTests(unittest.TestCase):
    def logs(self, sheet):
        rows = sheet.grids[LOG_SHEET]
        return [r[:6] for r in rows[_log_header_row(rows):] if r]

    def test_statuses_and_logs_are_one_read_and_one_write(self):
        sheet = workbook()
        settings = store_settings(read_layout(sheet), "マサイ")
        counting = Counting(sheet)
        read_layout(counting)  # the run's first read locates the layout (cached)
        counting.reads = 0
        entries = [("全件取得", "success", 3, "件数 {}", "マサイ"),
                   ("状態別件数", "info", 2, "未開封", "マサイ")]
        write_run_records(counting, [(settings, {"シュリンクあり": 3}, T, "success",
                                      {"warning": "", "error": ""})], entries, now=T)
        # One read of the rows (after the A1 / F1:K1 layout check) and one write.
        self.assertEqual((counting.reads, counting.writes), (2, 1))
        self.assertEqual([r[1:5] for r in self.logs(sheet)],
                         [["マサイ", "全件取得", "success", 3], ["マサイ", "状態別件数", "info", 2]])
        row = sheet.grids[LOG_SHEET][settings["row_number"] - 1]
        self.assertEqual(row[settings["columns"]["取得状態"]], "成功（success）")

    def test_hand_edits_during_the_run_are_kept(self):
        sheet = workbook()
        settings = store_settings(read_layout(sheet), "マサイ")  # read at the start of the run
        # While stores are collected, staff insert a row above the store rows
        # and add a note under the log.
        sheet.batch_update([{"insertDimension": {"range": {
            "sheetId": sheet.ids[LOG_SHEET], "dimension": "ROWS", "startIndex": 1, "endIndex": 2}}}])
        sheet.grids[LOG_SHEET][1] = ["メモ"] + [""] * 9
        header = _log_header_row(sheet.grids[LOG_SHEET])
        sheet.grids[LOG_SHEET].insert(header, ["手入力", "スタッフ", "メモ", "info", 0, "消さない"])
        write_run_records(sheet, [(settings, {"シュリンクあり": 5}, T, "success",
                                   {"warning": "", "error": ""})],
                          [("全件取得", "success", 5, "x", "マサイ")], now=T)
        layout = read_layout(sheet)
        row_number, row = layout["stores"]["マサイ"]
        self.assertEqual(row_number, settings["row_number"] + 1)  # found again by name
        self.assertEqual(row[layout["columns"]["シュリンクあり件数"]], 5)
        self.assertEqual(sheet.grids[LOG_SHEET][1][0], "メモ")
        logs = self.logs(sheet)
        self.assertEqual(logs[0][5], "消さない")
        self.assertEqual(logs[1][2:6], ["全件取得", "success", 5, "x"])

    def test_a_full_log_keeps_the_newest_rows(self):
        sheet = workbook()
        header = _log_header_row(sheet.grids[LOG_SHEET])
        capacity = log_capacity(header)
        for n in range(capacity):
            sheet.grids[LOG_SHEET].append(["t", "店", "k", "info", n, f"old{n}"])
        append_run_logs(sheet, [("k", "info", 0, f"new{n}", "店") for n in range(3)], now=T)
        logs = [r for r in self.logs(sheet) if any(r)]
        self.assertEqual(len(logs), capacity - TRIM_ROOM)  # room left for later runs (E14)
        self.assertEqual([r[5] for r in logs[-4:]], [f"old{capacity - 1}", "new0", "new1", "new2"])
        self.assertEqual(logs[0][5], f"old{TRIM_ROOM + 3}")
        self.assertEqual(_log_header_row(sheet.grids[LOG_SHEET]), header)  # heading untouched


class LogRetentionTests(unittest.TestCase):
    """E14: the run log is bounded; failures and the memory rows stay longest."""

    def fill(self, rows):
        sheet = workbook()
        header = _log_header_row(sheet.grids[LOG_SHEET])
        capacity = log_capacity(header)
        sheet.grids[LOG_SHEET] += [list(r) for r in rows(capacity)]
        return sheet, header, capacity

    def written(self, sheet):
        rows = sheet.grids[LOG_SHEET]
        return [r[:6] for r in rows[_log_header_row(rows):] if any(r)]

    def test_failures_outlive_ordinary_rows(self):
        def rows(capacity):
            old_errors = [["t", "北斎", "取得失敗", "error", 0, f"err{n}"] for n in range(50)]
            old_warn = [["t", "マサイ", "件数急減", "warning", 1, f"warn{n}"] for n in range(10)]
            ordinary = [["t", "ホムラ", "全件取得", "success", 1, f"ok{n}"]
                        for n in range(capacity - 60)]
            return old_errors + old_warn + ordinary
        sheet, _, capacity = self.fill(rows)
        append_run_logs(sheet, [("全件取得", "success", 1, "new", "ホムラ")], now=T)
        details = [r[5] for r in self.written(sheet)]
        self.assertEqual(len(details), capacity - TRIM_ROOM)
        for n in range(50):
            self.assertIn(f"err{n}", details)  # every old failure is still there
        self.assertIn("warn9", details)
        self.assertNotIn("ok0", details)
        self.assertEqual(details[-1], "new")
        self.assertEqual(details[:2], ["err0", "err1"])  # order kept

    def test_the_memory_rows_are_never_trimmed(self):
        def rows(capacity):
            memory = [["t", "ラウンジ", "状態別件数", "info", 7, "未開封"],
                      ["t", "全店舗", "表示順", "info", 0, "商品名順"]]
            return memory + [["t", "北斎", "取得失敗", "error", 0, f"e{n}"]
                             for n in range(capacity - 2)]
        sheet, _, _ = self.fill(rows)
        append_run_logs(sheet, [("全件取得", "success", 1, "new", "ホムラ")], now=T)
        rows = sheet.grids[LOG_SHEET]
        self.assertEqual(previous_label_counts(None, "ラウンジ", rows), {"未開封": 7})
        self.assertEqual(latest_log_detail(None, "表示順", "info", SORT_OPTIONS, rows=rows),
                         "商品名順")
        self.assertNotIn("e0", [r[5] for r in self.written(sheet)])  # oldest failure went

    def test_after_a_trim_the_next_runs_only_append(self):
        sheet, header, capacity = self.fill(
            lambda capacity: [["t", "店", "k", "info", n, f"old{n}"] for n in range(capacity)])
        append_run_logs(sheet, [("k", "info", 0, "first", "店")], now=T)
        writes = []
        original = sheet.update_values
        sheet.update_values = lambda r, v: writes.append((r, v)) or original(r, v)
        append_run_logs(sheet, [("k", "info", 0, "second", "店")], now=T)
        first_free = header + 1 + capacity - TRIM_ROOM
        self.assertEqual(writes[0][0], f"'{LOG_SHEET}'!A{first_free}:F{first_free}")
        self.assertEqual([r[5] for r in self.written(sheet)][-2:], ["first", "second"])


if __name__ == "__main__":
    unittest.main()
