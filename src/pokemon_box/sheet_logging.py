"""Homura collection settings and run log in the existing third sheet."""
from dataclasses import dataclass
from datetime import datetime, timezone

from .sheet_schema import LOG_HEADERS, LOG_SHEET, SETTINGS_HEADERS, column_letter, display_time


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


def check_count_drop(previous: dict, current: dict,
                     threshold: float) -> list[CountDropWarning]:
    """Return warnings per shop/product/condition; never block valid prices."""
    if type(threshold) not in (int, float) or not 0 < threshold < 1:
        raise ValueError("drop threshold must be between 0 and 1")
    labels = {"シュリンクあり件数": "シュリンクあり",
              "シュリンクなし件数": "シュリンクなし"}
    warnings = []
    for key, old in previous.items():
        if isinstance(key, tuple) and len(key) == 4:
            scope = key
            new = current.get(key)
        elif key in labels:
            category = labels[key]
            scope = ("ホムラ", "pokemon", "box", category)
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


def update_homura_status(client, settings: dict, counts: dict[str, int],
                         fetched_at: datetime, status: str) -> None:
    values = {"最終更新日時": display_time(fetched_at),
              "取得状態": status}
    for heading, category in (("シュリンクあり件数", "シュリンクあり"),
                              ("シュリンクなし件数", "シュリンクなし")):
        if category in counts:
            values[heading] = counts[category]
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
    timestamp = display_time(now or datetime.now(timezone.utc))
    entry = [timestamp, "ホムラ", kind, status, count, detail[:500]]
    if len(rows) >= 996:
        # Keep the newest 995 entries without touching the settings at J:K.
        retained = [(row + [""] * 6)[:6] for row in rows[-994:]]
        client.update_values(f"'{LOG_SHEET}'!A6:F1000", retained + [entry])
    else:
        next_row = 5 + len(rows)
        client.update_values(f"'{LOG_SHEET}'!A{next_row}:F{next_row}",
                             [entry])
