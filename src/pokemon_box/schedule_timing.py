"""Start delay of scheduled runs (no extra API request, no cron change).

GitHub creates a scheduled run some time after its cron time; it does not
say which cron time a run belongs to.  This module only records what the
job itself can see:

* 予定（基準枠）: the latest JST slot (09:07 / 12:07 / 15:07 / 19:07) at or
  before the job start.  A run that starts after the next slot time is
  therefore counted from that later slot; when the run log has no 定期実行
  row for the slot before it, the row says so and also gives the delay
  counted from that earlier slot (the run may be that slot's late run, or
  that slot may not have run).  No cause is claimed.
* 開始: the job start (``JOB_STARTED_AT``, written by the workflow's first
  step; any wait for a running manual job in the same concurrency group is
  included).  Without it the pipeline's own start is used and labelled so.
* 開始遅延 = 開始 − 予定; 準備 = pipeline start − job start (checkout,
  authentication, connection test); 価格取得 = first to last store access;
  処理時間 = job start → the 設定・ログ write.

Only scheduled runs are recorded (manual runs have no slot).
"""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
SLOTS = ((9, 7), (12, 7), (15, 7), (19, 7))  # cron '7 0,3,6,10 * * *' in JST
KIND = "定期実行"
SHOP = "全店舗"
_PLANNED = "予定 "


def parse_time(text: str | None) -> datetime | None:
    """ISO-8601 time from the environment (e.g. 2026-12-13T01:42:58Z), or None."""
    if not text or not str(text).strip():
        return None
    try:
        value = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else None


def planned_slot(at: datetime) -> datetime:
    """The latest slot at or before ``at`` (JST; may be the previous day)."""
    local = at.astimezone(JST)
    for days in range(0, 3):
        day = (local - timedelta(days=days)).date()
        for hour, minute in reversed(SLOTS):
            slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=JST)
            if slot <= local:
                return slot
    raise AssertionError("unreachable")  # pragma: no cover


def previous_slot(slot: datetime) -> datetime:
    return planned_slot(slot - timedelta(seconds=1))


def next_slot(slot: datetime) -> datetime:
    local = slot.astimezone(JST)
    for days in range(0, 2):
        day = (local + timedelta(days=days)).date()
        for hour, minute in SLOTS:
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=JST)
            if candidate > local:
                return candidate
    raise AssertionError("unreachable")  # pragma: no cover


def duration(delta: timedelta) -> str:
    """Japanese duration: 45秒 / 3分12秒 / 1時間35分."""
    seconds = max(0, int(delta.total_seconds()))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}時間{minutes}分"
    if minutes:
        return f"{minutes}分{secs}秒" if secs else f"{minutes}分"
    return f"{secs}秒"


def _slot_text(slot: datetime) -> str:
    return slot.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def _clock(at: datetime, *, date: bool = False) -> str:
    return at.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S" if date else "%H:%M:%S")


def recorded_slots(rows: list[list[object]] | None) -> set[datetime]:
    """Slots of the 定期実行 rows already in the run log (as read at the start)."""
    found = set()
    for row in rows or []:
        row = (list(row) + [""] * 6)[:6]
        if row[2] != KIND or not isinstance(row[5], str) or not row[5].startswith(_PLANNED):
            continue
        try:
            value = datetime.strptime(row[5][len(_PLANNED):len(_PLANNED) + 16], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        found.add(value.replace(tzinfo=JST))
    return found


def build_record(*, job_started_at: datetime | None, process_started_at: datetime,
                 fetch_started: datetime | None, fetch_ended: datetime | None,
                 ended_at: datetime, result: str,
                 log_rows: list[list[object]] | None = None) -> dict:
    """Everything shown in the Actions summary and the 設定・ログ row."""
    start = job_started_at or process_started_at
    source = "ジョブ開始" if job_started_at else "処理開始で代用（ジョブ開始時刻なし）"
    slot = planned_slot(start)
    previous = previous_slot(slot)
    notes = []
    recorded = recorded_slots(log_rows)
    # Only when the log reaches back past the previous slot is a missing row
    # meaningful (the first run, or a trimmed log, says nothing).
    if recorded and min(recorded) <= previous and previous not in recorded:
        notes.append(f"前の枠 {_slot_text(previous)} の定期実行の記録がありません"
                     "（その枠の実行が遅れてこの実行になった、またはその枠が実行されなかった可能性。"
                     f"前の枠からの開始遅延は {duration(start - previous)}）")
    if slot in recorded:
        notes.append(f"同じ枠 {_slot_text(slot)} の記録が既にあります"
                     "（前の枠の実行が遅れてこの枠として記録された可能性）")
    return {"planned": slot, "started": start, "start_source": source,
            "delay": start - slot,
            "prepare": (process_started_at - job_started_at) if job_started_at else None,
            "fetch_started": fetch_started, "fetch_ended": fetch_ended,
            "ended": ended_at, "processing": ended_at - start,
            "next_slot": next_slot(slot), "result": result, "notes": notes}


def log_entry(record: dict) -> tuple:
    """One run-log row (kind, status, count, detail, shop); 件数 = 開始遅延（分）."""
    parts = [f"{_PLANNED}{_slot_text(record['planned'])}",
             f"開始 {_clock(record['started'], date=True)}（{record['start_source']}）",
             f"開始遅延 {duration(record['delay'])}"]
    if record["fetch_started"] and record["fetch_ended"]:
        parts.append(f"価格取得 {_clock(record['fetch_started'])}〜{_clock(record['fetch_ended'])}"
                     f"（{duration(record['fetch_ended'] - record['fetch_started'])}）")
    parts += [f"終了 {_clock(record['ended'])}",
              f"処理時間 {duration(record['processing'])}（開始→記録）",
              f"結果 {record['result']}", "件数＝開始遅延（分）"]
    parts += record["notes"]
    status = "warning" if record["notes"] else "info"
    return (KIND, status, int(record["delay"].total_seconds() // 60), "｜".join(parts), SHOP)


def summary_text(record: dict, *, finished_at: datetime | None = None,
                 final_result: str = "") -> str:
    """Markdown section for the Actions summary (start delay apart from processing)."""
    rows = [("予定（基準枠）", _slot_text(record["planned"])),
            ("開始", f"{_clock(record['started'], date=True)}（{record['start_source']}）"),
            ("開始遅延（予定→開始）", duration(record["delay"]))]
    if record["prepare"] is not None:
        rows.append(("準備（チェックアウト・認証・接続確認）", duration(record["prepare"])))
    if record["fetch_started"] and record["fetch_ended"]:
        rows.append(("価格取得", f"{_clock(record['fetch_started'])}〜{_clock(record['fetch_ended'])}"
                                 f"（{duration(record['fetch_ended'] - record['fetch_started'])}）"))
    rows.append(("設定・ログ記録", _clock(record["ended"])))
    rows.append(("処理時間（開始→記録）", duration(record["processing"])))
    if finished_at is not None:
        rows.append(("処理時間（開始→ステップ終了）", duration(finished_at - record["started"])))
    rows.append(("結果", final_result or record["result"]))
    lines = ["", "## 定期実行の時刻", "", "| 項目 | 値 |", "| --- | --- |"]
    lines += [f"| {k} | {v} |" for k, v in rows]
    lines += [f"- {note}" for note in record["notes"]]
    lines.append("- 開始遅延はGitHubが定期実行を開始するまでの時間、処理時間はこのジョブの所要時間です"
                 "（原因はここでは判定していません）。")
    return "\n".join(lines) + "\n"


def report(record: dict | None, *, finished_at: datetime | None = None,
           final_result: str = "") -> None:
    """Append the section to GITHUB_STEP_SUMMARY; never raises."""
    if record is None:
        return
    try:
        for note in record["notes"]:
            print(f"::warning title=定期実行の時刻::{note}")
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(summary_text(record, finished_at=finished_at,
                                          final_result=final_result))
    except Exception as exc:  # pragma: no cover - visible in the job log
        print(f"::warning title=定期実行の時刻::{type(exc).__name__}: {exc}")


def timing_from_env(environ=os.environ, *, now: datetime | None = None) -> dict | None:
    """The timing holder for a scheduled run, or None for any other trigger."""
    if environ.get("GITHUB_EVENT_NAME") != "schedule":
        return None
    return {"job_started_at": parse_time(environ.get("JOB_STARTED_AT")),
            "process_started_at": now or datetime.now(timezone.utc)}
