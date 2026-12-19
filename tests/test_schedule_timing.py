"""定期実行の時刻：予定枠・開始遅延・処理時間の記録（APIの追加呼び出しなし）."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from pokemon_box import pipeline, schedule_timing as st
from pokemon_box.pipeline import run_all
from pokemon_box.sheet_logging import _log_header_row
from test_hokusai_pipeline import MASTERS, homura, hokusai_fixture, turn_on
from test_multi_shop import workbook
from test_scheduled_publish import WORKFLOW

JST = ZoneInfo("Asia/Tokyo")


def jst(*args) -> datetime:
    return datetime(*args, tzinfo=JST)


def log_row(slot: str, kind=st.KIND):
    return ["2026-12-11 10:00", "全店舗", kind, "info", 0, f"予定 {slot}｜開始 …"]


class SlotTests(unittest.TestCase):
    def test_the_latest_slot_at_or_before_the_start(self):
        self.assertEqual(st.planned_slot(jst(2026, 12, 13, 10, 42, 58)), jst(2026, 12, 13, 9, 7))
        self.assertEqual(st.planned_slot(jst(2026, 12, 13, 12, 7)), jst(2026, 12, 13, 12, 7))
        self.assertEqual(st.planned_slot(jst(2026, 12, 13, 12, 6, 59)), jst(2026, 12, 13, 9, 7))
        self.assertEqual(st.planned_slot(jst(2026, 12, 13, 15, 30)), jst(2026, 12, 13, 15, 7))
        # Before 09:07: the previous day's 19:07 (also across a month and year end).
        self.assertEqual(st.planned_slot(jst(2026, 12, 14, 0, 30)), jst(2026, 12, 13, 19, 7))
        self.assertEqual(st.planned_slot(jst(2027, 1, 1, 9, 0)), jst(2026, 12, 31, 19, 7))
        # UTC input is converted (00:07 UTC = 09:07 JST).
        self.assertEqual(st.planned_slot(datetime(2026, 12, 13, 1, 42, tzinfo=timezone.utc)),
                         jst(2026, 12, 13, 9, 7))

    def test_previous_and_next_slot(self):
        self.assertEqual(st.previous_slot(jst(2026, 12, 13, 9, 7)), jst(2026, 12, 12, 19, 7))
        self.assertEqual(st.previous_slot(jst(2026, 12, 13, 15, 7)), jst(2026, 12, 13, 12, 7))
        self.assertEqual(st.next_slot(jst(2026, 12, 13, 19, 7)), jst(2026, 12, 14, 9, 7))

    def test_durations_and_times(self):
        self.assertEqual(st.duration(timedelta(hours=1, minutes=35, seconds=40)), "1時間35分")
        self.assertEqual(st.duration(timedelta(minutes=3, seconds=12)), "3分12秒")
        self.assertEqual(st.duration(timedelta(minutes=57)), "57分")
        self.assertEqual(st.duration(timedelta(seconds=45)), "45秒")
        self.assertEqual(st.parse_time("2026-12-13T01:42:58Z"), jst(2026, 12, 13, 10, 42, 58))
        for bad in (None, "", "  ", "yesterday", "2026-12-13T01:42:58"):  # no zone: unknown
            self.assertIsNone(st.parse_time(bad))


class RecordTests(unittest.TestCase):
    def record(self, start, rows=None, *, job=True):
        return st.build_record(
            job_started_at=start if job else None, process_started_at=start + timedelta(seconds=25),
            fetch_started=start + timedelta(seconds=30), fetch_ended=start + timedelta(seconds=75),
            ended_at=start + timedelta(seconds=110), result="反映完了", log_rows=rows)

    def test_start_delay_and_processing_are_kept_apart(self):
        r = self.record(jst(2026, 12, 13, 10, 42, 58))
        self.assertEqual(r["planned"], jst(2026, 12, 13, 9, 7))
        self.assertEqual(r["delay"], timedelta(hours=1, minutes=35, seconds=58))
        self.assertEqual(r["prepare"], timedelta(seconds=25))
        self.assertEqual(r["processing"], timedelta(seconds=110))
        kind, status, count, detail, shop = st.log_entry(r)
        self.assertEqual((kind, status, count, shop), ("定期実行", "info", 95, "全店舗"))
        self.assertTrue(detail.startswith("予定 2026-12-13 09:07｜開始 2026-12-13 10:42:58（ジョブ開始）"
                                          "｜開始遅延 1時間35分｜"))
        self.assertIn("価格取得 10:43:28〜10:44:13（45秒）", detail)
        self.assertIn("終了 10:44:48｜処理時間 1分50秒（開始→記録）｜結果 反映完了", detail)
        self.assertNotIn("原因", detail)  # no cause is claimed
        self.assertLessEqual(len(detail), 500)

    def test_without_the_job_start_the_pipeline_start_is_used_and_labelled(self):
        r = self.record(jst(2026, 12, 13, 10, 42, 58), job=False)
        self.assertIn("処理開始で代用", st.log_entry(r)[3])
        self.assertIsNone(r["prepare"])
        self.assertNotIn("準備", st.summary_text(r))

    def test_a_run_starting_after_the_next_slot_notes_the_unrecorded_earlier_slot(self):
        # 09:07 was recorded; nothing for 12:07; this run starts at 15:30.
        rows = [log_row("2026-12-13 09:07")]
        r = self.record(jst(2026, 12, 13, 15, 30), rows)
        self.assertEqual(r["planned"], jst(2026, 12, 13, 15, 7))
        self.assertEqual(r["delay"], timedelta(minutes=23))
        kind, status, count, detail, _ = st.log_entry(r)
        self.assertEqual((status, count), ("warning", 23))
        self.assertIn("前の枠 2026-12-13 12:07 の定期実行の記録がありません", detail)
        self.assertIn("前の枠からの開始遅延は 3時間23分", detail)
        self.assertIn("可能性", detail)  # possibilities only, never a cause
        self.assertLessEqual(len(detail), 500)

    def test_the_same_slot_twice_is_noted(self):
        rows = [log_row("2026-12-13 12:07"), log_row("2026-12-13 15:07")]
        detail = st.log_entry(self.record(jst(2026, 12, 13, 16, 0), rows))[3]
        self.assertIn("同じ枠 2026-12-13 15:07 の記録が既にあります", detail)
        self.assertNotIn("前の枠", detail.split("同じ枠")[0].split("件数＝")[1])

    def test_no_note_on_the_first_record_or_when_the_previous_slot_ran(self):
        start = jst(2026, 12, 13, 15, 30)
        for rows in (None, [], [log_row("2026-12-13 12:07")],
                     # the log no longer reaches back to 12:07 (trimmed): nothing claimed
                     [log_row("2026-12-13 12:08", kind="全件取得")]):
            self.assertEqual(self.record(start, rows)["notes"], [], rows)
        # Rows of other kinds and odd 詳細 are ignored.
        self.assertEqual(st.recorded_slots([["x", "全店舗", "定期実行", "info", 0, "予定 ??"],
                                            log_row("2026-12-13 09:07", kind="全件取得")]), set())

    def test_summary_shows_delay_preparation_fetch_and_processing(self):
        r = self.record(jst(2026, 12, 13, 10, 42, 58))
        text = st.summary_text(r, finished_at=r["started"] + timedelta(seconds=150),
                               final_result="反映完了")
        for part in ("## 定期実行の時刻", "| 予定（基準枠） | 2026-12-13 09:07 |",
                     "| 開始遅延（予定→開始） | 1時間35分 |",
                     "| 準備（チェックアウト・認証・接続確認） | 25秒 |",
                     "| 価格取得 | 10:43:28〜10:44:13（45秒） |",
                     "| 処理時間（開始→記録） | 1分50秒 |",
                     "| 処理時間（開始→ステップ終了） | 2分30秒 |", "原因はここでは判定していません"):
            self.assertIn(part, text)

    def test_only_scheduled_runs_get_a_timing_holder(self):
        now = datetime(2026, 12, 13, 1, 43, tzinfo=timezone.utc)
        self.assertIsNone(st.timing_from_env({"GITHUB_EVENT_NAME": "workflow_dispatch",
                                              "JOB_STARTED_AT": "2026-12-13T01:42:58Z"}, now=now))
        self.assertIsNone(st.timing_from_env({}, now=now))
        timing = st.timing_from_env({"GITHUB_EVENT_NAME": "schedule",
                                     "JOB_STARTED_AT": "2026-12-13T01:42:58Z"}, now=now)
        self.assertEqual(timing, {"job_started_at": jst(2026, 12, 13, 10, 42, 58),
                                  "process_started_at": now})


class Counting:
    """Counts every API request of a fake client."""

    def __init__(self, inner):
        self._inner, self.calls = inner, []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr) or name.startswith("_"):
            return attr

        def call(*args, **kwargs):
            self.calls.append(name)
            return attr(*args, **kwargs)
        return call


NOW = jst(2026, 12, 13, 10, 44)


class RunAllTests(unittest.TestCase):
    def publish(self, timing, client=None):
        client = client or workbook(*MASTERS)
        turn_on(client, "北斎")
        fakes = {"homura": homura(("ハドウシーカー", "シュリンクあり", 6500)),
                 "hokusai": hokusai_fixture()}
        counting = Counting(client)
        run_all(counting, only=("homura", "hokusai"), factory=lambda s: fakes[s.shop_id],
                now=lambda: NOW, timing=timing)
        log = client.grids["設定・ログ"]
        return counting.calls, log[_log_header_row(log):], client

    def test_a_scheduled_run_writes_one_row_with_the_other_rows_and_no_extra_request(self):
        manual_calls, manual_log, _ = self.publish(None)
        self.assertFalse([r for r in manual_log if r[2] == "定期実行"])  # manual: no row
        timing = {"job_started_at": jst(2026, 12, 13, 10, 42, 58),
                  "process_started_at": jst(2026, 12, 13, 10, 43, 20)}
        calls, log, _ = self.publish(timing)
        self.assertEqual(calls, manual_calls)  # the same requests, in the same order
        rows = [r for r in log if r[2] == "定期実行"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1:5], ["全店舗", "定期実行", "info", 95])
        self.assertIn("予定 2026-12-13 09:07", rows[0][5])
        self.assertIn("価格取得 10:44:00〜10:44:00", rows[0][5])
        self.assertIn("結果 反映完了", rows[0][5])
        self.assertEqual(timing["record"]["fetch_started"], NOW)

    def test_a_broken_timing_record_never_fails_the_published_run(self):
        """Review F: an absurd job start (year 1) makes the slot maths raise;
        prices stay published, the run log is written, no 定期実行 row."""
        from datetime import datetime, timezone
        timing = {"job_started_at": datetime(1, 1, 1, tzinfo=timezone.utc),
                  "process_started_at": jst(2026, 12, 13, 10, 43, 20)}
        calls, log, client = self.publish(timing)
        self.assertFalse([r for r in log if r[2] == "定期実行"])
        self.assertTrue([r for r in log if r[2] != "定期実行"])
        self.assertNotIn("record", timing)

    def test_the_next_scheduled_run_after_a_skipped_slot_says_so(self):
        timing = {"job_started_at": jst(2026, 12, 13, 10, 42, 58),
                  "process_started_at": jst(2026, 12, 13, 10, 43)}
        _, _, client = self.publish(timing)
        # The 12:07 slot leaves no row; the next run starts at 15:40 (after 15:07).
        later = {"job_started_at": jst(2026, 12, 13, 15, 40),
                 "process_started_at": jst(2026, 12, 13, 15, 40, 30)}
        _, log, _ = self.publish(later, client)
        rows = [r for r in log if r[2] == "定期実行"]
        self.assertEqual([r[3] for r in rows], ["info", "warning"])
        self.assertIn("予定 2026-12-13 15:07", rows[1][5])
        self.assertIn("前の枠 2026-12-13 12:07 の定期実行の記録がありません", rows[1][5])

    def test_a_stopped_write_still_records_the_row_in_the_same_append(self):
        timing = {"job_started_at": jst(2026, 12, 13, 10, 42, 58),
                  "process_started_at": jst(2026, 12, 13, 10, 43)}
        client = workbook(*MASTERS)
        with mock.patch.object(pipeline, "publish_prices",
                               side_effect=RuntimeError("identity mismatch")):
            with self.assertRaises(RuntimeError):
                self.publish(timing, client)
        self.assertIn("結果 商品照合エラー", st.log_entry(timing["record"])[3])
        log = client.grids["設定・ログ"]
        kinds = [r[2] for r in log[_log_header_row(log):] if r and r[0]]
        self.assertEqual(kinds[-2:], ["商品照合エラー", "定期実行"])


class MainSummaryTests(unittest.TestCase):
    def main(self, event):
        def fake_run_all(client, **kwargs):
            timing = kwargs["timing"]
            if timing is not None:
                pipeline._schedule_entry(timing, None, timing["process_started_at"]
                                         + timedelta(seconds=60), "反映完了")
            return {"publish": {}, "stores": {}}
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {"SPREADSHEET_ID": "x", "ACCESS_TOKEN": "y", "GITHUB_STEP_SUMMARY": str(summary),
                   "GITHUB_EVENT_NAME": event, "JOB_STARTED_AT": "2026-12-13T01:42:58Z"}
            with mock.patch.dict(os.environ, env), \
                    mock.patch("sys.argv", ["pipeline", "--mode", "publish"]), \
                    mock.patch("pokemon_box.sheets.SheetsClient"), \
                    mock.patch.object(pipeline, "run_all", side_effect=fake_run_all), \
                    mock.patch("builtins.print"):
                pipeline.main()
            return summary.read_text(encoding="utf-8")

    def test_scheduled_runs_show_the_timing_and_manual_runs_do_not(self):
        text = self.main("schedule")
        self.assertIn("## 定期実行の時刻", text)
        self.assertIn("| 開始遅延（予定→開始） | 1時間35分 |", text)
        self.assertIn("| 結果 | 反映完了", text)
        self.assertNotIn("定期実行の時刻", self.main("workflow_dispatch"))


class WorkflowTests(unittest.TestCase):
    def test_the_job_start_is_recorded_first_without_any_api_call(self):
        steps = WORKFLOW[WORKFLOW.index("    steps:"):]
        first = steps[steps.index("- name:"):steps.index("\n      - name:", steps.index("- name:"))]
        self.assertIn("name: Record the job start time", first)
        self.assertIn('echo "JOB_STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$GITHUB_ENV"', first)
        self.assertNotIn("${{", first)
        self.assertNotIn("curl", first)
        self.assertEqual(WORKFLOW.count("cron:"), 1)
        self.assertIn("- cron: '7 0,3,6,10 * * *'", WORKFLOW)  # times unchanged


if __name__ == "__main__":
    unittest.main()


def launch(kind, slot, requested=None, targets=""):
    text = f"{kind};{slot.isoformat()};{(requested or slot).isoformat()}"
    return st.parse_launch(text + (f";{targets}" if targets else ""))


class LaunchTests(unittest.TestCase):
    """GAS launch: own slot, 起動要求, 13:30 target, duplicate skip."""

    def test_the_launch_input_is_read_or_refused(self):
        got = launch("resale", jst(2026, 12, 20, 13, 0), jst(2026, 12, 20, 13, 1), "a, b")
        self.assertEqual((got["kind"], got["slot"], got["targets"]),
                         ("resale", jst(2026, 12, 20, 13, 0), ("a", "b")))
        self.assertIsNone(st.parse_launch(" "))
        for bad in ("normal;x;y", "other;2026-12-20T13:00+09:00;2026-12-20T13:00+09:00", "normal"):
            with self.assertRaises(ValueError):
                st.parse_launch(bad)

    def test_a_launch_gets_a_timing_holder_only_when_dispatched(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch",
               "LAUNCH": "normal;2026-12-20T13:00:00+09:00;2026-12-20T13:00:20+09:00"}
        self.assertEqual(st.timing_from_env(env, now=NOW)["launch"]["slot"], jst(2026, 12, 20, 13))
        self.assertIsNone(st.timing_from_env({"GITHUB_EVENT_NAME": "workflow_dispatch"}))

    def record(self, slot, ended, result="反映完了", rows=None, kind="normal"):
        return st.build_record(job_started_at=slot + timedelta(minutes=2),
                               process_started_at=slot + timedelta(minutes=3),
                               fetch_started=slot + timedelta(minutes=3),
                               fetch_ended=slot + timedelta(minutes=4), ended_at=ended,
                               result=result, log_rows=rows,
                               launch=launch(kind, slot, slot + timedelta(seconds=20)))

    def test_the_1300_slot_is_judged_against_1330(self):
        slot = jst(2026, 12, 20, 13, 0)
        ok = st.log_entry(self.record(slot, jst(2026, 12, 20, 13, 6)))
        self.assertEqual(ok[:3], ("定期実行", "info", 2))
        for text in ("予定 2026-12-20 13:00", "起動 GAS", "起動要求 2026-12-20 13:00:20",
                     "価格取得 13:03:00〜13:04:00", "終了 13:06:00", "13:30目標 達成"):
            self.assertIn(text, ok[3])
        late = st.log_entry(self.record(slot, jst(2026, 12, 20, 13, 42)))
        self.assertEqual(late[1], "error")
        self.assertIn("13:30目標 未達（反映 13:42:00、結果 反映完了）", late[3])
        stopped = st.log_entry(self.record(slot, jst(2026, 12, 20, 13, 10), result="停止"))
        self.assertIn("13:30目標 未達", stopped[3])
        other = st.log_entry(self.record(jst(2026, 12, 20, 15, 30), jst(2026, 12, 20, 16, 30)))
        self.assertNotIn("13:30目標", other[3])

    def test_the_1330_run_reports_a_1300_slot_that_never_ran(self):
        slot = jst(2026, 12, 20, 13, 30)
        missing = st.log_entry(self.record(slot, jst(2026, 12, 20, 13, 36)))
        self.assertEqual(missing[1], "error")
        self.assertIn("13:00の更新 未実行（2026-12-20 13:00 の記録なし）", missing[3])
        rows = [log_row("2026-12-20 13:00")]
        ran = st.log_entry(self.record(slot, jst(2026, 12, 20, 13, 36), rows=rows))
        self.assertNotIn("未実行", ran[3])

    def test_resale_rows_are_their_own_kind(self):
        row = st.log_entry(self.record(jst(2026, 12, 20, 13, 0), jst(2026, 12, 20, 13, 5),
                                       kind="resale"))
        self.assertEqual(row[0], "再販更新")
        self.assertIn("起動 GAS（再販）", row[3])
        self.assertNotIn("13:30目標", row[3])

    def gas_row(self, slot, start, kind=st.KIND, result="反映完了"):
        return ["", "全店舗", kind, "info", 0,
                f"予定 {slot}｜起動 GAS｜開始 {start}（ジョブ開始）｜結果 {result}"]

    def test_duplicate_updates_are_skipped(self):
        rows = [self.gas_row("2026-12-20 13:00", "2026-12-20 13:02:00")]
        same = {"launch": launch("normal", jst(2026, 12, 20, 13, 0)),
                "process_started_at": NOW}
        self.assertIn("反映済みのため省略", st.skip_reason(same, rows, jst(2026, 12, 20, 13, 9)))
        failed = [self.gas_row("2026-12-20 13:00", "2026-12-20 13:02:00", result="停止")]
        self.assertIsNone(st.skip_reason(same, failed, jst(2026, 12, 20, 13, 9)))
        nxt = {"launch": launch("normal", jst(2026, 12, 20, 13, 30)), "process_started_at": NOW}
        self.assertIsNone(st.skip_reason(nxt, rows, jst(2026, 12, 20, 13, 31)))
        # Backup cron (12:07 slot, started late at 13:20): GAS covered it.
        cron = {"job_started_at": jst(2026, 12, 20, 13, 20), "process_started_at": NOW}
        self.assertIn("予備cron", st.skip_reason(cron, rows, jst(2026, 12, 20, 13, 21)))
        # Before the GAS launch is in use the cron always runs.
        cron_rows = [log_row("2026-12-20 12:07")]
        self.assertIsNone(st.skip_reason(cron, cron_rows, jst(2026, 12, 20, 13, 21)))
        # Resale: skipped within 10 minutes of any update.
        resale = {"launch": launch("resale", jst(2026, 12, 20, 13, 0)), "process_started_at": NOW}
        self.assertIn("再販更新", st.skip_reason(resale, rows, jst(2026, 12, 20, 13, 8)))
        self.assertIsNone(st.skip_reason(resale, rows, jst(2026, 12, 20, 13, 13)))


class LaunchRunAllTests(unittest.TestCase):
    publish = RunAllTests.publish

    def test_a_skipped_update_touches_no_store_and_writes_one_log_row(self):
        client = workbook(*MASTERS)
        first = {"launch": launch("normal", jst(2026, 12, 13, 10, 30)),
                 "job_started_at": jst(2026, 12, 13, 10, 42),
                 "process_started_at": jst(2026, 12, 13, 10, 43)}
        _, log, client = self.publish(first, client)
        self.assertEqual(len([r for r in log if r[2] == "定期実行"]), 1)
        again = {"launch": launch("normal", jst(2026, 12, 13, 10, 30)),
                 "process_started_at": jst(2026, 12, 13, 10, 44)}
        fakes_called = []
        turn_on(client, "北斎")
        result = run_all(client, only=("homura",), now=lambda: NOW, timing=again,
                         factory=lambda s: fakes_called.append(s) or homura())
        self.assertIn("反映済みのため省略", result["skipped"])
        self.assertEqual(fakes_called, [])
        log = client.grids["設定・ログ"]
        rows = log[_log_header_row(log):]
        self.assertEqual([r[2] for r in rows].count("重複省略"), 1)
        self.assertEqual([r[2] for r in rows].count("定期実行"), 1)

    def test_the_resale_block_at_the_right_edge_is_never_touched(self):
        """The 再販モード設定 block the launcher reads sits right of every
        GitHub block; a resale update publishes BOX and leaves it as it is."""
        client = workbook(*MASTERS)
        grid = client.grids["設定・ログ"]
        block = [["再販モード設定", "（起動用GASが読む）"], ["モード", "再販"], ["対象商品", "a,b"],
                 ["更新間隔（分）", 30], ["開始日時", "2026-12-13 10:00"],
                 ["終了日時", "2026-12-13 20:00"], ["状態", ""]]
        for i, pair in enumerate(block):
            row = grid[i]
            row.extend([""] * (85 - len(row)))
            row[85:87] = pair
        before = [list(grid[i][85:87]) for i in range(len(block))]
        timing = {"launch": launch("resale", jst(2026, 12, 13, 10, 40), targets="a,b"),
                  "job_started_at": jst(2026, 12, 13, 10, 42),
                  "process_started_at": jst(2026, 12, 13, 10, 43)}
        _, log, client = self.publish(timing, client)
        grid = client.grids["設定・ログ"]
        self.assertEqual([list(grid[i][85:87]) for i in range(len(block))], before)
        rows = [r for r in log if r[2] == "再販更新"]
        self.assertEqual(len(rows), 1)
        self.assertIn("対象商品 2件（今回はBOX全件を更新）", rows[0][5])
