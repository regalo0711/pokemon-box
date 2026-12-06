"""Homura collection settings and run log in the existing third sheet."""
from datetime import datetime, timezone

from .sheet_schema import LOG_HEADERS, LOG_SHEET, SETTINGS_HEADERS, column_letter


def _column_map(header: list[str], required: list[str]) -> dict[str, int]:
    if len(header) != len(set(header)) or not set(required).issubset(header):
        raise ValueError("settings/log headings changed")
    return {name: header.index(name) for name in required}


def homura_settings(client) -> dict[str, object]:
    rows = client.get_values(f"'{LOG_SHEET}'!A1:H1000")
    if not rows:
        raise ValueError("store settings are empty")
    columns = _column_map(rows[0], SETTINGS_HEADERS)
    matches = [(n, row) for n, row in enumerate(rows[1:], start=2)
               if len(row) > columns["店舗"] and row[columns["店舗"]] == "ホムラ"]
    if len(matches) != 1:
        raise ValueError("Homura settings row must be unique")
    row_number, row = matches[0]
    row += [""] * (len(rows[0]) - len(row))
    enabled = row[columns["取得ON/OFF"]]
    if enabled not in ("ON", "OFF"):
        raise ValueError("Homura ON/OFF setting is invalid")
    threshold = row[columns["件数急減閾値"]]
    if type(threshold) not in (int, float) or not 0 < threshold < 1:
        raise ValueError("drop threshold must be between 0 and 1")
    counts = {}
    for label in ("シュリンクあり件数", "シュリンクなし件数"):
        count = row[columns[label]]
        if type(count) is not int or count < 0:
            raise ValueError(f"invalid previous count: {label}")
        counts[label] = count
    return {"row_number": row_number, "columns": columns,
            "enabled": enabled == "ON", "threshold": threshold,
            "counts": counts}


def check_count_drop(previous: dict[str, int], current: dict[str, int],
                     threshold: float) -> None:
    labels = {"シュリンクあり件数": "シュリンクあり",
              "シュリンクなし件数": "シュリンクなし"}
    for heading, category in labels.items():
        old, new = previous[heading], current[category]
        if old and new < old * (1 - threshold):
            raise ValueError(f"件数急減: {category} {old} -> {new} (threshold {threshold:.0%})")


def update_homura_status(client, settings: dict, counts: dict[str, int],
                         fetched_at: datetime, status: str) -> None:
    values = {"シュリンクあり件数": counts["シュリンクあり"],
              "シュリンクなし件数": counts["シュリンクなし"],
              "最終更新日時": fetched_at.astimezone(timezone.utc).isoformat(),
              "取得状態": status}
    row = settings["row_number"]
    data = []
    for heading, value in values.items():
        col = column_letter(settings["columns"][heading])
        data.append({"range": f"'{LOG_SHEET}'!{col}{row}", "values": [[value]]})
    client.batch_update_values(data)


def append_run_log(client, kind: str, status: str, count: int,
                   detail: str, *, now: datetime | None = None) -> None:
    rows = client.get_values(f"'{LOG_SHEET}'!A5:F1000")
    if not rows or rows[0] != LOG_HEADERS:
        raise ValueError("run log headings changed")
    if len(rows) >= 996:
        raise ValueError("run log is full")
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    next_row = 5 + len(rows)
    client.update_values(f"'{LOG_SHEET}'!A{next_row}:F{next_row}",
                         [[timestamp, "ホムラ", kind, status, count, detail[:500]]])
