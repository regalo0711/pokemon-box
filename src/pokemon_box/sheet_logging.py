"""Per-store settings and the run log in the existing 設定・ログ sheet.

Layout (resolved from headings, never from fixed row numbers):
row 1 holds the store-settings headings (A..) and, to their right, the
表示順 cell pair.  Store rows follow until the run-log heading row
(実行日時, 店舗, ...), so adding store rows above the log never overwrites it.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

from .sheet_schema import (LOG_HEADERS, LOG_SHEET, SETTINGS_HEADERS, column_letter,
                           display_time)

LAST_ROW = 1000
COUNT_HEADINGS = {"シュリンクあり件数": "シュリンクあり", "シュリンクなし件数": "シュリンクなし"}
# Run-log kind holding counts of conditions without a settings column (e.g. a
# store's raw 「未開封」 listings that are kept out of the comparison).
LABEL_COUNT_KIND = "状態別件数"


def _column_map(header: list[str], required: list[str]) -> dict[str, int]:
    if not set(required).issubset(header) or any(header.count(h) > 1 for h in required):
        raise ValueError("settings/log headings changed")
    return {name: header.index(name) for name in required}


def _log_header_row(rows: list[list[object]]) -> int:
    """1-based row of the run-log heading; it must come after the store rows."""
    matches = [n for n, row in enumerate(rows, start=1)
               if [str(v) for v in row[:len(LOG_HEADERS)]] == LOG_HEADERS]
    if len(matches) != 1 or matches[0] < 3:
        raise ValueError("run log heading row is missing or duplicated")
    return matches[0]


def read_layout(client, rows: list[list[object]] | None = None) -> dict:
    """Read store rows once; parsing of each store row is done separately.

    ``rows``: 設定・ログ already read from A1 (at least A:J, up to LAST_ROW).
    The rows are kept in the layout so the run log (A:F) read with them can
    be used without another request."""
    if rows is None:
        width = column_letter(len(SETTINGS_HEADERS) - 1)
        rows = client.get_values(f"'{LOG_SHEET}'!A1:{width}{LAST_ROW}")
    if not rows:
        raise ValueError("store settings are empty")
    columns = _column_map(rows[0][:len(SETTINGS_HEADERS)], SETTINGS_HEADERS)
    log_row = _log_header_row(rows)
    stores: dict[str, tuple[int, list[object]]] = {}
    for n, row in enumerate(rows[1:log_row - 1], start=2):
        row = (row + [""] * len(SETTINGS_HEADERS))[:len(SETTINGS_HEADERS)]
        label = row[columns["店舗"]]
        if not label:
            if any(value not in (None, "") for value in row):
                raise ValueError(f"store settings row {n} has no store name")
            continue
        if label in stores:
            raise ValueError(f"duplicate store settings row: {label}")
        stores[label] = (n, row)
    return {"columns": columns, "stores": stores, "log_row": log_row, "rows": rows}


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
    return {"label": label, "row_number": row_number, "columns": columns,
            "enabled": enabled == "ON", "threshold": threshold, "counts": counts}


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


def update_store_status(client, settings: dict, counts: dict[str, int],
                        fetched_at: datetime | None, status: str, *,
                        warning: str | None = None, error: str | None = None) -> None:
    """Write this store's status; counts only for scopes collected completely.

    ``fetched_at=None`` (nothing collected) keeps the last update time.
    """
    values: dict[str, object] = {"取得状態": status}
    if fetched_at is not None:
        values["最終更新日時"] = display_time(fetched_at)
    for heading, category in COUNT_HEADINGS.items():
        if category in counts:
            values[heading] = counts[category]
    if warning is not None:
        values["件数急減警告"] = warning[:500]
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


def _log_update(rows: list[list[object]], entries: list[tuple], now: datetime | None) -> dict:
    """The one value range that appends ``entries`` (kind, status, count,
    detail, shop) below the existing log, read as ``rows`` from A1."""
    header_row = _log_header_row(rows)
    logs = rows[header_row:]
    timestamp = display_time(now or datetime.now(timezone.utc))
    new = [[timestamp, shop, kind, status, count, str(detail)[:500]]
           for kind, status, count, detail, shop in entries]
    capacity = LAST_ROW - header_row
    new = new[-capacity:]
    if len(logs) + len(new) > capacity:
        # Keep the newest entries; nothing above the log heading is touched.
        keep = capacity - len(new)
        retained = [(row + [""] * 6)[:6] for row in logs[len(logs) - keep:]] if keep else []
        return {"range": f"'{LOG_SHEET}'!A{header_row + 1}:F{LAST_ROW}",
                "values": retained + new}
    first = header_row + 1 + len(logs)
    return {"range": f"'{LOG_SHEET}'!A{first}:F{first + len(new) - 1}", "values": new}


def append_run_logs(client, entries: list[tuple], *, now: datetime | None = None) -> None:
    """Append several log rows with one read and one write.

    The log is read right before the write, so rows the staff added or
    edited by hand are never overwritten."""
    if not entries:
        return
    rows = client.get_values(f"'{LOG_SHEET}'!A1:F{LAST_ROW}")
    update = _log_update(rows, entries, now)
    client.update_values(update["range"], update["values"])


class _CollectWrites:
    """Stand-in client that keeps value writes for one combined request."""

    def __init__(self):
        self.data: list[dict] = []

    def batch_update_values(self, data: list[dict], input_option: str = "RAW") -> dict:
        self.data.extend(data)
        return {}


def write_run_records(client, statuses: list[tuple], entries: list[tuple], *,
                      now: datetime | None = None) -> None:
    """Write every store status and every run-log row of a run in one read
    and one write (values:batchUpdate).

    ``statuses``: (settings, counts, fetched_at, status, kwargs) as for
    ``update_store_status``; ``entries``: (kind, status, count, detail, shop).
    設定・ログ is read right before the write: the store rows are found again
    by store name and the log is appended after its current last row, so
    nothing edited by hand during the run is overwritten."""
    if not statuses and not entries:
        return
    layout = read_layout(client)
    collect = _CollectWrites()
    for settings, counts, fetched_at, status, kwargs in statuses:
        found = layout["stores"].get(settings["label"])
        if found is None:  # the row was removed during the run: nothing to update
            continue
        fresh = {**settings, "row_number": found[0], "columns": layout["columns"]}
        update_store_status(collect, fresh, counts, fetched_at, status, **kwargs)
    data = collect.data
    if entries:
        data.append(_log_update(layout["rows"], entries, now))
    if data:
        client.batch_update_values(data)


def previous_label_counts(client, shop: str,
                          rows: list[list[object]] | None = None) -> dict[str, int]:
    """Latest logged count per extra condition label of one store.

    ``rows``: 設定・ログ already read from A1 in this run (read-only use)."""
    if rows is None:
        rows = client.get_values(f"'{LOG_SHEET}'!A1:F{LAST_ROW}")
    header_row = _log_header_row(rows)
    counts: dict[str, int] = {}
    for row in rows[header_row:]:
        row = (row + [""] * 6)[:6]
        if row[1] == shop and row[2] == LABEL_COUNT_KIND and type(row[4]) is int \
                and row[4] >= 0 and row[5]:
            counts[str(row[5])] = row[4]  # later rows are newer
    return counts
