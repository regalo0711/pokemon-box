"""Bulk import of earlier runs into the price-history files (GitHub Actions).

Used by the workflow modes ``history-import-dry-run`` / ``history-import``.
The job downloads the ``collected-data`` artifacts of the given run IDs with
its own GITHUB_TOKEN, so no raw data is ever committed to the repository and
no new credential is needed (Sheets: the existing WIF token).

Steps (the dry run stops after 2):

1. Rows per run: an artifact that already has ``history/`` (runs from
   2026-12-12 on) is used exactly as the run saved it, so its keys match the
   rows that run may already have written; an older artifact is rebuilt from
   ``raw/collected.json`` + ``matched/matched.csv`` by ``history_import``.
2. Plan against what is in the history file now (all of it, including rows
   written by scheduled runs, by an earlier import and by hand):
   * key (実行ID, 試行番号, 行番号) / (実行ID, 試行番号, 店舗ID): only missing
     rows are written; a key already there twice, or with other content
     (店舗ID, 取得日時), stops the import before any write;
   * the same store fetch (店舗ID + 取得日時) already recorded under another
     実行ID (e.g. imported earlier from a local copy) is skipped, not doubled;
   * title of the period file, cell budget (history.STOP_CELLS).
3. Append in large blocks (values.append, BULK_CHUNK rows per request), first
   observations then store runs, month by month.
4. Read everything back and check every planned key is there exactly once
   with the planned content.  Any difference is reported and the job fails.

Running it again is always safe: rows already present are never re-written,
so a lost response or a stop half way is finished by the next run.
"""
import argparse
import json
import os
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import history, history_import, history_staging

BULK_CHUNK = 2000      # rows per values.append (≈ 0.7 MB; Google recommends ≤ 2 MB)
READ_WINDOW = 20000    # rows per read when indexing a month sheet
OBS_WIDTH, RUN_WIDTH = 7, 12   # A:G (… 店舗ID), A:L (… 取得日時)
SHOWN = 5


def _t(value) -> str:
    return history._text(value)


@dataclass
class Unit:
    """The rows of one run (実行ID, 試行番号) from one source."""
    origin: str
    how: str
    observations: list
    runs: list
    run_id: str = ""
    attempt: str = ""
    month: str = ""

    def __post_init__(self):
        keys = {(str(r["run_id"]), str(r["run_attempt"])) for r in self.runs + self.observations}
        if len(keys) != 1:
            raise ValueError(f"{self.origin}: 1つの実行の行ではありません {sorted(keys)[:3]}")
        (self.run_id, self.attempt), = keys
        self.month = history.month_of(self.runs, self.observations)


# --- 1. sources ---------------------------------------------------------------
def load_sources(paths: list[Path], scratch: Path) -> tuple[list[Unit], list[dict]]:
    """Units in the given order, and the sources that gave no rows (with why)."""
    units, skipped = [], []
    for number, path in enumerate(paths):
        try:
            source = path
            if path.suffix == ".zip":
                source = history_import._unzip(path, scratch / f"zip{number}")
            if (source / "history" / "observations.csv.gz").exists():
                folders, how = [source / "history"], "成果物の履歴CSV（実行時の記録をそのまま）"
            elif (source / "observations.csv.gz").exists():
                folders, how = [source], "履歴CSV"
            else:
                out = scratch / f"rebuilt{number}"
                # history_import takes the run ID from a digits-only folder
                # name (work/<run ID>/…), as the job lays the downloads out.
                report = history_import.import_runs([path], out)
                skipped += report["skipped"]
                folders = [Path(item["folder"]) for item in report["imported"]]
                how = "成果物の原データから再作成（取得時の照合）"
                if not folders and not report["skipped"]:
                    skipped.append({"source": str(path), "reason": "取り込める行がありません"})
            for folder in folders:
                units.append(Unit(str(path), how, *history.load_csv(folder)))
        except (OSError, ValueError, KeyError, history.HistoryError) as exc:
            skipped.append({"source": str(path), "reason": f"{type(exc).__name__}: {exc}"})
    return units, skipped


# --- 2. what the sheet holds -----------------------------------------------------
@dataclass
class SheetIndex:
    exists: bool = False
    rows: int = 0
    keys: Counter = field(default_factory=Counter)          # (run, attempt, third)
    content: dict = field(default_factory=dict)             # key → (店舗ID, 取得日時)
    modes: dict = field(default_factory=dict)               # 実行記録: key → 実行モード
    by_run: dict = field(default_factory=lambda: defaultdict(set))
    fetches: dict = field(default_factory=lambda: defaultdict(set))  # (店舗ID, 時刻) → runs


def _read_sheet(client, name: str, props: dict | None, header: list[str], kind: str) -> SheetIndex:
    index = SheetIndex()
    if props is None:
        return index
    grid = props["gridProperties"]
    found = client.get_values(f"'{name}'!1:1")
    if grid["columnCount"] != len(header) or not found or [str(v) for v in found[0]] != header:
        raise history.HistoryStructureError(f"{name}: the columns are not the history columns")
    index.exists = True
    width = OBS_WIDTH if kind == "obs" else RUN_WIDTH
    end_col = chr(ord("A") + width - 1)
    for start in range(2, grid["rowCount"] + 1, READ_WINDOW):
        stop = min(start + READ_WINDOW - 1, grid["rowCount"])
        for values in client.get_values(f"'{name}'!A{start}:{end_col}{stop}"):
            values = [_t(v) for v in values] + [""] * (width - len(values))
            if not any(values):
                continue
            index.rows += 1
            if kind == "obs":
                key, store, at = tuple(values[:3]), values[6], values[4]
            else:
                key, store, at = tuple(values[:3]), values[2], values[11]
                index.modes[key] = values[7]
            index.keys[key] += 1
            index.content[key] = (store, at)
            index.by_run[key[:2]].add(key[2])
            if at:
                index.fetches[(store, at)].add(key[:2])
    return index


@dataclass
class Target:
    period: str
    sheet_id: str
    title: str = ""
    cells: int = 0
    sheets: dict = field(default_factory=dict)   # name → properties
    index: dict = field(default_factory=dict)    # name → SheetIndex
    new_cells: int = 0


def _names(month: str) -> tuple[str, str]:
    return f"{history.OBS_PREFIX}{month}", f"{history.RUN_PREFIX}{month}"


def _open(client, target: Target, months: set[str]) -> None:
    metadata = client.metadata()
    target.title = metadata.get("properties", {}).get("title", "")
    target.cells = history._cells(metadata)
    target.sheets = {s["properties"]["title"]: s["properties"] for s in metadata.get("sheets", [])}
    for month in sorted(months):
        obs, run = _names(month)
        target.index[obs] = _read_sheet(client, obs, target.sheets.get(obs), history.OBS_HEADER, "obs")
        target.index[run] = _read_sheet(client, run, target.sheets.get(run), history.RUN_HEADER, "run")


def _short(items) -> str:
    items = [str(i) for i in items]
    return ", ".join(items[:SHOWN]) + (f" …ほか{len(items) - SHOWN}件" if len(items) > SHOWN else "")


def plan(units: list[Unit], targets: dict[str, Target]) -> tuple[list[dict], list[str]]:
    """Rows to write per unit, and the problems that stop the import."""
    problems: list[str] = []
    seen: dict[tuple, tuple] = {}     # (店舗ID, 取得日時) → run key, within this import
    done: set[tuple] = set()
    planned = []
    for unit in units:
        rkey = (unit.run_id, unit.attempt)
        entry = {"origin": unit.origin, "how": unit.how, "run_id": unit.run_id,
                 "attempt": unit.attempt, "month": unit.month, "file": "",
                 "observations": len(unit.observations), "store_runs": len(unit.runs),
                 "obs_present": 0, "runs_present": 0, "obs_write": [], "runs_write": [],
                 "skipped_stores": [], "expect_obs": [], "expect_runs": [], "expect_modes": [],
                 "mode_notes": [], "classes": Counter()}
        planned.append(entry)
        if rkey in done:
            entry["skipped_stores"].append("（同じ実行が別のソースにもあるため、このソースは使わない）")
            entry["observations"] = entry["store_runs"] = 0
            continue
        done.add(rkey)
        target = next((t for t in targets.values() if unit.month in history.months_of(t.period)), None)
        if target is None:
            problems.append(f"実行{unit.run_id}-{unit.attempt}: {unit.month}"
                            f"（{history.period_of(unit.month)}）の履歴ファイルがHISTORY_SPREADSHEETSにありません")
            continue
        entry["file"] = target.title
        obs_name, run_name = _names(unit.month)
        obs_index, run_index = target.index[obs_name], target.index[run_name]
        stores = defaultdict(lambda: {"obs": [], "run": None})
        for row in unit.observations:
            stores[row["store_id"]]["obs"].append(row)
        for row in unit.runs:
            stores[row["store_id"]]["run"] = row
        kept_seq, kept_store = set(), set()
        for store_id, parts in stores.items():
            times = {row["observed_at"] for row in parts["obs"]}
            if parts["run"] is not None and parts["run"].get("fetched_at"):
                times.add(parts["run"]["fetched_at"])
            others = set()
            for at in times:
                others |= (obs_index.fetches.get((store_id, at), set())
                           | run_index.fetches.get((store_id, at), set()))
                if (store_id, at) in seen:
                    others.add(seen[(store_id, at)])
            others.discard(rkey)
            if others:
                entry["skipped_stores"].append(
                    f"{store_id}: 同じ取得（取得日時 {min(times)}）を実行"
                    f"{_short(sorted('-'.join(k) for k in others))}で登録済み")
                continue
            for at in times:
                seen[(store_id, at)] = rkey
            kept_store.add(str(store_id))
            kept_seq |= {str(row["seq"]) for row in parts["obs"]}
        for kind, rows, index, third, name in (
                ("obs", unit.observations, obs_index, "seq", obs_name),
                ("runs", unit.runs, run_index, "store_id", run_name)):
            wanted = kept_seq if kind == "obs" else kept_store
            every = {str(row[third]) for row in rows}
            for row in rows:
                if str(row[third]) not in wanted:
                    continue
                key = (unit.run_id, unit.attempt, str(row[third]))
                content = (str(row["store_id"]),
                           row["observed_at"] if kind == "obs" else row.get("fetched_at", ""))
                entry[f"expect_{kind}"].append((key, content))
                count = index.keys.get(key, 0)
                if count == 0:
                    entry[f"{kind}_write"].append(row)
                    if kind == "runs":
                        entry["expect_modes"].append((key, row.get("mode", "")))
                elif count > 1:
                    problems.append(f"{name}: {'-'.join(key)} が{count}行あります（重複。手で1行にしてから再実行）")
                elif index.content[key] != content:
                    problems.append(f"{name}: {'-'.join(key)} の内容が違います（シート {index.content[key]}、"
                                    f"取込 {content}）。別のデータが同じ番号で登録されています")
                else:
                    entry[f"{kind}_present"] += 1
                    if kind == "runs" and index.modes.get(key, "") != row.get("mode", ""):
                        # never rewritten here: reported so the operator can correct it
                        entry["mode_notes"].append(
                            f"{name}: {'-'.join(key)} の実行モードはシートでは「{index.modes.get(key, '')}」、"
                            f"取込データでは「{row.get('mode', '')}」（書き換えていません）")
            extra = index.by_run.get(rkey, set()) - every
            if extra:
                problems.append(f"{name}: 実行{unit.run_id}-{unit.attempt}に取込データにない行があります"
                                f"（{_short(sorted(extra, key=lambda x: (len(x), x)))}）")
        mode_of = {str(r["store_id"]): r.get("mode", "") for r in unit.runs}
        for row in entry["obs_write"]:
            entry["classes"][history.observation_class(unit.run_id, mode_of.get(str(row["store_id"])))] += 1
        if entry["classes"].get(history.CLASS_UNKNOWN):
            problems.append(f"実行{unit.run_id}-{unit.attempt}: 実行モード「{'、'.join(sorted(set(mode_of.values())))}」"
                            "から本番反映・確認のみ・ローカル取得・反映失敗を判別できません")
        target.new_cells += (len(entry["obs_write"]) * len(history.OBS_HEADER)
                             + len(entry["runs_write"]) * len(history.RUN_HEADER))
    for target in targets.values():
        for month in {e["month"] for e in planned
                      if e["file"] == target.title and (e["obs_write"] or e["runs_write"])}:
            for name, header in zip(_names(month), (history.OBS_HEADER, history.RUN_HEADER)):
                if not target.index[name].exists:   # created with the heading + 1 spare row
                    target.new_cells += 2 * len(header)
        if target.title != f"{history.TITLE_PREFIX}{target.period}":
            problems.append(f"保存先のファイル名が「{target.title}」です"
                            f"（「{history.TITLE_PREFIX}{target.period}」であること）")
        if target.cells + target.new_cells > history.STOP_CELLS:
            problems.append(f"{target.title}: 取込後 {target.cells + target.new_cells:,}セルになるため停止"
                            f"（停止基準 {history.STOP_CELLS:,}）")
    return planned, problems


# --- 3. write, 4. verify ------------------------------------------------------------
def write(clients: dict, targets: dict[str, Target], planned: list[dict]) -> int:
    """Append the planned rows; returns the number of write requests."""
    requests = 0
    for period, target in targets.items():
        client = clients[period]
        metadata = client.metadata()
        by_month = defaultdict(lambda: {"obs": [], "runs": []})
        for entry in planned:
            if entry["file"] == target.title and (entry["obs_write"] or entry["runs_write"]):
                by_month[entry["month"]]["obs"] += entry["obs_write"]
                by_month[entry["month"]]["runs"] += entry["runs_write"]
        for month, rows in sorted(by_month.items()):
            obs_name, run_name = _names(month)
            for name, header in ((obs_name, history.OBS_HEADER), (run_name, history.RUN_HEADER)):
                history._ensure_sheet(client, metadata, name, header)
                metadata = client.metadata()
            for name, columns, data in ((obs_name, history.OBS_COLUMNS, rows["obs"]),
                                        (run_name, history.RUN_COLUMNS, rows["runs"])):
                for start in range(0, len(data), BULK_CHUNK):
                    client.append_values(f"'{name}'!A1", [[row.get(k, "") for k, _ in columns]
                                                          for row in data[start:start + BULK_CHUNK]])
                    requests += 1
    return requests


def verify(clients: dict, targets: dict[str, Target], planned: list[dict]) -> dict:
    """Read back: every planned key exactly once, with the planned content."""
    missing, doubled, differs, modes = [], [], [], []
    for period, target in targets.items():
        months = {e["month"] for e in planned if e["file"] == target.title}
        fresh = Target(period, target.sheet_id)
        _open(clients[period], fresh, months)
        target.cells_after = fresh.cells
        target.rows_after = {name: index.rows for name, index in fresh.index.items()}
        for entry in planned:
            if entry["file"] != target.title:
                continue
            obs_name, run_name = _names(entry["month"])
            for kind, name in (("obs", obs_name), ("runs", run_name)):
                index = fresh.index[name]
                for key, content in entry[f"expect_{kind}"]:
                    count = index.keys.get(key, 0)
                    label = f"{name}:{'-'.join(key)}"
                    if count == 0:
                        missing.append(label)
                    elif count > 1:
                        doubled.append(label)
                    elif index.content[key] != content:
                        differs.append(label)
            for key, mode in entry["expect_modes"]:
                if fresh.index[run_name].keys.get(key, 0) and fresh.index[run_name].modes.get(key) != mode:
                    modes.append(f"{run_name}:{'-'.join(key)}")
    return {"ok": not (missing or doubled or differs or modes), "missing": len(missing),
            "duplicated": len(doubled), "different": len(differs) + len(modes),
            "examples": [*missing[:SHOWN], *doubled[:SHOWN], *differs[:SHOWN], *modes[:SHOWN]]}


def row_counts(targets: dict[str, Target], planned: list[dict]) -> list[dict]:
    """Data rows per month sheet: before, planned additions, expected and read
    back after.  Nothing else writes meanwhile (one concurrency group), so
    after must equal before + added."""
    out = []
    for target in targets.values():
        for name, index in sorted(target.index.items()):
            kind = "obs" if name.startswith(history.OBS_PREFIX) else "runs"
            added = sum(len(e[f"{kind}_write"]) for e in planned
                        if e["file"] == target.title and _names(e["month"])[kind == "runs"] == name)
            after = getattr(target, "rows_after", {}).get(name)
            out.append({"file": target.title, "sheet": name, "before": index.rows, "added": added,
                        "expected": index.rows + added, "after": after,
                        "ok": after is None or after == index.rows + added})
    return out


def mark_failed(units: list[Unit], failed: set[str]) -> list[str]:
    """Runs the operator names as stopped publishes: 実行モード publish →
    publish-failed (the artifact cannot tell; a run's job result is not
    enough either, since a store failure also fails a scheduled job)."""
    problems = []
    for unit in units:
        if unit.run_id not in failed:
            continue
        modes = {r.get("mode", "") for r in unit.runs}
        if modes <= {history.MODE_PUBLISH, history.MODE_PUBLISH_FAILED}:
            for row in unit.runs:
                row["mode"] = history.MODE_PUBLISH_FAILED
        else:
            problems.append(f"実行{unit.run_id}: 反映失敗と指定されましたが、実行モードが"
                            f"「{'、'.join(sorted(modes))}」です（publish の実行だけ指定できます）")
    for run_id in sorted(failed - {u.run_id for u in units}):
        problems.append(f"実行{run_id}: 反映失敗と指定されましたが、取込データにありません")
    return problems


def run_import(units: list[Unit], *, config: str, official_id: str, client_for,
               apply: bool, problems: list[str] | None = None,
               failed_runs: set[str] | None = None) -> dict:
    problems = list(problems or [])
    problems += mark_failed(units, set(failed_runs or ()))
    try:
        table = history.destinations(config, official_id=official_id)
    except history.HistoryError as exc:
        table = {}
        problems.append(f"HISTORY_SPREADSHEETS: {exc}")
    months = {u.month for u in units}
    targets, clients = {}, {}
    for period, sheet_id in table.items():
        wanted = months & history.months_of(period)
        if wanted:
            targets[period] = Target(period, sheet_id)
            clients[period] = client_for(sheet_id)
            try:
                _open(clients[period], targets[period], wanted)
            except Exception as exc:
                problems.append(f"{period}: 履歴ファイルを読めません：{type(exc).__name__}: {exc}")
                targets.pop(period)
    planned, found = plan(units, targets)   # shown even when something already stops it
    problems += found
    report = {"mode": "history-import" if apply else "history-import-dry-run",
              "problems": problems, "runs": [], "files": [], "write_requests": 0,
              "written": {"observations": 0, "store_runs": 0}, "verify": None,
              "classes": dict(sum((e["classes"] for e in planned), Counter())),
              "notes": [n for e in planned for n in e["mode_notes"]]}
    for entry in planned:
        report["runs"].append({k: (len(v) if isinstance(v, list) and k.endswith("_write") else v)
                               for k, v in entry.items()
                               if not k.startswith("expect_") and k not in ("classes", "mode_notes")}
                              | {"classes": dict(entry["classes"])})
    for target in targets.values():
        report["files"].append({"period": target.period, "file": target.title,
                                "cells_before": target.cells,
                                "cells_planned": target.cells + target.new_cells})
    report["sheets"] = row_counts(targets, planned)
    if problems or not apply:
        return report
    try:
        report["write_requests"] = write(clients, targets, planned)
        report["written"] = {"observations": sum(len(e["obs_write"]) for e in planned),
                             "store_runs": sum(len(e["runs_write"]) for e in planned)}
    except Exception as exc:  # a lost response or an outage: the read-back tells what landed
        report["problems"].append(f"書き込みが途中で止まりました：{type(exc).__name__}: {exc}。"
                                  "再実行すると不足分だけを追記します")
    report["verify"] = verify(clients, targets, planned)
    report["sheets"] = row_counts(targets, planned)
    if not all(item["ok"] for item in report["sheets"]):
        report["verify"]["ok"] = False
        report["verify"]["row_counts"] = False
    for item, target in zip(report["files"], targets.values()):
        item["cells_after"] = getattr(target, "cells_after", None)
    return report


def summary(report: dict) -> str:
    title = {"history-import": "価格履歴の取込", "history-import-dry-run": "価格履歴の取込（確認のみ・書き込みなし）"}
    lines = [f"## {title[report['mode']]}", ""]
    if report["problems"]:
        lines += ["**停止・要確認**：", *[f"- {p}" for p in report["problems"]], ""]
    lines += ["| 実行ID | 試行 | 月 | 元データ | 観測 計 | 登録済み | 追記 | 実行記録 追記 | 除外 |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in report["runs"]:
        lines.append(f"| {r['run_id']} | {r['attempt']} | {r['month']} | {r['how']} | {r['observations']} | "
                     f"{r['obs_present']} | {r['obs_write']} | {r['runs_write']} | "
                     f"{'; '.join(r['skipped_stores'])} |")
    total = sum(r["obs_write"] for r in report["runs"])
    lines += ["", f"追記する観測行：{total}行（1回{BULK_CHUNK}行ずつ、約{-(-total // BULK_CHUNK)}回）"]
    classes = report.get("classes") or {}
    lines.append("区分（実行記録の実行モードで判別）：" + "、".join(
        f"{c} {classes.get(c, 0)}行" for c in history.CLASSES if classes.get(c) or c != history.CLASS_UNKNOWN))
    if report.get("sheets"):
        lines += ["", "| シート | 取込前の行数 | 追記 | 取込後の予定 | 取込後（読み戻し） |",
                  "| --- | --- | --- | --- | --- |"]
        for item in report["sheets"]:
            after = "—" if item["after"] is None else f"{item['after']}{'' if item['ok'] else ' **不一致**'}"
            lines.append(f"| {item['sheet']} | {item['before']} | {item['added']} | {item['expected']} | {after} |")
        if report["mode"] == "history-import":
            lines.append("（取込前の控え：実行前に Google ドライブで履歴ファイルのコピーを作っておくこと。"
                         "このジョブは履歴の内容を成果物に保存しない）")
    for note in report.get("notes", []):
        lines.append(f"- 注意：{note}")
    for f in report["files"]:
        lines.append(f"- {f['file']}：{f['cells_before']:,}セル → 予定 {f['cells_planned']:,}セル"
                     f"（上限{history.CELL_LIMIT:,}の{f['cells_planned'] / history.CELL_LIMIT:.0%}）"
                     + (f"、取込後 {f['cells_after']:,}セル" if f.get("cells_after") else ""))
    for s in report.get("skipped_sources", []):
        lines.append(f"- 使わなかったデータ：{s.get('source')} {s.get('store', '')} {s['reason']}")
    check = report.get("verify")
    if check is not None:
        lines.append("")
        lines.append("**読み戻し確認：一致**（計画した行がすべて1回ずつ、内容も一致）" if check["ok"] else
                     f"**読み戻し確認：不一致** 欠損 {check['missing']}、重複 {check['duplicated']}、"
                     f"内容違い {check['different']}（例：{_short(check['examples'])}）")
    return "\n".join(lines) + "\n"


STAGING_HOW = "ローカル取得（履歴取込用ファイル）"


def load_staging(sheet_id: str, *, config: str, official_id: str, client_for) -> tuple[list[Unit], list[str]]:
    """Units from the operator's staging spreadsheet (history_staging); never
    the official or a history file.  Problems instead of rows on any doubt."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", sheet_id or ""):
        return [], ["履歴取込用ファイルのIDの形式が違います"]
    try:
        reserved = set(history.destinations(config, official_id=official_id).values())
    except history.HistoryError:
        reserved = set()
    if sheet_id == official_id or sheet_id in reserved:
        return [], ["履歴取込用ファイルに正式スプレッドシート・履歴ファイルは指定できません"]
    try:
        observations, runs = history_staging.read(client_for(sheet_id))
        return [Unit("履歴取込用ファイル", STAGING_HOW, o, r)
                for o, r in history_staging.by_run(observations, runs)], []
    except Exception as exc:  # not shared, altered, incomplete
        return [], [f"履歴取込用ファイルを読めません：{type(exc).__name__}: {exc}"]


def source_problems(expected: str, units: list[Unit], skipped: list[dict]) -> list[str]:
    """Every requested run must have given rows; nothing may be skipped silently.

    A download that failed can leave an empty folder named after the run, so
    the check is on the rows that were loaded, not on the folders."""
    problems = []
    loaded = {part for unit in units for part in Path(unit.origin).parts} | {
        unit.run_id for unit in units}
    wanted = expected.replace(",", " ").split()
    for run_id in wanted:
        if run_id not in loaded:
            problems.append(f"実行{run_id}: 成果物 collected-data から行を読めませんでした"
                            "（期限切れ・IDの誤り・形式の違い）")
    for item in skipped:
        problems.append(f"読めないデータ：{item.get('source')} {item.get('store', '')} {item['reason']}")
    if not wanted and not units:
        problems.append("取り込む実行IDが指定されていません")
    return problems


def main() -> int:
    from .sheets import SheetsClient

    parser = argparse.ArgumentParser(description="Import earlier runs into the price history")
    parser.add_argument("sources", type=Path, nargs="*",
                        help="collected-data folders (named by run ID), zips or history/ folders")
    parser.add_argument("--apply", action="store_true", help="write (default: plan only)")
    parser.add_argument("--expect-runs", default="",
                        help="run IDs that were requested: one without a source stops the import")
    parser.add_argument("--failed-runs", default="",
                        help="run IDs (from the requested ones) whose publish stopped: 実行モード publish-failed")
    parser.add_argument("--staging-sheet", default="",
                        help="ID of a staging spreadsheet of local- rows (history_staging)")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    token = os.environ["ACCESS_TOKEN"]
    with tempfile.TemporaryDirectory() as scratch:
        units, skipped = load_sources(sorted(args.sources), Path(scratch))
        staged, problems = [], []
        if args.staging_sheet.strip():
            staged, problems = load_staging(
                args.staging_sheet.strip(), config=os.environ.get("HISTORY_SPREADSHEETS", ""),
                official_id=os.environ["SPREADSHEET_ID"].strip(),
                client_for=lambda sheet_id: SheetsClient(sheet_id, token))
            if not staged and not problems:
                problems.append("履歴取込用ファイルに行がありません")
        problems = source_problems(args.expect_runs, units + staged, skipped) + problems
        units += staged
        report = run_import(units, config=os.environ.get("HISTORY_SPREADSHEETS", ""),
                            official_id=os.environ["SPREADSHEET_ID"].strip(),
                            client_for=lambda sheet_id: SheetsClient(sheet_id, token),
                            apply=args.apply, problems=problems,
                            failed_runs=set(args.failed_runs.replace(",", " ").split()))
    report["skipped_sources"] = skipped
    text = summary(report)
    print(text)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                               encoding="utf-8")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    for problem in report["problems"]:
        print(f"::error title=価格履歴の取込::{problem}")
    failed = report["problems"] or (report["verify"] is not None and not report["verify"]["ok"])
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
