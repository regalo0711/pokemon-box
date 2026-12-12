import io
import unittest
import urllib.error
from unittest import mock

from pokemon_box.pipeline import _apply_store_order, actions_report
from pokemon_box.sheets import SheetsClient


def _http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b'{"error": {}}'))


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RateLimitTest(unittest.TestCase):
    def client(self):
        client = SheetsClient("abc", "token")
        client.waits = []
        client.sleep = client.waits.append
        return client

    def test_429_is_sent_again_after_waiting(self):
        client = self.client()
        replies = [_http_error(429), _http_error(429), _Response(b'{"values": [[1]]}')]

        def opener(request, timeout):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with mock.patch("urllib.request.urlopen", opener):
            self.assertEqual(client.get_values("A1"), [[1]])
        self.assertEqual(client.waits, [15, 30])

    def test_429_gives_up_after_the_last_wait(self):
        client = self.client()

        def opener(request, timeout):
            raise _http_error(429)

        with mock.patch("urllib.request.urlopen", opener):
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                client.get_values("A1")
        self.assertEqual(client.waits, [15, 30, 60])

    def test_other_errors_are_not_retried(self):
        client = self.client()
        calls = []

        def opener(request, timeout):
            calls.append(1)
            raise _http_error(403)

        with mock.patch("urllib.request.urlopen", opener):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                client.get_values("A1")
        self.assertEqual((len(calls), client.waits), (1, []))


class StoreOrderLogTest(unittest.TestCase):
    def test_a_failed_log_write_does_not_stop_the_run(self):
        result = {"configured": [], "warnings": [], "order": "x",
                  "sheets": {"BOX価格比較": {"changed": True}},
                  "errors": {"ワンピBOX価格比較": "RuntimeError: 429"}}
        with mock.patch("pokemon_box.store_order.apply_configured_order", return_value=result), \
                mock.patch("pokemon_box.pipeline.append_run_log",
                           side_effect=RuntimeError("Sheets API HTTP 429")):
            self.assertIs(_apply_store_order(object()), result)


class CategoryFailureTest(unittest.TestCase):
    def test_a_stopped_category_counts_as_failed(self):
        text, notes, failed = actions_report({
            "stores": {}, "publish": {},
            "categories": {"one_piece_box": {"error": "duplicate product_id"}},
            "store_order": {"errors": {"ポケカセット価格比較": "見出し不一致"}}})
        self.assertEqual(failed, ["ワンピBOX価格比較"])
        self.assertTrue(any("店舗表示順" in n for n in notes))


if __name__ == "__main__":
    unittest.main()


class HistoryAfterStoppedRunTest(unittest.TestCase):
    """A run that stops after publishing still saves its history CSV, and the job still fails."""

    def run_main(self, run_all, argv):
        import os
        import sys
        import tempfile
        from pokemon_box import pipeline
        calls = []
        env = {"SPREADSHEET_ID": "abc", "ACCESS_TOKEN": "t", "HISTORY_SPREADSHEETS": "{}"}
        with tempfile.TemporaryDirectory() as raw, \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(sys, "argv", ["pipeline", "--mode", "publish",
                                                "--raw-dir", raw, *argv]), \
                mock.patch.object(pipeline, "run_all", run_all), \
                mock.patch.object(pipeline, "save_history",
                                  lambda *a, **k: calls.append(k) or ("saved", "ok", {})), \
                mock.patch.object(pipeline, "report_history", lambda *a, **k: None), \
                mock.patch.object(pipeline, "report_to_actions", lambda *a, **k: ["ワンピBOX価格比較"]):
            try:
                code = pipeline.main()
            except RuntimeError:
                code = "raised"
        return code, calls

    def test_history_is_saved_and_the_error_kept(self):
        def stops(*a, **k):
            raise RuntimeError("Sheets API HTTP 429")
        code, calls = self.run_main(stops, [])
        self.assertEqual((code, len(calls)), ("raised", 1))

    def test_a_stopped_category_fails_the_scheduled_run(self):
        code, calls = self.run_main(lambda *a, **k: {}, ["--fail-on-store-error"])
        self.assertEqual((code, len(calls)), (1, 1))
