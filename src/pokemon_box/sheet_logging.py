"""Per-store settings and the run log in the existing 設定・ログ sheet.

Layout (resolved from headings, never from fixed row numbers):
row 1 holds the store-settings headings (A..) and, to their right, the
表示順 cell pair.  Store rows follow until the run-log heading row
(実行日時, 店舗, ...), so adding store rows above the log never overwrites it.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .settings_layout import SettingsLayoutError, check_writes, locate_grid, read_settings
from .sheet_schema import (LOG_HEADERS, LOG_PRIVATE_MARKER, LOG_SHEET, SETTINGS_HEADERS, column_letter,
                           display_time, status_label)

# Run-log capacity (E14): 984 rows below the run-log heading, wherever the
# heading is (it was at row 16 with the old 1,000-row limit).  The operator
# may move the heading down (cells inserted in A:U only) to make room for
# settings; the capacity stays the same.  設定・ログ is read from A1 down to
# LAST_ROW, deep enough for a heading as low as MAX_LOG_HEADER_ROW.  With the
# heading lower than that, the capacity shrinks so that no row is ever
# written that was not read first.
LOG_CAPACITY = 984
MAX_LOG_HEADER_ROW = 120
LAST_ROW = MAX_LOG_HEADER_ROW + LOG_CAPACITY  # 1104: read depth of 設定・ログ
COUNT_HEADINGS = {"シュリンクあり件数": "シュリンクあり", "シュリンクなし件数": "シュリンクなし"}
# Run-log kind holding counts of conditions without a settings column (e.g. a
# store's raw 「未開封」 listings that are kept out of the comparison).
LABEL_COUNT_KIND = "状態別件数"


def _log_header_row(rows: list[list[object]]) -> int:
    """1-based row of the run-log heading; it must come after the store rows.

    Rows from ``settings_layout.read_settings`` carry their layout (new
    layout: the heading is searched only from row 58, below the private
    settings)."""
    located = getattr(rows, "located", None)
    if located is not None:
        return located.log_row
    try:
        return locate_grid(rows).log_row
    except SettingsLayoutError:
        if rows and rows[0] and str(rows[0][0]).strip() == LOG_PRIVATE_MARKER:
            raise  # new layout, ambiguous: never search the private rows
    matches = [n for n, row in enumerate(rows, start=1)
               if [str(v) for v in row[:len(LOG_HEADERS)]] == LOG_HEADERS]
    if len(matches) != 1 or matches[0] < 3:
        raise ValueError("run log heading row is missing or duplicated")
    return matches[0]


def read_settings_rows(client) -> list[list[object]]:
    """設定・ログ as GitHub may read it (``settings_layout.read_settings``)."""
    return read_settings(client, LAST_ROW)


def read_layout(client, rows: list[list[object]] | None = None) -> dict:
    """Read store rows once; parsing of each store row is done separately.

    ``rows``: 設定・ログ already read from A1 (``read_settings_rows``, or the
    whole old-layout grid A:J.. up to LAST_ROW).  The rows are kept in the
    layout so the run log (A:F) read with them can be used without another
    request.  The store table is found by its headings
    (``settings_layout``): A..J in the old layout, F..K + AG..AJ in the new
    one.  An ambiguous layout raises (nothing is written then)."""
    if rows is None:
        rows = read_settings_rows(client)
    if not rows:
        raise ValueError("store settings are empty")
    located = locate_grid(rows)
    columns = dict(located.columns)
    log_row = located.log_row
    width = max(columns.values()) + 1
    stores: dict[str, tuple[int, list[object]]] = {}
    # Rows with values but no store name (e.g. a note typed between the store
    # rows and the run log) are left alone and reported; they never stop the
    # run.  A store whose name was removed is then "missing" (that store only).
    ignored: list[int] = []
    for n in located.store_rows():
        row = list(rows[n - 1]) if n - 1 < len(rows) else []
        row = (row + [""] * width)[:width]
        label = row[columns["店舗"]]
        if not label:
            if any(row[c] not in (None, "") for c in columns.values()):
                ignored.append(n)
            continue
        if label in stores:
            raise ValueError(f"duplicate store settings row: {label}")
        stores[label] = (n, row)
    return {"columns": columns, "stores": stores, "log_row": log_row, "rows": rows,
            "ignored_rows": ignored, "located": located}


def store_settings(layout: dict, label: str) -> dict[str, object]:
    """Validate one store's row.  A bad row only affects that store."""
    if label not in layout["stores"]:
        raise ValueError(f"{label}: settings row is missing")
    row_number, row = layout["stores"][label]
    columns = layout["columns"]
    enabled = row[columns["取得ON/OFF"]]
    if enabled not in ("ON", "OFF"):
        raise ValueError(f"{label}: ON/OFF setting is invalid")
    threshold = row[columns["件数急減閾値"]]
    if type(threshold) not in (int, float) or not 0 < threshold < 1:
        raise ValueError(f"{label}: drop threshold must be between 0 and 1")
    counts = {}
    for heading in COUNT_HEADINGS:
        count = row[columns[heading]]
        if count in ("", None):
            continue  # never collected yet: no baseline for the drop warning
        if type(count) is not int or count < 0:
            raise ValueError(f"{label}: invalid previous count: {heading}")
        counts[heading] = count
    alert = row[columns["件数急減警告"]]
    return {"label": label, "row_number": row_number, "columns": columns,
            "enabled": enabled == "ON", "threshold": threshold, "counts": counts,
            "drop_alert": alert if isinstance(alert, str) else ""}


def homura_settings(client) -> dict[str, object]:
    settings = store_settings(read_layout(client), "ホムラ")
    if set(settings["counts"]) != set(COUNT_HEADINGS):
        raise ValueError("invalid previous count for ホムラ")
    return settings


@dataclass(frozen=True)
class CountDropWarning:
    scope: tuple[str, str, str, str]
    previous: int
    current: int
    decrease_rate: float

    @property
    def detail(self) -> str:
        shop, game, kind, condition = self.scope
        return (f"{shop}/{game}/{kind}/{condition}: 前回{self.previous}件、"
                f"今回{self.current}件、減少率{self.decrease_rate:.1%}")


def check_count_drop(previous: dict, current: dict, threshold: float,
                     shop: str = "ホムラ") -> list[CountDropWarning]:
    """Return warnings per shop/product/condition; never block valid prices."""
    if type(threshold) not in (int, float) or not 0 < threshold < 1:
        raise ValueError("drop threshold must be between 0 and 1")
    warnings = []
    for key, old in previous.items():
        if isinstance(key, tuple) and len(key) == 4:
            scope = key
            new = current.get(key)
        elif key in COUNT_HEADINGS:
            category = COUNT_HEADINGS[key]
            scope = (shop, "pokemon", "box", category)
            new = current.get(category)
        else:
            raise ValueError(f"unknown count scope: {key}")
        if type(old) is not int or old < 0 or (new is not None and
                                               (type(new) is not int or new < 0)):
            raise ValueError(f"invalid count for {scope}")
        if new is None:
            continue
        rate = (old - new) / old if old else 0.0
        if old and rate > threshold:
            warnings.append(CountDropWarning(scope, old, new, rate))
    return warnings


# --- 件数急減警告 (H): kept until the counts recover -------------------------
# One line per store/category scope:
#   【発生中】発生 2026-12-13 09:07｜マサイ/pokemon/box/シュリンクあり: 前回10件、今回6件
#   【回復済み】発生 2026-12-13 09:07／回復 2026-12-13 15:07｜…: 前回10件、今回9件
# 前回 is the count before the drop.  A line stays 発生中 (also through
# failed runs) until a successful count is back within the threshold of it;
# a recovered line is shown for RECOVERED_KEEP, then removed.
RECOVERED_KEEP = timedelta(hours=24)
_ALERT = re.compile(r"^【(発生中|回復済み)】発生 (\d{4}-\d{2}-\d{2} \d{2}:\d{2})"
                    r"(?:／回復 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}))?｜(.+): 前回(\d+)件、今回(\d+)件$")
_JST = ZoneInfo("Asia/Tokyo")


@dataclass
class DropAlert:
    scope: str                 # 店舗/game/kind/状態
    occurred: str              # display time (JST)
    previous: int              # count before the drop
    current: int
    recovered: str = ""

    @property
    def line(self) -> str:
        if self.recovered:
            return (f"【回復済み】発生 {self.occurred}／回復 {self.recovered}｜{self.scope}: "
                    f"前回{self.previous}件、今回{self.current}件")
        return f"【発生中】発生 {self.occurred}｜{self.scope}: 前回{self.previous}件、今回{self.current}件"


def parse_drop_alerts(text: str) -> list[DropAlert]:
    """Alert lines of an H cell; any other text (old format, notes) is ignored."""
    out = []
    for line in str(text or "").splitlines():
        m = _ALERT.match(line.strip())
        if m:
            state, occurred, recovered, scope, previous, current = m.groups()
            out.append(DropAlert(scope, occurred, int(previous), int(current),
                                 recovered or "" if state == "回復済み" else ""))
    return out


def update_drop_alerts(previous_text: str, warnings: list[CountDropWarning],
                       counts: dict[str, int] | None, threshold: float,
                       now: datetime) -> tuple[list[DropAlert], list[DropAlert]]:
    """(alerts to show, alerts recovered in this run).

    ``counts``: this run's complete counts by label (BOX condition labels and
    「カテゴリ/状態」 labels), or None when the store was not collected —
    then nothing recovers.  A new drop keeps the first occurrence time and
    the count before the first drop of an ongoing alert."""
    stamp = display_time(now)
    alerts = {a.scope: a for a in parse_drop_alerts(previous_text)}
    fresh = set()
    for w in warnings:
        scope = "/".join(w.scope)
        old = alerts.get(scope)
        if old is not None and not old.recovered:
            old.current = w.current
        else:
            alerts[scope] = DropAlert(scope, stamp, w.previous, w.current)
        fresh.add(scope)
    recovered = []
    for scope, alert in list(alerts.items()):
        if scope in fresh:
            continue
        if alert.recovered:
            try:
                at = datetime.strptime(alert.recovered, "%Y-%m-%d %H:%M").replace(tzinfo=_JST)
            except ValueError:
                at = now
            if now - at > RECOVERED_KEEP:
                del alerts[scope]
            continue
        label = scope.split("/", 3)[-1]
        if counts is None or label not in counts:
            continue  # not counted this run: still an open alert
        alert.current = counts[label]
        if alert.current >= alert.previous * (1 - threshold):
            alert.recovered = stamp
            recovered.append(alert)
    shown = sorted(alerts.values(), key=lambda a: (bool(a.recovered), a.scope))
    return shown, recovered


CELL_TEXT = 500           # usual length of the text cells written here
CELL_HARD_LIMIT = 45000   # below the 50,000 characters a Sheets cell holds


def fit_alert_text(text: str, limit: int = CELL_TEXT) -> str:
    """件数急減警告 (H) within ``limit`` by whole lines; an open 【発生中】
    alert is never cut (it is the memory of the alert, audit M7) — recovered
    alerts and other lines are left out first."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    chosen = {n for n, line in enumerate(lines) if line.startswith("【発生中】")}
    size = sum(len(lines[n]) + 1 for n in chosen)
    for n, line in enumerate(lines):
        if n not in chosen and size + len(line) + 1 <= limit + 1:
            chosen.add(n)
            size += len(line) + 1
    return "\n".join(line for n, line in enumerate(lines) if n in chosen)[:CELL_HARD_LIMIT]


def update_store_status(client, settings: dict, counts: dict[str, int],
                        fetched_at: datetime | None, status: str, *,
                        warning: str | None = None, error: str | None = None) -> None:
    """Write this store's status; counts only for scopes collected completely.

    ``fetched_at=None`` (nothing collected) keeps the last update time.
    """
    # 取得状態 is shown in Japanese with the code (E9); no program reads it back.
    values: dict[str, object] = {"取得状態": status_label(status)}
    if fetched_at is not None:
        values["最終更新日時"] = display_time(fetched_at)
    for heading, category in COUNT_HEADINGS.items():
        if category in counts:
            values[heading] = counts[category]
    if warning is not None:
        values["件数急減警告"] = fit_alert_text(warning)
    if error is not None:
        values["エラー詳細"] = error[:500]
    row = settings["row_number"]
    data = []
    for heading, value in values.items():
        col = column_letter(settings["columns"][heading])
        data.append({"range": f"'{LOG_SHEET}'!{col}{row}", "values": [[value]]})
    client.batch_update_values(data)


def update_homura_status(client, settings: dict, counts: dict[str, int],
                         fetched_at: datetime, status: str) -> None:
    update_store_status(client, settings, counts, fetched_at, status)


def append_run_log(client, kind: str, status: str, count: int,
                   detail: str, *, shop: str = "ホムラ",
                   now: datetime | None = None) -> None:
    append_run_logs(client, [(kind, status, count, detail, shop)], now=now)


# Run-log retention (E14).  The log holds ``log_capacity`` rows below its
# heading (LOG_CAPACITY = 984).  When it is full, rows are removed down to TRIM_ROOM free rows, in this order:
#   1. the oldest ordinary rows (success / info / skipped ...),
#   2. then the oldest error / warning rows (failures are kept longest),
#   never the newest 状態別件数 row of each store/condition, the newest
#   表示順 info row or the newest 公式確認 success row (the memory the next
#   run reads: the day's official check is done).  新商品 rows (the review
#   list of registered products) are kept as long as error / warning rows.
# The price-history file (実行記録) keeps every run; this only bounds the sheet.
TRIM_ROOM = 100
_KEPT_LONGER = ("error", "warning")
_MEMORY_KINDS = (LABEL_COUNT_KIND, "表示順")
# official_check: the day marker (newest success kept) and the review rows.
_OFFICIAL_MARKER = ("公式確認", "success")
_KEPT_LONGER_KINDS = ("新商品",)


def _retained_log(logs: list[list[object]], budget: int) -> list[list[object]]:
    """At most ``budget`` of ``logs`` (oldest first), chosen by the rule above."""
    rows = [(row + [""] * 6)[:6] for row in logs]
    if len(rows) <= budget:
        return rows
    memory = set()
    seen = set()
    for n in range(len(rows) - 1, -1, -1):
        _, shop, kind, status, _, detail = rows[n]
        key = (shop, kind, detail) if kind == LABEL_COUNT_KIND else (kind, status)
        if ((kind in _MEMORY_KINDS and status == "info") or (kind, status) == _OFFICIAL_MARKER) \
                and key not in seen:
            seen.add(key)
            memory.add(n)
    rank = {n: (2 if n in memory else 1 if rows[n][3] in _KEPT_LONGER
                or rows[n][2] in _KEPT_LONGER_KINDS else 0)
            for n in range(len(rows))}
    order = sorted(range(len(rows)), key=lambda n: (rank[n], n))  # removed first
    drop = set(order[:len(rows) - budget])
    return [row for n, row in enumerate(rows) if n not in drop]


def log_capacity(header_row: int) -> int:
    """Rows of run log below the heading at ``header_row`` (1-based):
    LOG_CAPACITY, or less only for a heading below MAX_LOG_HEADER_ROW (never
    past LAST_ROW, the depth every reader of 設定・ログ uses)."""
    return max(0, min(LOG_CAPACITY, LAST_ROW - header_row))


def _log_update(rows: list[list[object]], entries: list[tuple], now: datetime | None) -> dict:
    """The one value range that appends ``entries`` (kind, status, count,
    detail, shop) below the existing log, read as ``rows`` from A1."""
    header_row = _log_header_row(rows)
    capacity = log_capacity(header_row)
    logs = rows[header_row:header_row + capacity]
    while logs and all(v in ("", None) for v in logs[-1]):
        logs = logs[:-1]  # rows blanked by an earlier trim are free again
    timestamp = display_time(now or datetime.now(timezone.utc))
    new = [[timestamp, shop, kind, status, count, str(detail)[:500]]
           for kind, status, count, detail, shop in entries]
    new = new[-capacity:] if capacity else []
    if len(logs) + len(new) > capacity:
        # Full: trim once to TRIM_ROOM rows below the end (not on every run)
        # and blank the freed rows; nothing above the log heading is touched.
        budget = max(0, capacity - TRIM_ROOM - len(new))
        retained = _retained_log(logs, budget)
        blank = [[""] * 6] * (capacity - len(retained) - len(new))
        return {"range": f"'{LOG_SHEET}'!A{header_row + 1}:F{header_row + capacity}",
                "values": retained + new + blank}
    first = header_row + 1 + len(logs)
    return {"range": f"'{LOG_SHEET}'!A{first}:F{first + len(new) - 1}", "values": new}


def append_run_logs(client, entries: list[tuple], *, now: datetime | None = None) -> None:
    """Append several log rows with one read and one write.

    The log is read right before the write, so rows the staff added or
    edited by hand are never overwritten."""
    if not entries:
        return
    rows = read_settings_rows(client)
    update = _log_update(rows, entries, now)
    check_writes(rows.located, [update])
    _with_room(client, _log_end(rows),
               lambda: client.update_values(update["range"], update["values"]))


def _log_end(rows: list[list[object]]) -> int:
    """Last grid row the run log may use (heading row + its capacity)."""
    header_row = _log_header_row(rows)
    return header_row + log_capacity(header_row)


def _with_room(client, needed: int, write):
    """Run ``write``; if it fails and 設定・ログ has fewer grid rows than
    ``needed`` (the run log's last row: e.g. the heading was moved down and
    the log reaches past the old row 1000), append the missing rows at the
    bottom of the sheet (empty rows: no cell moves) and write once more.
    The grid then holds the whole capacity, so this happens at most once.

    No extra request while the grid is big enough: the row count is only
    read after a failed write.  Any other failure is raised unchanged."""
    try:
        return write()
    except Exception:
        try:
            props = {s["properties"]["title"]: s["properties"]
                     for s in client.metadata()["sheets"]}[LOG_SHEET]
        except Exception:
            props = None
        if props is None or props["gridProperties"]["rowCount"] >= needed:
            raise
        client.batch_update([{"appendDimension": {
            "sheetId": props["sheetId"], "dimension": "ROWS",
            "length": needed - props["gridProperties"]["rowCount"]}}])
        print(f"::notice title=実行ログ::{LOG_SHEET}の行数を{needed}行に増やしました"
              "（実行ログの保存件数を保つため。既存のセルは動きません）")
        return write()
    except Exception:
        needed = max((int(m.group(1)) for item in data
                      if str(item.get("range", "")).startswith(f"'{LOG_SHEET}'!")
                      for m in [_LAST_ROW_OF_RANGE.search(item["range"])] if m), default=0)
        try:
            props = {s["properties"]["title"]: s["properties"]
                     for s in client.metadata()["sheets"]}[LOG_SHEET]
        except Exception:
            props = None
        if props is None or props["gridProperties"]["rowCount"] >= needed:
            raise
        client.batch_update([{"appendDimension": {
            "sheetId": props["sheetId"], "dimension": "ROWS",
            "length": needed - props["gridProperties"]["rowCount"]}}])
        print(f"::notice title=実行ログ::{LOG_SHEET}の行数を{needed}行に増やしました"
              "（実行ログの保存件数を保つため。既存のセルは動きません）")
        return write()


class _CollectWrites:
    """Stand-in client that keeps value writes for one combined request."""

    def __init__(self):
        self.data: list[dict] = []

    def batch_update_values(self, data: list[dict], input_option: str = "RAW") -> dict:
        self.data.extend(data)
        return {}


RECORD_FAILURE_KIND = "記録異常"


def write_run_records(client, statuses: list[tuple], entries: list[tuple], *,
                      now: datetime | None = None) -> str | None:
    """Write every store status and every run-log row of a run in one read
    and one write (values:batchUpdate).

    ``statuses``: (settings, counts, fetched_at, status, kwargs) as for
    ``update_store_status``; ``entries``: (kind, status, count, detail, shop).
    設定・ログ is read right before the write: the store rows are found again
    by store name and the log is appended after its current last row, so
    nothing edited by hand during the run is overwritten.

    Returns None, or the reason the store statuses could not be written
    (audit M2: e.g. a store name typed twice during the run).  Then the log
    rows are still appended on their own, with one 記録異常 error row; this
    never raises, because the prices are already published."""
    if not statuses and not entries:
        return None
    try:
        _write_run_records(client, statuses, entries, now)
        return None
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    note = (RECORD_FAILURE_KIND, "error", 0,
            f"店舗の状態（{LOG_SHEET}の店舗表）を書けませんでした（価格は反映済み）: {reason}",
            "全店舗")
    try:
        append_run_logs(client, [*entries, note], now=now)
    except Exception as exc:
        return f"{reason}／実行ログも書けませんでした: {type(exc).__name__}: {exc}"
    return reason


def _write_run_records(client, statuses: list[tuple], entries: list[tuple],
                       now: datetime | None) -> None:
    layout = read_layout(client)
    collect = _CollectWrites()
    for settings, counts, fetched_at, status, kwargs in statuses:
        found = layout["stores"].get(settings["label"])
        if found is None:  # the row was removed during the run: nothing to update
            continue
        fresh = {**settings, "row_number": found[0], "columns": layout["columns"]}
        if callable(kwargs.get("warning")):
            # 件数急減警告 is built from H as it is now (hand edits kept).
            current = found[1][layout["columns"]["件数急減警告"]]
            kwargs = {**kwargs, "warning": kwargs["warning"](
                current if isinstance(current, str) else "")}
        update_store_status(collect, fresh, counts, fetched_at, status, **kwargs)
    data = collect.data
    if entries:
        data.append(_log_update(layout["rows"], entries, now))
    check_writes(layout["located"], data)  # fail closed: GitHub's blocks only
    if data:
        needed = _log_end(layout["rows"]) if entries else 0
        _with_room(client, needed, lambda: client.batch_update_values(data))


def previous_label_counts(client, shop: str,
                          rows: list[list[object]] | None = None) -> dict[str, int]:
    """Latest logged count per extra condition label of one store.

    ``rows``: 設定・ログ already read from A1 in this run (read-only use)."""
    if rows is None:
        rows = read_settings_rows(client)
    header_row = _log_header_row(rows)
    counts: dict[str, int] = {}
    for row in rows[header_row:]:
        row = (row + [""] * 6)[:6]
        if row[1] == shop and row[2] == LABEL_COUNT_KIND and type(row[4]) is int \
                and row[4] >= 0 and row[5]:
            counts[str(row[5])] = row[4]  # later rows are newer
    return counts


def latest_log_detail(client, kind: str, status: str, allowed,
                      rows: list[list[object]] | None = None) -> str | None:
    """詳細 of the newest run-log row of ``kind``/``status`` whose 詳細 is one
    of ``allowed`` (e.g. the last valid 表示順), or None.

    ``rows``: 設定・ログ already read from A1 in this run (no new request)."""
    if rows is None:
        rows = read_settings_rows(client)
    header_row = _log_header_row(rows)
    found = None
    for row in rows[header_row:]:
        row = (row + [""] * 6)[:6]
        if row[2] == kind and row[3] == status and row[5] in allowed:
            found = row[5]  # later rows are newer
    return found


# Rows that repeat every run while nothing changes (E4).  Such a row is not
# written again on the same day (JST) when the previous run that logged this
# store/kind wrote exactly the same row; anything new or changed is written
# at once, and each is written again on the first run of every day.
# 状態別件数 stays correct as memory: the newest row keeps the same count.
REPEAT_ONCE_A_DAY = {("安全上限除外", "info"), (LABEL_COUNT_KIND, "info"),
                     ("店舗表示順", "warning")}


def drop_repeated_entries(entries: list[tuple], rows: list[list[object]] | None,
                          now: datetime) -> list[tuple]:
    """``entries`` (kind, status, count, detail, shop) without the unchanged
    daily repeats; ``rows``: 設定・ログ as read at the start of the run."""
    if not rows:
        return list(entries)
    try:
        header_row = _log_header_row(rows)
    except ValueError:
        return list(entries)
    today = display_time(now)[:10]
    last: dict[tuple, tuple[str, set]] = {}  # (shop, kind) -> newest time, its rows
    for row in rows[header_row:]:
        at, shop, kind, status, count, detail = (list(row) + [""] * 6)[:6]
        key = (shop, kind)
        if not isinstance(at, str) or not at:
            continue
        stamp, seen = last.get(key, ("", set()))
        if at > stamp:
            stamp, seen = at, set()
        if at == stamp:
            seen.add((status, count, str(detail)))
            last[key] = (stamp, seen)
    out = []
    for entry in entries:
        kind, status, count, detail, shop = entry
        stamp, seen = last.get((shop, kind), ("", set()))
        if ((kind, status) in REPEAT_ONCE_A_DAY and stamp[:10] == today
                and (status, count, str(detail)[:500]) in seen):
            continue
        out.append(entry)
    return out
