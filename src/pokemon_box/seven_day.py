"""7日前価格: the market price of a product about 7 days before this publish.

Layout v3 comparison sheets hold one hidden 「店舗・第k・7日前価格」 column per
store and price group (``sheet_schema.seven_day_key``).  The sheet's own
formulas compare it with today's price; GitHub only fills it, in the same
single value write as the prices.

Rule (run time T = the publish time, t7 = T − 7 days):

* observations of the price history (観測_YYYY-MM) with the same 店舗ID,
  商品ID and price group (判定状態 of that sheet's group k);
* 取得状態 「取得成功」, 比較対象 1, a 照合状態 that gave the listing a
  product (never 未照合 / 曖昧 / 重複 / 対象外 / 照合なし), 採用価格 an integer
  with 0 < price < MAX_PRICE;
* from a run whose store row (実行記録, joined by 実行ID, 試行番号, 店舗ID)
  has 実行モード 「publish」 (本番反映): dry runs, local fetches, stopped
  publishes (publish-failed) and unknown modes are never used;
* 取得日時 within [t7 − 24 h, t7]; the latest one wins (ties: the row
  appended last).

No such observation → "" (the sheet shows データなし), never 0.  A price the
sheet kept from an earlier run (stale / 前回価格) or an error is never an
observation of the history, so it can never be picked.

Reading is cheap and read-only: per history file (normally one; two only in
the week after a half-year change) 3 requests — the file's metadata (titles
and sizes), one values:batchGet of the 取得日時 column and the run rows (A:H)
of the month sheets the window touches, and one values:batchGet of only the
needed columns of only the row blocks whose 取得日時 is inside the window.
Nothing is ever written to the history here (the client is wrapped
read-only), so verification runs on a temporary copy may read the real
history while still never appending to it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from collectors.common import MAX_PRICE

from . import history
from .sheet_schema import SPECS, column_letter

WINDOW = timedelta(hours=24)
AGE = timedelta(days=7)
LOG_KIND = "7日前価格"
# Row blocks closer than this are read as one block (fewer ranges).
MERGE_GAP = 200
MAX_BLOCKS = 40

# Price group label in the history (判定状態) per comparison sheet and prefix.
GROUP_LABELS = {
    "box": dict(history.GROUP_LABELS_BY_CATEGORY["対象BOX"]),
    "pokemon_sets": dict(history.GROUP_LABELS_BY_CATEGORY["スペシャルセット"]),
    "one_piece_box": dict(history.GROUP_LABELS_BY_CATEGORY["ワンピースBOX"]),
}
assert set(GROUP_LABELS) == {spec.key for spec in SPECS}

_SUCCESS = history.STATUS_LABELS["success"]            # 取得成功
_NOT_USABLE = {"未照合", "曖昧", "重複", history.NOT_TARGET, history.NOT_RESOLVED,
               history.NOT_JUDGED, history.NOT_MATCHED_YET, "対象外", ""}
_OBS = {key: n for n, (key, _) in enumerate(history.OBS_COLUMNS)}
_RUN = {key: n for n, (key, _) in enumerate(history.RUN_COLUMNS)}
# The observation columns read for the rows in the window (never 原価格,
# 掲載名, 取得元URL …).
_OBS_FIELDS = ("run_id", "run_attempt", "observed_at", "store_id", "product_id",
               "group", "price", "status", "match", "comparable")


class SevenDayError(RuntimeError):
    """The 7-day prices could not be read; the cells are left blank."""


class ReadOnlyClient:
    """Only the read calls of a Sheets client: the history is never written."""

    def __init__(self, client):
        self._client = client
        self.requests = 0

    def metadata(self) -> dict:
        self.requests += 1
        return self._client.metadata()

    def batch_get_values(self, ranges: list[str]) -> list:
        self.requests += 1
        batch = getattr(self._client, "batch_get_values", None)
        if batch is not None:
            return batch(list(ranges))
        return [self._client.get_values(r) for r in ranges]


def _text(value) -> str:
    return history._text(value)


def _time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _price(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if type(value) is int and 0 < value < MAX_PRICE:
        return value
    return None


def window(at: datetime) -> tuple[datetime, datetime]:
    """[t7 − 24 h, t7] for a publish at ``at``."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("publish time needs a timezone")
    end = at - AGE
    return end - WINDOW, end


def months_for(at: datetime) -> list[str]:
    """Month sheets (JST) that can hold the window: a run's rows are filed
    under the month its run started in, so one hour before the window is
    covered too (a run that started just before midnight of the 1st)."""
    start, end = window(at)
    out = []
    t = (start - timedelta(hours=1)).astimezone(history.JST).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    last = end.astimezone(history.JST).strftime("%Y-%m")
    while True:
        month = t.strftime("%Y-%m")
        out.append(month)
        if month >= last:
            return out
        t = (t + timedelta(days=32)).replace(day=1)


def _blocks(rows: list[int]) -> list[tuple[int, int]]:
    """Contiguous (first, last) 1-based sheet rows, near blocks merged."""
    out: list[list[int]] = []
    for r in sorted(rows):
        if out and r - out[-1][1] <= MERGE_GAP:
            out[-1][1] = r
        else:
            out.append([r, r])
    if len(out) > MAX_BLOCKS:
        return [(out[0][0], out[-1][1])]
    return [(a, b) for a, b in out]


@dataclass
class SevenDayRead:
    prices: dict[tuple[str, str, str], int]        # (商品ID, 店舗ID, 判定状態) -> price
    requests: int = 0
    files: list[str] = field(default_factory=list)
    rows_in_window: int = 0
    notes: list[str] = field(default_factory=list)


def read_prices(config: str, *, official_id: str, client_for: Callable[[str], object],
                at: datetime) -> SevenDayRead:
    """The 7-day prices for a publish at ``at`` from the history files of
    ``config`` (HISTORY_SPREADSHEETS JSON).  Raises SevenDayError (or a
    HistoryError) when the history cannot be read as expected."""
    if not (config or "").strip():
        raise SevenDayError("価格履歴の参照先（HISTORY_SPREADSHEETS）が未設定")
    table = history.destinations(config, official_id=official_id)
    start, end = window(at)
    by_period: dict[str, list[str]] = {}
    for month in months_for(at):
        period = history.period_for(table, month)
        if period is not None:
            by_period.setdefault(period, []).append(month)
    result = SevenDayRead({})
    if not by_period:
        raise SevenDayError(f"{months_for(at)[-1]} の履歴ファイルが設定されていません")
    best: dict[tuple[str, str, str], tuple[datetime, int, int]] = {}
    for period, months in sorted(by_period.items()):
        client = ReadOnlyClient(client_for(table[period]))
        try:
            _read_file(client, period, months, start, end, best, result)
        finally:
            result.requests += client.requests
        result.files.append(f"{history.TITLE_PREFIX}{period}")
    result.prices = {key: price for key, (_, _, price) in best.items()}
    return result


def _read_file(client: ReadOnlyClient, period: str, months: list[str], start: datetime,
               end: datetime, best: dict, result: SevenDayRead) -> None:
    metadata = client.metadata()                                           # request 1
    title = metadata.get("properties", {}).get("title", "")
    expected = f"{history.TITLE_PREFIX}{period}"
    if title != expected:
        raise SevenDayError(f"履歴ファイル名が「{title}」です（「{expected}」であること）")
    sizes = {s["properties"]["title"]: s["properties"]["gridProperties"]["rowCount"]
             for s in metadata.get("sheets", [])}
    present = [m for m in months if f"{history.OBS_PREFIX}{m}" in sizes
               and f"{history.RUN_PREFIX}{m}" in sizes]
    for m in months:
        if m not in present:
            result.notes.append(f"{expected}: {m} の観測・実行記録シートなし")
    if not present:
        return
    time_col = column_letter(_OBS["observed_at"])
    last_run_col = column_letter(_RUN["mode"])
    ranges = []
    for m in present:
        obs, run = f"{history.OBS_PREFIX}{m}", f"{history.RUN_PREFIX}{m}"
        ranges += [f"'{obs}'!A1:{column_letter(len(history.OBS_HEADER) - 1)}1",
                   f"'{obs}'!{time_col}2:{time_col}{sizes[obs]}",
                   f"'{run}'!A1:{last_run_col}1", f"'{run}'!A2:{last_run_col}{sizes[run]}"]
    values = client.batch_get_values(ranges)                               # request 2
    wanted: dict[str, list[int]] = {}
    published: set[tuple[str, str, str]] = set()
    for n, m in enumerate(present):
        obs_head, times, run_head, runs = values[4 * n:4 * n + 4]
        if [str(v) for v in (obs_head or [[]])[0]] != history.OBS_HEADER:
            raise SevenDayError(f"{history.OBS_PREFIX}{m}: 観測の列が履歴の列と違います")
        if [str(v) for v in (run_head or [[]])[0]][:_RUN["mode"] + 1] != \
                history.RUN_HEADER[:_RUN["mode"] + 1]:
            raise SevenDayError(f"{history.RUN_PREFIX}{m}: 実行記録の列が履歴の列と違います")
        for row in runs:
            row = list(row) + [""] * (_RUN["mode"] + 1 - len(row))
            run_id, mode = _text(row[_RUN["run_id"]]), _text(row[_RUN["mode"]])
            if history.observation_class(run_id, mode) == history.CLASS_PUBLISHED:
                published.add((run_id, _text(row[_RUN["run_attempt"]]),
                               _text(row[_RUN["store_id"]])))
        rows = []
        for i, row in enumerate(times):
            t = _time(row[0] if row else "")
            if t is not None and start <= t <= end:
                rows.append(i + 2)
        if rows:
            wanted[m] = rows
    if not wanted:
        return
    # Only the needed columns of only the rows in the window.
    groups = _column_groups()
    ranges, where = [], []
    for m, rows in wanted.items():
        obs = f"{history.OBS_PREFIX}{m}"
        for a, b in _blocks(rows):
            for first, last in groups:
                ranges.append(f"'{obs}'!{column_letter(first)}{a}:{column_letter(last)}{b}")
            where.append((m, a, b, set(rows)))
    values = client.batch_get_values(ranges)                               # request 3
    for n, (m, a, b, inside) in enumerate(where):
        parts = values[n * len(groups):(n + 1) * len(groups)]
        for offset in range(b - a + 1):
            row_number = a + offset
            if row_number not in inside:
                continue
            row = {}
            for (first, last), part in zip(groups, parts):
                cells = list(part[offset]) if offset < len(part) else []
                for c in range(first, last + 1):
                    row[c] = cells[c - first] if c - first < len(cells) else ""
            result.rows_in_window += 1
            _consider(row, row_number, start, end, published, best)


def _column_groups() -> list[tuple[int, int]]:
    """Adjacent runs of the observation columns read (0-based, inclusive)."""
    cols = sorted(_OBS[k] for k in _OBS_FIELDS)
    out: list[list[int]] = []
    for c in cols:
        if out and c == out[-1][1] + 1:
            out[-1][1] = c
        else:
            out.append([c, c])
    return [(a, b) for a, b in out]


def _consider(row: dict, row_number: int, start: datetime, end: datetime,
              published: set, best: dict) -> None:
    def get(key):
        return row.get(_OBS[key], "")
    t = _time(get("observed_at"))
    if t is None or not start <= t <= end:
        return
    store, pid, group = _text(get("store_id")), _text(get("product_id")), _text(get("group"))
    if not (store and pid and group):
        return
    if (_text(get("run_id")), _text(get("run_attempt")), store) not in published:
        return
    if _text(get("status")) != _SUCCESS or _text(get("comparable")) != "1":
        return
    if _text(get("match")) in _NOT_USABLE:
        return
    price = _price(get("price"))
    if price is None:
        return
    key = (pid, store, group)
    if key not in best or (t, row_number) > best[key][:2]:
        best[key] = (t, row_number, price)


class SevenDayLookup:
    """The 7-day prices of one run, read at most once (only when a layout-v3
    sheet is published) and shared by every comparison sheet.

    ``reader(at)`` returns a SevenDayRead; None means no history is
    configured for reading.  Any failure leaves every 7-day cell blank (so no
    stale number stays) and is reported as ``warning``; it never stops the
    price write."""

    def __init__(self, reader: Callable[[datetime], SevenDayRead] | None, at: datetime):
        self.reader, self.at = reader, at
        self._done = False
        self._prices: dict | None = None
        self.warning = ""
        self.info: dict = {}

    def prices(self) -> dict | None:
        if not self._done:
            self._done = True
            try:
                if self.reader is None:
                    raise SevenDayError("価格履歴の参照先が未設定")
                read = self.reader(self.at)
                self._prices = read.prices
                self.info = {"requests": read.requests, "files": read.files,
                             "rows_in_window": read.rows_in_window, "found": len(read.prices),
                             "notes": read.notes}
            except Exception as exc:  # never stops publishing
                self.warning = (f"7日前価格を価格履歴から読めませんでした（全商品「データなし」で反映。"
                                f"価格の反映には影響なし）: {type(exc).__name__}: {exc}")[:500]
                self.info = {"error": f"{type(exc).__name__}"}
        return self._prices

    def value(self, prices: dict | None, spec_key: str, pid: str, shop_id: str,
              prefix: str) -> int | str:
        if prices is None:
            return ""
        return prices.get((pid, shop_id, GROUP_LABELS[spec_key][prefix]), "")

    def as_dict(self) -> dict:
        window_start, window_end = window(self.at)
        return {"used": self._done, "state": "error" if self.warning else
                ("ok" if self._done else "not-needed"),
                "window": [window_start.astimezone(history.JST).isoformat(timespec="minutes"),
                           window_end.astimezone(history.JST).isoformat(timespec="minutes")],
                **self.info}


def reader_from_env(environ, *, official_id: str, token: str):
    """The reader used by publish runs: HISTORY_READ_SPREADSHEETS (the
    workflow sets it to the history files even on a temporary copy, where
    HISTORY_SPREADSHEETS — the append target — is empty), else
    HISTORY_SPREADSHEETS.  None when neither is set."""
    from .sheets import SheetsClient
    config = (environ.get("HISTORY_READ_SPREADSHEETS") or
              environ.get("HISTORY_SPREADSHEETS") or "").strip()
    if not config:
        return None
    return lambda at: read_prices(config, official_id=official_id, at=at,
                                  client_for=lambda sheet_id: SheetsClient(sheet_id, token))

