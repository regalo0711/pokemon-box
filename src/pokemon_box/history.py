"""Long-term price history: every observed listing of every run, appended.

Two tables, one sheet each per month, in a separate spreadsheet per half
year (「BOX買取価格履歴_2027上期」) that the operator creates and shares:

* 観測_YYYY-MM   one row per listing a store published in this run, whether
                 or not its price changed.  Only what this run fetched is
                 written: a price the official sheet kept from an earlier run
                 is never recorded as a new observation.
* 実行記録_YYYY-MM one row per store per run, so a store that failed (no
                 observations, 「不明」) is told apart from a store that was
                 fetched and simply did not list a product (「掲載なし」).

Rows are keyed by (実行ID, 試行番号, 行番号) and (実行ID, 試行番号, 店舗ID).
Writing the same run again appends only the missing rows, so a retry after a
partial failure neither duplicates nor drops anything.  A GitHub "re-run" has
a new 試行番号: it fetched the stores again, so its rows are new observations.

The official spreadsheet is never written here, and nothing here is needed
for the latest prices to be published.
"""
import csv
import gzip
import io
import json
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .sheets import get_many
from collectors.common import MAX_PRICE

JST = timezone(timedelta(hours=9))
TITLE_PREFIX = "BOX買取価格履歴_"
OBS_PREFIX, RUN_PREFIX = "観測_", "実行記録_"
CELL_LIMIT = 20_000_000          # Google Sheets, per spreadsheet (2026-09)
WARN_RATIOS = (0.70, 0.85)       # warn in the Summary from these levels
STOP_CELLS = 19_000_000          # refuse to append past this (CSV stays)
APPEND_CHUNK = 1000
LIVE = "実行時記録"

OBS_COLUMNS = (
    ("run_id", "実行ID"), ("run_attempt", "試行番号"), ("seq", "行番号"),
    ("source_kind", "記録区分"), ("observed_at", "取得日時"),
    ("store_updated_at", "店舗側更新日時"), ("store_id", "店舗ID"), ("store_name", "店舗名"),
    ("product_id", "商品ID"), ("product_name", "商品名"), ("raw_name", "掲載名"),
    ("store_item_id", "店舗側識別子"), ("category", "商品種別"),
    ("raw_condition", "掲載状態"), ("group", "判定状態"), ("raw_price", "原価格"),
    ("price", "採用価格"), ("status", "取得状態"), ("match", "照合状態"),
    ("comparable", "比較対象"), ("source_url", "取得元URL"))
RUN_COLUMNS = (
    ("run_id", "実行ID"), ("run_attempt", "試行番号"), ("store_id", "店舗ID"),
    ("store_name", "店舗名"), ("source_kind", "記録区分"), ("run_at", "実行日時"),
    ("trigger", "起動方法"), ("mode", "実行モード"), ("commit", "コミット"),
    ("enabled", "取得設定"), ("state", "取得状態"), ("fetched_at", "取得日時"),
    ("store_updated_at", "店舗側更新日時"), ("store_updated_text", "店舗側更新表示"),
    ("listings", "取得件数"), ("by_status", "状態別取得件数"), ("valid", "有効価格件数"),
    ("unmatched", "未照合件数"), ("rows", "観測行数"), ("warnings", "警告"),
    ("errors", "エラー理由"))
OBS_HEADER = [title for _, title in OBS_COLUMNS]

# 実行モード (実行記録 H列): what became of the prices a run observed.  An
# observation row has no mode of its own; it takes the one of its store row,
# found by (実行ID, 試行番号, 店舗ID) — every observation has exactly one.
MODE_PUBLISH = "publish"                 # 本番反映: the comparison sheets were written
MODE_PUBLISH_FAILED = "publish-failed"   # 反映失敗: fetched, but the sheet write stopped
MODE_DRY_RUN = "dry-run"                 # 確認のみ: never written to the official sheets
LOCAL_MODES = ("local-read-only", "collector-cli")   # ローカル取得 (実行ID local-…)
CLASS_PUBLISHED, CLASS_FAILED = "本番反映", "反映失敗"
CLASS_DRY_RUN, CLASS_LOCAL, CLASS_UNKNOWN = "確認のみ", "ローカル取得", "不明"
CLASSES = (CLASS_PUBLISHED, CLASS_DRY_RUN, CLASS_LOCAL, CLASS_FAILED, CLASS_UNKNOWN)


def observation_class(run_id, mode) -> str:
    """One of CLASSES for a store row (実行ID, 実行モード).

    A ``local-`` run ID always means a fetch made on a local machine, whatever
    its mode; otherwise the mode tells published / dry run / stopped publish.
    An unknown mode is 「不明」, never guessed."""
    if str(run_id).startswith("local-") or mode in LOCAL_MODES:
        return CLASS_LOCAL
    return {MODE_PUBLISH: CLASS_PUBLISHED, MODE_PUBLISH_FAILED: CLASS_FAILED,
            MODE_DRY_RUN: CLASS_DRY_RUN}.get(str(mode or ""), CLASS_UNKNOWN)
RUN_HEADER = [title for _, title in RUN_COLUMNS]

GROUP_LABELS = {"first": "シュリンクあり", "second": "シュリンクなし"}  # ポケカBOX
# The price groups mean different things per category (商品種別).
_SET_GROUPS = {"first": "未開封"}
GROUP_LABELS_BY_CATEGORY = {
    "対象BOX": GROUP_LABELS,
    "スペシャルセット": _SET_GROUPS, "スペシャルBOX": _SET_GROUPS,
    "スタートデッキ": _SET_GROUPS, "スターターセット": _SET_GROUPS,
    "ワンピースBOX": {"first": "テープ未カット", "second": "テープカット"}}
COMPARED_CATEGORIES = set(GROUP_LABELS_BY_CATEGORY)
CONDITION_LABELS = {"sealed": "シュリンクあり", "unsealed": "シュリンクなし",
                    "unopened": "未開封", "tape_cut": "テープカット", "opened": "開封済み",
                    "unknown": "不明"}
STATUS_LABELS = {"success": "取得成功", "unavailable": "未掲載（価格なし）",
                 "suspended": "買取停止", "over_limit": "安全上限による除外",
                 "error": "取得失敗（価格の形式不正）", "": "判定なし"}
UNMATCHED = ("未照合", "新規（商品マスタへ要確認で追加）", "他店舗の新規商品と統合", "曖昧", "重複")
NOT_TARGET = "対象外（BOX以外の掲載）"  # kept as written in earlier history (packs, cartons, others)
NOT_RESOLVED = "照合なし（取得範囲の異常などで不採用）"
NOT_JUDGED = "対象外（比較しない状態・価格未判定）"
NOT_MATCHED_YET = "照合未実施（反映停止）"


class HistoryError(RuntimeError):
    """History was not saved; the published prices are not affected."""


class HistoryDestinationError(HistoryError):
    """Wrong or unknown destination: nothing is written."""


class HistoryStructureError(HistoryError):
    """The destination sheet does not have the expected columns."""


class HistoryCapacityError(HistoryError):
    """Appending would pass the safe cell budget of the spreadsheet."""


# --- building rows ---------------------------------------------------------
def jst(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(JST).isoformat(timespec="seconds")


PERIOD = re.compile(r"(\d{4})(上期|下期|Q[1-4])")


def period_of(month: str) -> str:
    """Default half-year period: '2027-03' → '2027上期', '2027-07' → '2027下期'."""
    year, mon = month.split("-")
    return f"{year}{'上期' if int(mon) <= 6 else '下期'}"


def months_of(period: str) -> set[str]:
    """Months a period covers: 2027上期 = 01-06, 2027下期 = 07-12, 2027Q2 = 04-06."""
    match = PERIOD.fullmatch(period)
    if not match:
        raise HistoryDestinationError(f"unknown period {period!r} (例: 2027上期、2027Q1)")
    year, part = match.groups()
    first = {"上期": 1, "下期": 7}.get(part) or 3 * int(part[1]) - 2
    length = 3 if part.startswith("Q") else 6
    return {f"{year}-{m:02d}" for m in range(first, first + length)}


def period_for(table: dict[str, str], month: str) -> str | None:
    """The configured period (half year or quarter) that covers ``month``."""
    return next((p for p in table if month in months_of(p)), None)


def _key(shop_id: str, raw_name: str, raw_condition: str, group: str, status: str,
         fetched_at: str) -> tuple:
    return (shop_id, raw_name, raw_condition, group, status,
            datetime.fromisoformat(fetched_at).isoformat())


def build(run: dict, stores: list[dict], resolution: list[dict] | None, *,
          source_kind: str = LIVE) -> tuple[list[dict], list[dict]]:
    """Rows for one run.

    ``run``: run_id, run_attempt, trigger, mode, commit.
    ``stores``: one dict per store in display order: shop_id, label,
    enabled (bool or None), state, detail, warnings (list), failures (dict),
    listings (RawListing-like objects or dicts, in published order),
    fetched_at, store_updated_at, store_updated_text.
    ``resolution``: 商品照合 entries of the run, or None if matching did not run.
    """
    matched: dict[tuple, deque] = defaultdict(deque)
    for entry in resolution or []:
        matched[_key(entry["shop_id"], entry["raw_name"], entry["raw_condition"],
                     entry["price_group"], entry["status"], entry["fetched_at"])].append(entry)
    run_at = min((s["fetched_at"] for s in stores if s.get("fetched_at")), default="")
    observations: list[dict] = []
    runs: list[dict] = []
    base = {"run_id": str(run["run_id"]), "run_attempt": int(run.get("run_attempt") or 1),
            "source_kind": source_kind}
    for store in stores:
        rows = []
        for listing in store.get("listings") or []:
            item = listing if isinstance(listing, dict) else listing.__dict__
            fetched = item["fetched_at"]
            fetched = fetched.isoformat() if isinstance(fetched, datetime) else fetched
            group, status = item.get("price_group") or "", item.get("status") or ""
            entries = matched.get(_key(store["shop_id"], item["raw_name"],
                                       item.get("raw_condition") or "", group, status, fetched))
            entry = entries.popleft() if entries else None
            if entry is not None:
                match, comparable = entry["match"], bool(entry["compared"])
                product_id, name = entry["product_id"], entry["product_name"]
                price = entry["raw_price"] if status == "success" else None
            else:
                comparable, product_id = False, ""
                name = item.get("product_name") or ""
                price = None
                if item.get("category") not in COMPARED_CATEGORIES:
                    match = NOT_TARGET
                elif not status:
                    match = NOT_JUDGED
                elif resolution is None:
                    match = NOT_MATCHED_YET
                else:
                    match = NOT_RESOLVED
            raw_price = item.get("raw_price")
            rows.append({
                **base, "seq": 0, "observed_at": jst(fetched),
                "store_updated_at": store.get("store_updated_at") or "",
                "store_id": store["shop_id"], "store_name": store["label"],
                "product_id": product_id, "product_name": name,
                "raw_name": item["raw_name"], "store_item_id": item.get("store_item_id") or "",
                "category": item.get("category") or "",
                "raw_condition": item.get("raw_condition") or "",
                "group": GROUP_LABELS_BY_CATEGORY.get(item.get("category"), {}).get(group)
                or CONDITION_LABELS.get(
                    item.get("condition") or "", ""),
                "raw_price": "" if raw_price is None else raw_price,
                # 採用価格 never holds a price at or above the safety cap;
                # the published value stays in 原価格.
                "price": price if type(price) is int and 0 < price < MAX_PRICE else "",
                "status": STATUS_LABELS.get(status, status), "match": match,
                "comparable": 1 if comparable and price else 0,
                "source_url": item.get("source_url") or ""})
        observations += rows
        by_status = Counter(r["status"] for r in rows)
        runs.append({
            **base, "store_id": store["shop_id"], "store_name": store["label"],
            "run_at": jst(run_at) if run_at else "",
            "trigger": run.get("trigger", ""), "mode": run.get("mode", ""),
            "commit": (run.get("commit") or "")[:12],
            "enabled": {True: "ON", False: "OFF"}.get(store.get("enabled"), ""),
            "state": store["state"],
            "fetched_at": jst(store["fetched_at"]) if store.get("fetched_at") else "",
            "store_updated_at": store.get("store_updated_at") or "",
            "store_updated_text": store.get("store_updated_text") or "",
            "listings": len(rows),
            "by_status": "、".join(f"{k} {v}" for k, v in by_status.items()),
            "valid": sum(r["comparable"] for r in rows),
            "unmatched": sum(r["match"] in UNMATCHED for r in rows),
            "rows": len(rows),
            "warnings": "; ".join(store.get("warnings") or []),
            "errors": "; ".join(
                ([store.get("detail", "")] if store["state"] == "error" else [])
                + [f"{k}: {v}" for k, v in (store.get("failures") or {}).items()])})
    for number, row in enumerate(observations, 1):
        row["seq"] = number
    return observations, runs


def month_of(runs: list[dict], observations: list[dict]) -> str:
    """The month (JST) a run belongs to: all its rows go to one sheet."""
    times = [r["run_at"] for r in runs if r["run_at"]] or [o["observed_at"] for o in observations]
    if not times:
        raise HistoryError("the run has no time to file it under")
    return min(times)[:7]


# --- CSV in the run's artifact ----------------------------------------------
def save_csv(out_dir: Path, observations: list[dict], runs: list[dict]) -> Path:
    """history/observations.csv.gz + store_runs.csv.gz (UTF-8 BOM, gzip)."""
    return _write_csv(out_dir / "history", observations, runs)


def _write_csv(folder: Path, observations: list[dict], runs: list[dict]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, columns, rows in (("observations", OBS_COLUMNS, observations),
                                ("store_runs", RUN_COLUMNS, runs)):
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow([title for _, title in columns])
        for row in rows:
            writer.writerow([row.get(key, "") for key, _ in columns])
        with gzip.GzipFile(folder / f"{name}.csv.gz", "wb", mtime=0) as stream:
            stream.write(buffer.getvalue().encode("utf-8-sig"))
    return folder


def mark_publish_failed(folder: Path) -> int:
    """Set 実行モード publish → publish-failed in a saved run (store_runs.csv.gz).

    Called when the sheet write of a publish run stopped, before the rows are
    appended and the artifact is kept, so the history tells these prices were
    not (or not completely) published.  Observations are not touched.
    Returns the number of store rows changed (0 if there is no CSV)."""
    path = folder / "store_runs.csv.gz"
    if not path.exists():
        return 0
    if not (folder / "observations.csv.gz").exists():
        return 0
    observations, runs = load_csv(folder)
    changed = 0
    for row in runs:
        if row.get("mode") == MODE_PUBLISH:
            row["mode"] = MODE_PUBLISH_FAILED
            changed += 1
    if changed:
        _write_csv(folder, observations, runs)
    return changed


def load_csv(folder: Path) -> tuple[list[dict], list[dict]]:
    """Rows saved by ``save_csv`` (for recovery from a run's artifact)."""
    out = []
    for name, columns in (("observations", OBS_COLUMNS), ("store_runs", RUN_COLUMNS)):
        with gzip.open(folder / f"{name}.csv.gz", "rt", encoding="utf-8-sig") as stream:
            reader = csv.reader(stream)
            header = next(reader)
            if header != [title for _, title in columns]:
                raise HistoryStructureError(f"{name}.csv.gz has unexpected columns")
            rows = []
            for values in reader:
                row = dict(zip([k for k, _ in columns], values))
                for key in ("run_attempt", "seq", "comparable", "listings", "valid",
                            "unmatched", "rows"):
                    if row.get(key, "") != "":
                        row[key] = int(row[key])
                for key in ("price",):
                    if row.get(key):
                        row[key] = int(row[key])
                rows.append(row)
            out.append(rows)
    return out[0], out[1]


# --- destination -----------------------------------------------------------
def destinations(text: str, *, official_id: str) -> dict[str, str]:
    """GitHub variable HISTORY_SPREADSHEETS: {"2026下期": "<ID>", "2027Q1": "<ID>", ...}.

    Half years and quarters can be mixed (no month in two periods), so the
    file can be switched to quarters by settings alone."""
    try:
        table = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HistoryDestinationError(f"HISTORY_SPREADSHEETS is not JSON: {exc}") from exc
    if not isinstance(table, dict) or not table:
        raise HistoryDestinationError("HISTORY_SPREADSHEETS must map 期 to a spreadsheet ID")
    out, covered = {}, {}
    for period, sheet_id in table.items():
        for month in months_of(str(period)):
            if month in covered:
                raise HistoryDestinationError(
                    f"{covered[month]} と {period} が同じ月（{month}）を含んでいます")
            covered[month] = period
        if not isinstance(sheet_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,}", sheet_id):
            raise HistoryDestinationError(f"{period}: not a spreadsheet ID")
        if sheet_id == official_id:
            raise HistoryDestinationError(f"{period}: the official spreadsheet is not a history file")
        out[period] = sheet_id
    if len(set(out.values())) != len(out):
        raise HistoryDestinationError("one spreadsheet is set for two periods")
    return out


def upcoming_warnings(config: str, *, official_id: str, client_for, month: str,
                      today: datetime) -> list[str]:
    """Warnings about the next period's file, from two weeks before it starts.

    Not configured → the 未設定 warning.  Configured → its file is opened
    (one metadata read) to check that it is shared with the service account
    and has the right name, so a wrong ID is found before the period starts
    instead of on its first day.  Never raises: this only warns."""
    try:
        table = destinations(config, official_id=official_id)
    except HistoryError as exc:
        return [f"HISTORY_SPREADSHEETS を確認してください：{exc}"]
    missing = next_period_warning(table, month, today)
    if missing:
        return [missing]
    ahead = (today + timedelta(days=14)).astimezone(JST).strftime("%Y-%m")
    period = period_for(table, ahead) if ahead > month else None
    if period is None or period == period_for(table, month):
        return []
    expected = f"{TITLE_PREFIX}{period}"
    try:
        title = client_for(table[period]).metadata().get("properties", {}).get("title", "")
    except Exception as exc:  # not shared, wrong ID, API error
        return [f"次の期の履歴ファイル（{period}）を開けません：{type(exc).__name__}: {exc}"
                f"。サービスアカウントへの共有（編集者）とIDを確認してください（{ahead}-01から必要）"]
    if title != expected:
        return [f"次の期の履歴ファイル（{period}）の名前が「{title}」です。"
                f"「{expected}」に直してください（{ahead}-01から必要）"]
    return []


def next_period_warning(table: dict[str, str], month: str, today: datetime) -> str:
    """Warn two weeks ahead when the coming month has no file yet."""
    ahead = (today + timedelta(days=14)).astimezone(JST).strftime("%Y-%m")
    if ahead <= month or period_for(table, ahead):
        return ""
    upcoming = period_of(ahead)
    return (f"{ahead}以降の履歴ファイルが未設定です（{ahead}-01から必要）。"
            f"「{TITLE_PREFIX}{upcoming}」（四半期なら「{TITLE_PREFIX}{ahead[:4]}Q"
            f"{(int(ahead[5:]) + 2) // 3}」）を作成・共有し、HISTORY_SPREADSHEETSに追加してください")


@dataclass
class AppendResult:
    spreadsheet_title: str
    month: str
    appended: int
    already_present: int
    run_rows_appended: int
    cells: int
    warnings: list

    def as_dict(self) -> dict:
        return {"file": self.spreadsheet_title, "month": self.month,
                "appended": self.appended, "already_present": self.already_present,
                "store_runs_appended": self.run_rows_appended, "cells": self.cells,
                "cell_ratio": round(self.cells / CELL_LIMIT, 4), "warnings": self.warnings}


def _cells(metadata: dict) -> int:
    return sum(s["properties"]["gridProperties"]["rowCount"]
               * s["properties"]["gridProperties"]["columnCount"]
               for s in metadata.get("sheets", []))


def _ensure_sheet(client, metadata: dict, name: str, header: list[str],
                  found: list | None = None) -> int:
    """Check (or create, exactly as wide as the header) one month sheet.
    Returns the cells a new sheet adds.  ``found``: row 1, already read."""
    titles = {s["properties"]["title"]: s["properties"] for s in metadata["sheets"]}
    if name in titles:
        width = titles[name]["gridProperties"]["columnCount"]
        if found is None:
            found = client.get_values(f"'{name}'!1:1")
        if width != len(header) or not found or [str(v) for v in found[0]] != header:
            raise HistoryStructureError(f"{name}: the columns are not the history columns")
        return 0
    # Sheets refuses to freeze every row of a sheet, so the new sheet has the
    # heading row plus one empty row (appends fill it first).
    client.batch_update([{"addSheet": {"properties": {
        "title": name, "gridProperties": {"rowCount": 2, "columnCount": len(header),
                                          "frozenRowCount": 1}}}}])
    client.update_values(f"'{name}'!A1", [header])
    return 2 * len(header)


def _text(value) -> str:
    """A cell as read back (UNFORMATTED_VALUE gives 3 or 3.0) in the form written."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def _present(client, name: str, run_id: str, attempt: int,
             values: list | None = None) -> Counter:
    """Third key (行番号 or 店舗ID) of the rows already written for one run
    attempt, with how many times each is there.  Other runs and attempts
    (the same price observed at another time) are never counted.
    ``values``: A2:C already read."""
    if values is None:
        values = client.get_values(f"'{name}'!A2:C")
    return Counter(_text(v[2]) for v in values
                   if len(v) >= 3 and _text(v[0]) == str(run_id)
                   and _text(v[1]) == str(attempt))


def _check_once(found: Counter, expected: list[str], name: str, run_id: str, attempt) -> list[str]:
    """Every expected key present and no other key of this run (else HistoryError).
    Returns keys written more than once: reported, never deleted."""
    missing = [k for k in expected if found[k] == 0]
    extra = sorted(set(found) - set(expected))
    if missing or extra:
        parts = [f"{label} {len(keys)}件（{', '.join(keys[:5])}{' …' if len(keys) > 5 else ''}）"
                 for label, keys in (("欠損", missing), ("想定外", extra)) if keys]
        raise HistoryError(f"{name}: 実行{run_id}-{attempt}の行が一致しません：" + "、".join(parts))
    return sorted(k for k, n in found.items() if n > 1)


def append(client, observations: list[dict], runs: list[dict], *,
           expected_title: str, month: str) -> AppendResult:
    """Append one run's rows (only those not yet present) and verify them."""
    if not runs:
        raise HistoryError("no store rows to record")
    keys = {(r["run_id"], r["run_attempt"]) for r in runs}
    keys |= {(o["run_id"], o["run_attempt"]) for o in observations}
    if len(keys) != 1:
        raise HistoryError("rows of more than one run")
    (run_id, attempt), = keys
    metadata = client.metadata()
    title = metadata.get("properties", {}).get("title", "")
    if title != expected_title:
        raise HistoryDestinationError(
            f"保存先のファイル名が「{title}」です（「{expected_title}」であること）")
    obs_name, run_name = f"{OBS_PREFIX}{month}", f"{RUN_PREFIX}{month}"
    budget = _cells(metadata) + len(observations) * len(OBS_HEADER) + len(runs) * len(RUN_HEADER)
    if budget > STOP_CELLS:
        raise HistoryCapacityError(
            f"{title}: {budget:,}セルになるため追記を停止（上限{CELL_LIMIT:,}）。次のファイルに切り替えてください")
    # Headings and the keys already saved of both month sheets: one request.
    titles = {s["properties"]["title"] for s in metadata["sheets"]}
    existing = [name for name in (obs_name, run_name) if name in titles]
    read = dict(zip([(n, part) for n in existing for part in ("1:1", "A2:C")],
                    get_many(client, [f"'{n}'!{part}" for n in existing
                                      for part in ("1:1", "A2:C")]))) if existing else {}
    added = _ensure_sheet(client, metadata, obs_name, OBS_HEADER, read.get((obs_name, "1:1")))
    added += _ensure_sheet(client, metadata, run_name, RUN_HEADER, read.get((run_name, "1:1")))

    present = _present(client, obs_name, run_id, attempt, read.get((obs_name, "A2:C"), []))
    missing = [o for o in observations if str(o["seq"]) not in present]
    for start in range(0, len(missing), APPEND_CHUNK):
        chunk = missing[start:start + APPEND_CHUNK]
        client.append_values(f"'{obs_name}'!A1",
                             [[row.get(k, "") for k, _ in OBS_COLUMNS] for row in chunk])
    doubled = _check_once(_present(client, obs_name, run_id, attempt),
                          [str(o["seq"]) for o in observations], obs_name, run_id, attempt)
    doubled = sorted(doubled, key=lambda k: int(k) if k.isdigit() else 0)
    # 実行記録 is not written between the read above and here.
    have = _present(client, run_name, run_id, attempt, read.get((run_name, "A2:C"), []))
    new_runs = [r for r in runs if str(r["store_id"]) not in have]
    if new_runs:
        client.append_values(f"'{run_name}'!A1",
                             [[row.get(k, "") for k, _ in RUN_COLUMNS] for row in new_runs])
        run_doubled = _check_once(_present(client, run_name, run_id, attempt),
                                  [str(r["store_id"]) for r in runs], run_name, run_id, attempt)
    else:
        # Nothing appended: the read above is current, so doubled rows are
        # found without another request (reported only, never deleted).
        run_doubled = sorted(k for k, n in have.items() if n > 1)
    warnings_runs = (f"{run_name}: 実行{run_id}-{attempt}の店舗 {'、'.join(run_doubled)} "
                     "が2回以上記録されています（削除はしていません）") if run_doubled else ""
    # Appends insert exactly their rows, so the size is known without another
    # read (an upper bound: a new sheet's empty second row may be filled).
    cells = (_cells(metadata) + added + len(missing) * len(OBS_HEADER)
             + len(new_runs) * len(RUN_HEADER))
    warnings = []
    if doubled:
        # Never deleted or rewritten here; reported so the operator knows.
        warnings.append(f"{obs_name}: 実行{run_id}-{attempt}の行番号 {'、'.join(doubled[:10])}"
                        f"{'…' if len(doubled) > 10 else ''} が2回以上記録されています（削除はしていません）")
    if warnings_runs:
        warnings.append(warnings_runs)
    if cells >= CELL_LIMIT * WARN_RATIOS[0]:
        level = "要切替" if cells >= CELL_LIMIT * WARN_RATIOS[1] else "注意"
        warnings.append(f"{level}: {title} のセル使用量 {cells:,}"
                        f"（上限{CELL_LIMIT:,}の{cells / CELL_LIMIT:.0%}）")
    return AppendResult(title, month, len(missing), len(observations) - len(missing),
                        len(new_runs), cells, warnings)


def publish(folder: Path, *, config: str, official_id: str, client_for, today=None) -> dict:
    """Append a saved run (``folder`` = history/ of the run) to its half-year file.

    ``client_for(spreadsheet_id)`` returns a Sheets client.  Raises
    HistoryError subclasses; the caller reports them."""
    observations, runs = load_csv(folder)
    month = month_of(runs, observations)
    table = destinations(config, official_id=official_id)
    period = period_for(table, month)
    if period is None:
        raise HistoryDestinationError(
            f"{month}（{period_of(month)}）の履歴ファイルがHISTORY_SPREADSHEETSに設定されていません")
    result = append(client_for(table[period]), observations, runs,
                    expected_title=f"{TITLE_PREFIX}{period}", month=month).as_dict()
    result["warnings"] += upcoming_warnings(config, official_id=official_id,
                                            client_for=client_for, month=month,
                                            today=today or datetime.now(JST))
    return result


def main() -> int:
    """Recovery: append a downloaded run's history/ folder again (no duplicates)."""
    import argparse
    import os
    from .sheets import SheetsClient

    parser = argparse.ArgumentParser(description="Append a saved run to the price history")
    parser.add_argument("folder", type=Path, help="the history/ folder of a collected-data artifact")
    args = parser.parse_args()
    token = os.environ["ACCESS_TOKEN"]
    result = publish(args.folder, config=os.environ["HISTORY_SPREADSHEETS"],
                     official_id=os.environ["SPREADSHEET_ID"].strip(),
                     client_for=lambda sheet_id: SheetsClient(sheet_id, token))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
