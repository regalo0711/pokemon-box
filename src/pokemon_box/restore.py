"""Put the backed-up sheets (three, or five with the category sheets) back to a verified backup (e.g. after a failed migration).

``plan_restore`` is read-only.  It maps the current sheets onto the backup
(columns and rows that the migration inserted are recognised by position and
heading), then lists every difference in two groups:

* ``migration`` – headings and store rows written by the migration itself;
  removing them is the purpose of the restore.
* ``changes`` – everything else that differs from the backup: prices published
  after the backup, edits made by people, new master rows, new run-log lines.

``restore`` refuses while ``changes`` is non-empty unless the caller passes
``discard_changes=True`` after reviewing them, so edits made after the
migration are never removed silently.  Before writing it saves a backup of the
current state (when given a directory), then deletes the inserted columns and
rows, rewrites values and formulas, conditional formats, hidden columns,
frozen panes and data validation from the backup, and reads everything back
to confirm the result equals the backup.

Sheet-owned cells (``private_area``: 当店買取 columns, the 当店買取設定 area
of 設定・ログ) are outside the restore: they are never listed, compared,
written, cleared or deleted, whether the backup is format 1 or 2.

A comparison column whose heading is blank (e.g. the 当店買取 formula in B1
was deleted) is not recognised as sheet-owned, and its values are never in a
backup.  ``plan_restore`` therefore reports how many of its cells are filled
(``blank_heading_values``, counts only), and ``restore`` refuses while any are
filled unless ``discard_changes`` is passed.
"""
from dataclasses import dataclass, field
from pathlib import Path

from .backup import BackupError, create_backup, save_backup, verify_backup
from .memory_sheets import SHEETS
from .migration import DEFAULT_THRESHOLD
from .private_area import blank_heading_columns
from .sheet_schema import (COMPARISON_HEADERS, LOG_HEADERS, LOG_SHEET, SORT_SETTING_HEADER,
                           SPECS, column_letter)
from .shops import SHOPS

STORE_ORDER_HEADING = "店舗表示順"
# Headings migrate-v3 appends (7日前価格).  A layout-v2 backup restored onto a
# v3 sheet: these columns are not in the backup, so they are deleted (the
# sheet goes back to v2; run migrate-v3 again afterwards).  Their headings
# count as migration output, their values (written by later publishes) as
# changes, so the restore refuses until discard_changes is given, as after
# any publish made since the backup.
SEVEN_DAY_HEADINGS = {h for spec in SPECS for h in spec.seven_day_columns.values()}
MIGRATION_SETTINGS_HEADINGS = ("件数急減警告", "エラー詳細", STORE_ORDER_HEADING)


class RestoreError(RuntimeError):
    """The current sheet cannot be mapped onto the backup safely."""


def _blank(value) -> bool:
    return value in ("", None)


def _cell(rows, r, c):
    return rows[r][c] if r < len(rows) and c < len(rows[r]) else ""


def _align(current: list, original: list) -> list[int]:
    """Indices of ``current`` that hold ``original`` in order; others were inserted.

    A heading the backup had blank may since hold 店舗表示順 (written into the
    free column K, not inserted)."""
    kept, j = [], 0
    for i, value in enumerate(current):
        if j < len(original) and (str(value) == str(original[j]) or (
                _blank(original[j]) and str(value) == STORE_ORDER_HEADING)):
            kept.append(i)
            j += 1
    if j != len(original):
        # No column inserted: headings typed since into cells the backup had
        # blank (e.g. the 新商品検知 settings in row 1) keep their position.
        if len(current) == len(original) and all(
                _blank(o) or str(o) == str(v) for o, v in zip(original, current)):
            return list(range(len(current)))
        raise RestoreError("current headings cannot be mapped onto the backup")
    return kept


def _log_header(rows) -> int | None:
    hits = [n for n, row in enumerate(rows) if [str(v) for v in row[:6]] == LOG_HEADERS]
    if len(hits) > 1:
        raise RestoreError("run log heading appears more than once")
    return hits[0] if hits else None


def _store_row_written_by_migration(row: list) -> bool:
    """True for a settings row exactly as ``migration.migrate`` writes it."""
    values = [("" if _blank(v) else str(v)) for v in row[:10]]
    values += [""] * (10 - len(values))
    # The same row after 件数急減警告/エラー詳細 were removed again (old layout).
    legacy = values[:7] + ["", ""] + values[7:8]
    return _matches_migration_row(values) or _matches_migration_row(legacy)


def _matches_migration_row(values: list[str]) -> bool:
    labels = {shop.label: shop for shop in SHOPS}
    shop = labels.get(values[0])
    if shop is None or any(values[n] for n in (2, 3, 4, 7, 8)):
        return False
    try:
        threshold = float(values[6])
    except ValueError:
        return False
    return (values[1] in ("ON", "OFF") and values[5] == "未取得"
            and threshold == DEFAULT_THRESHOLD
            and values[9] in (shop.settings_note, *shop.legacy_notes))


@dataclass
class SheetPlan:
    name: str
    kept_columns: list[int]
    kept_rows: list[int]
    delete_columns: list[int]
    delete_rows: list[int]
    migration: list[dict] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)


_SETTING_VALUE = "\x00設定値"


def _setting_values_masked(row: list) -> list:
    """設定・ログ row 1 with the value right of each setting heading (表示順 /
    新商品検知 / 商品マスタ自動登録 / 自動登録の承認) replaced by one marker:
    those cells are settings the staff change, not headings, so they never
    decide the column mapping (audit M9).  A changed value is still listed as
    a change of the cell."""
    from .official_check import APPROVAL_HEADER, DETECT_HEADER, REGISTER_HEADER
    headings = (SORT_SETTING_HEADER, DETECT_HEADER, REGISTER_HEADER, APPROVAL_HEADER)
    out = list(row)
    for i, value in enumerate(row[:-1]):
        if str(value) in headings:
            out[i + 1] = _SETTING_VALUE
    return out


def _managed(sheet: dict):
    ranges = sheet.get("managed_ranges")
    return None if ranges is None else [list(r) for r in ranges]


def _diff_managed(name: str, current: dict, backup: dict) -> SheetPlan:
    """New 設定・ログ layout: only the GitHub blocks are compared.  Rows and
    columns are never inserted or deleted there (the private settings and
    their formulas share the rows and columns), so the blocks must be where
    they were at backup time; otherwise the restore is refused."""
    if _managed(current) != _managed(backup):
        raise RestoreError(f"{name}: the GitHub blocks (store table, details, run log) moved "
                           "or the layout changed since the backup; restore refused")
    if current["column_count"] != backup["column_count"]:
        raise RestoreError(f"{name}: column count changed since the backup; restore refused")
    original, rows = backup["values"], current["values"]
    kept_rows = list(range(max(len(rows), len(original))))
    plan = SheetPlan(name, list(range(current["column_count"])), kept_rows, [], [])
    header = [_cell(original, 0, c) for c in range(backup["column_count"])]
    for r in kept_rows:
        for c in range(max(len(_row(rows, r)), len(_row(original, r)))):
            before, after = _cell(original, r, c), _cell(rows, r, c)
            if _blank(before) and _blank(after) or before == after:
                continue
            plan.changes.append({"sheet": name, "cell": f"{column_letter(c)}{r + 1}",
                                 "heading": str(header[c] if c < len(header) else ""),
                                 "backup": before, "current": after})
    return plan


def _check_managed_backup(name: str, sheet: dict) -> None:
    """New 設定・ログ layout: refuse a backup holding anything outside the
    GitHub blocks (values, formulas, input rules, conditional formats), so a
    restore can never write into the operator's private settings."""
    from .private_area import _managed_problems
    from .settings_layout import NEW_LAYOUT_PRIVATE, rects_overlap
    managed = [tuple(r) for r in _managed(sheet)]
    problems = _managed_problems(name, sheet)
    if any(rects_overlap(m, p) for m in managed for p in NEW_LAYOUT_PRIVATE):
        problems.append("managed block over the private settings")
    if problems:
        raise RestoreError(f"{name}: the backup holds cells outside GitHub's blocks; "
                           f"restore refused ({problems[:3]})")


def _row(rows, r):
    return rows[r] if r < len(rows) else []


def _diff(name: str, current: dict, backup: dict) -> SheetPlan:
    if _managed(current) is not None or _managed(backup) is not None:
        return _diff_managed(name, current, backup)
    original, rows = backup["values"], current["values"]
    header = [_cell(original, 0, c) for c in range(backup["column_count"])]
    current_header = [_cell(rows, 0, c) for c in range(current["column_count"])]
    if name == LOG_SHEET:
        # Columns of 設定・ログ are only ever inserted (migration, K): always
        # map by insertion, whether or not row 1 has blank cells.
        kept_cols = _align(_setting_values_masked(current_header),
                           _setting_values_masked(header))
    elif all(not _blank(h) for h in header) and len(set(map(str, header))) == len(header):
        # Unique headings (BOX価格比較, 商品マスタ): columns may also have moved.
        positions = {}
        for c, h in enumerate(current_header):
            positions.setdefault(str(h), []).append(c)
        if any(len(positions.get(str(h), [])) != 1 for h in header):
            raise RestoreError(f"{name}: backed-up headings missing or duplicated")
        kept_cols = [positions[str(h)][0] for h in header]
    else:
        kept_cols = _align(current_header, header)  # insertions only
    private_now = set(current.get("private_columns", []))
    private_then = set(backup.get("private_columns", []))
    delete_cols = [c for c in range(current["column_count"])
                   if c not in kept_cols and c not in private_now]

    delete_rows: list[int] = []
    if name == LOG_SHEET:
        before, now = _log_header(original), _log_header(rows)
        if before is None or now is None:
            raise RestoreError("run log heading missing")
        if now < before:
            raise RestoreError("run log moved up; cannot map rows")
        delete_rows = list(range(before, now))  # migration inserts right above the log
        if delete_rows and private_now:
            # Whole-row deletes would also cut rows out of the private
            # 当店買取設定 area (V1 and right), which restore cannot show or
            # put back (review finding 3).  Stop; the rows must be handled by hand.
            raise RestoreError(
                f"{name}: rows were inserted above the run log after the backup "
                "and the sheet has a private 当店買取設定 area; deleting whole rows "
                "would also shift that area, so the restore is refused")
    kept_rows = [r for r in range(max(len(rows), len(original) + len(delete_rows)))
                 if r not in delete_rows]
    plan = SheetPlan(name, kept_cols, kept_rows, delete_cols, delete_rows)
    is_store_row = {r for r in range(len(rows))
                    if name == LOG_SHEET and _store_row_written_by_migration(rows[r])}

    def record(group, r, c, before, after, heading):
        group.append({"sheet": name, "cell": f"{column_letter(c)}{r + 1}",
                      "heading": str(heading), "backup": before, "current": after})

    for r in range(len(rows)):
        for c in range(len(rows[r])):
            value = rows[r][c]
            if c in private_now:
                continue
            if _blank(value) or (r not in delete_rows and c not in delete_cols):
                continue
            # Cell in an inserted row or column: only migration output is expected.
            expected = (r in is_store_row) or (r == 0 and (
                value in COMPARISON_HEADERS or value in MIGRATION_SETTINGS_HEADINGS
                or value in SEVEN_DAY_HEADINGS))
            record(plan.migration if expected else plan.changes, r, c, "", value,
                   _cell(rows, 0, c))
    for i, r in enumerate(kept_rows):
        for j, c in enumerate(kept_cols):
            if c in private_now or j in private_then:
                continue
            before, after = _cell(original, i, j), _cell(rows, r, c)
            if _blank(before) and _blank(after) or before == after:
                continue
            setting = (name == LOG_SHEET and str(_cell(rows, 0, c)) == STORE_ORDER_HEADING
                       and r not in delete_rows)
            group = (plan.migration if _blank(before) and (r in is_store_row or setting)
                     else plan.changes)
            record(group, r, c, before, after, header[j])
    return plan


def plan_restore(client, document: dict) -> dict:
    """Read-only: verify the backup and list what a restore would change."""
    return _plan(client, document)[0]


def _plan(client, document: dict) -> tuple[dict, dict]:
    """``plan_restore`` and the current state it read (a backup document,
    never part of the printed plan)."""
    backup = verify_backup(document)
    current_document = create_backup(client)
    current = current_document["backup"]
    if backup.get("target") and current.get("target") and backup["target"] != current["target"]:
        raise RestoreError("the backup was taken from a different spreadsheet "
                           "(e.g. a temporary verification copy); not restored")
    if current.get("title") != backup.get("title"):
        raise RestoreError("backup belongs to a different spreadsheet title")
    plans = {}
    missing = [name for name in backup["sheets"] if name not in current["sheets"]]
    if missing:
        raise RestoreError(f"sheets in the backup are missing now: {missing}")
    for name in backup["sheets"]:
        if current["sheets"][name]["sheet_id"] != backup["sheets"][name]["sheet_id"]:
            raise RestoreError(f"{name} is a different tab than in the backup")
        plans[name] = _diff(name, current["sheets"][name], backup["sheets"][name])
    return ({
        "blank_heading_values": _blank_heading_values(client, current, plans),
        "backup_created_at": backup["created_at"],
        "backup_source": backup.get("source", {}),
        "delete_columns": {n: [column_letter(c) for c in p.delete_columns] for n, p in plans.items()},
        "delete_rows": {n: [r + 1 for r in p.delete_rows] for n, p in plans.items()},
        "migration_cells": sum(len(p.migration) for p in plans.values()),
        "changes": [item for p in plans.values() for item in p.changes],
        # Sheets created after the backup (e.g. category sheets added later)
        # are left as they are; removing a sheet is never automatic.
        "sheets_added_after_backup": [n for n in current["sheets"] if n not in backup["sheets"]],
        "_plans": plans,
    }, current_document)


def _blank_heading_values(client, current: dict, plans: dict) -> list[dict]:
    """Comparison columns whose row-1 heading is blank now (e.g. a deleted
    当店買取 formula in B1) but that hold values below it.

    Backups never store those values (they may be own prices), so a restore
    would overwrite or delete them with no way back.  Only the number of
    filled cells is returned — never a value."""
    out = []
    for name, sheet in current["sheets"].items():
        header = sheet["values"][0] if sheet.get("values") else []
        columns = blank_heading_columns(name, header, sheet["column_count"])
        if not columns or sheet["row_count"] < 2:
            continue
        for c in columns:
            letter = column_letter(c)
            rows = client.get_values(f"'{name}'!{letter}2:{letter}{sheet['row_count']}") or []
            filled = sum(1 for row in rows if row and not _blank(row[0]))
            if filled:
                deleted = name in plans and c in plans[name].delete_columns
                out.append({"sheet": name, "column": letter, "filled_cells": filled,
                            "action": "列ごと削除" if deleted else "空欄で上書き"})
    return out


def _runs(indices: list[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    for i in sorted(indices):
        if runs and runs[-1][1] == i:
            runs[-1] = (runs[-1][0], i + 1)
        else:
            runs.append((i, i + 1))
    return runs


def restore(client, document: dict, *, discard_changes: bool = False,
            pre_restore_dir: Path | None = None) -> dict:
    # The state read by the plan is saved as the pre-restore backup below:
    # nothing is written in between (no second read of every sheet).
    steps, current_document = _plan(client, document)
    backup = verify_backup(document)
    for name, sheet in backup["sheets"].items():
        if _managed(sheet) is not None:
            _check_managed_backup(name, sheet)
    if steps["changes"] and not discard_changes:
        raise RestoreError(f"{len(steps['changes'])} cells changed after the backup; "
                           "review them (restore-dry-run) and pass discard_changes")
    lost = sum(item["filled_cells"] for item in steps["blank_heading_values"])
    if lost and not discard_changes:
        # Also when nothing else changed: these values are in no backup.
        raise RestoreError(f"{lost} filled cells under a blank heading would be lost "
                           "(not in any backup; e.g. own prices after B1 was cleared); "
                           "put the heading/formula back or copy them away, review "
                           "restore-dry-run, and pass discard_changes")
    if pre_restore_dir is not None:
        try:
            # Read by plan_restore above; nothing has been written since.
            save_backup(current_document, Path(pre_restore_dir) / "pre-restore.json")
        except BackupError as exc:
            raise RestoreError(f"could not save the current state first: {exc}") from exc
    meta = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}

    # 1. Structure: remove inserted rows/columns (right/bottom first).
    for name in backup["sheets"]:
        plan = steps["_plans"][name]
        sid = meta[name]["sheetId"]
        requests = []
        for dimension, indices in (("ROWS", plan.delete_rows), ("COLUMNS", plan.delete_columns)):
            for start, end in reversed(_runs(indices)):
                requests.append({"deleteDimension": {"range": {
                    "sheetId": sid, "dimension": dimension, "startIndex": start, "endIndex": end}}})
        if requests:
            client.batch_update(requests)

    # 1b. Columns moved by the migration go back to the backed-up order.
    # One metadata read and one batch read of every candidate's row 1: a
    # column move changes neither the grid size nor another sheet's headings.
    meta = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    reorder = []
    for name in backup["sheets"]:
        header = [str(h) for h in backup["sheets"][name]["values"][0]]
        if (name == LOG_SHEET or len(header) != backup["sheets"][name]["column_count"]
                or len(set(header)) != len(header) or any(not h for h in header)):
            continue  # only sheets with every column named (not 設定・ログ) are reordered
        reorder.append((name, header))
    heads = (client.batch_get_values([
        f"'{name}'!A1:{column_letter(meta[name]['gridProperties']['columnCount'] - 1)}1"
        for name, _ in reorder]) if reorder else [])
    for (name, header), head in zip(reorder, heads):
        sid = backup["sheets"][name]["sheet_id"]
        current = [str(h) for h in (head or [[]])[0]]
        current += [""] * (len(header) - len(current))
        moves = []
        for i, heading in enumerate(header):
            j = current.index(heading)
            if j != i:
                moves.append({"moveDimension": {"source": {
                    "sheetId": sid, "dimension": "COLUMNS", "startIndex": j, "endIndex": j + 1},
                    "destinationIndex": i}})
                current.insert(i, current.pop(j))
        if moves:
            client.batch_update(moves)

    # Sheet-owned columns as they sit now (after the structural steps).
    names = list(backup["sheets"])
    placed = create_backup(client, names=names)["backup"]["sheets"]
    private = {name: set(placed[name].get("private_columns", []))
               | set(backup["sheets"][name].get("private_columns", []))
               for name in backup["sheets"]}
    for name in backup["sheets"]:
        sheet = backup["sheets"][name]
        sid = meta[name]["sheetId"]
        grid = meta[name]["gridProperties"]
        # Own columns added right of the backed-up grid stay; they are not "larger".
        extra = sum(1 for c in private[name] if c >= sheet["column_count"])
        requests = []
        if grid["rowCount"] < sheet["row_count"]:
            requests.append({"appendDimension": {"sheetId": sid, "dimension": "ROWS",
                                                 "length": sheet["row_count"] - grid["rowCount"]}})
        if grid["columnCount"] < sheet["column_count"]:
            requests.append({"appendDimension": {"sheetId": sid, "dimension": "COLUMNS",
                                                 "length": sheet["column_count"] - grid["columnCount"]}})
        if requests:
            client.batch_update(requests)
        if (grid["rowCount"] > sheet["row_count"]
                or grid["columnCount"] - extra > sheet["column_count"]):
            raise RestoreError(f"{name} is larger than the backup after removing inserted cells")

    # 2. Values (RAW) over the whole backed-up grid, then formulas.
    data, formulas = [], []
    for name in backup["sheets"]:
        sheet = backup["sheets"][name]
        last = column_letter(sheet["column_count"] - 1)
        rows = [[_cell(sheet["values"], r, c) for c in range(sheet["column_count"])]
                for r in range(sheet["row_count"])]
        for key in sheet["formulas"]:
            r, c = map(int, key.split(","))
            rows[r][c] = ""
        skip = private[name]
        if _managed(sheet) is not None:
            # Only the GitHub blocks are written; nothing else of the sheet.
            for r0, c0, r1, c1 in _managed(sheet):
                end = sheet["row_count"] if r1 is None else r1
                data.append({"range": f"'{name}'!{column_letter(c0)}{r0 + 1}:"
                                      f"{column_letter(c1 - 1)}{end}",
                             "values": [row[c0:c1] for row in rows[r0:end]]})
            skip = None
        elif not skip:
            data.append({"range": f"'{name}'!A1:{last}{sheet['row_count']}", "values": rows})
        for start, end in (_runs([c for c in range(sheet["column_count"]) if c not in skip])
                           if skip else []):
            data.append({"range": f"'{name}'!{column_letter(start)}1:"
                                  f"{column_letter(end - 1)}{sheet['row_count']}",
                         "values": [row[start:end] for row in rows]})
        for key, formula in sheet["formulas"].items():
            r, c = map(int, key.split(","))
            if skip and c in skip:
                continue
            formulas.append({"range": f"'{name}'!{column_letter(c)}{r + 1}", "values": [[formula]]})
    client.batch_update_values(data)
    if formulas:
        client.batch_update_values(formulas, input_option="USER_ENTERED")

    # 3. Formats, hidden columns/rows, frozen panes, data validation.
    current = create_backup(client, names=names)["backup"]
    requests = []
    for name in backup["sheets"]:
        sheet, now = backup["sheets"][name], current["sheets"][name]
        sid = sheet["sheet_id"]
        kept_rules = now.get("private_conditional_format_indices", [])
        managed_sheet = _managed(sheet) is not None
        if managed_sheet:
            # New 設定・ログ layout: the operator's rules keep their order and
            # place; only GitHub's own rules are replaced, after them.
            if now["conditional_formats"] != sheet["conditional_formats"]:
                total = len(now["conditional_formats"]) + len(kept_rules)
                for index in sorted(set(range(total)) - set(kept_rules), reverse=True):
                    requests.append({"deleteConditionalFormatRule": {"sheetId": sid, "index": index}})
                for index, rule in enumerate(sheet["conditional_formats"]):
                    requests.append({"addConditionalFormatRule": {
                        "index": len(kept_rules) + index, "rule": rule}})
        elif not kept_rules:
            for _ in now["conditional_formats"]:
                requests.append({"deleteConditionalFormatRule": {"sheetId": sid, "index": 0}})
        else:  # leave the rules on sheet-owned columns where they are
            total = len(now["conditional_formats"]) + len(kept_rules)
            for index in sorted(set(range(total)) - set(kept_rules), reverse=True):
                requests.append({"deleteConditionalFormatRule": {"sheetId": sid, "index": index}})
        if not managed_sheet:
            for index, rule in enumerate(sheet["conditional_formats"]):
                requests.append({"addConditionalFormatRule": {"index": index, "rule": rule}})
        for dimension, key, count in (() if _managed(sheet) is not None else (
                ("COLUMNS", "hidden_columns", sheet["column_count"]),
                ("ROWS", "hidden_rows", sheet["row_count"]))):
            # (new 設定・ログ layout: hidden rows/columns are the operator's)
            skip = private[name] if dimension == "COLUMNS" else set()
            if (sorted(c for c in now[key] if c not in skip)
                    == sorted(c for c in sheet[key] if c not in skip)):
                continue
            for start, end in _runs([i for i in range(count) if i not in skip]):
                requests.append({"updateDimensionProperties": {
                    "range": {"sheetId": sid, "dimension": dimension,
                              "startIndex": start, "endIndex": end},
                    "properties": {"hiddenByUser": False}, "fields": "hiddenByUser"}})
            for start, end in _runs([i for i in sheet[key] if i not in skip]):
                requests.append({"updateDimensionProperties": {
                    "range": {"sheetId": sid, "dimension": dimension, "startIndex": start, "endIndex": end},
                    "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})
        if not managed_sheet:  # (new 設定・ログ layout: frozen panes are the operator's)
            requests.append({"updateSheetProperties": {
                "properties": {"sheetId": sid, "gridProperties": {
                "frozenRowCount": sheet["frozen_rows"], "frozenColumnCount": sheet["frozen_columns"]}},
            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount"}})
        if now["data_validation"] != sheet["data_validation"]:
            for key in now["data_validation"]:
                r, c = map(int, key.split(","))
                requests.append({"setDataValidation": {"range": {
                    "sheetId": sid, "startRowIndex": r, "endRowIndex": r + 1,
                    "startColumnIndex": c, "endColumnIndex": c + 1}}})
            for key, rule in sheet["data_validation"].items():
                r, c = map(int, key.split(","))
                requests.append({"setDataValidation": {"range": {
                    "sheetId": sid, "startRowIndex": r, "endRowIndex": r + 1,
                    "startColumnIndex": c, "endColumnIndex": c + 1}, "rule": rule}})
    # The 最終更新 shown under 商品名 belongs to the replaced prices: show that
    # the sheet was restored instead (format and note only; A1's value stays).
    from datetime import datetime, timedelta, timezone
    from .sheet_schema import SPEC_BY_KEY
    restored = datetime.now(timezone(timedelta(hours=9))).strftime("%Y/%m/%d %H:%M")
    for spec in {s.sheet: s for s in SPEC_BY_KEY.values()}.values():
        if spec.sheet in meta and spec.sheet in backup["sheets"]:
            requests.append({"repeatCell": {
                "range": {"sheetId": meta[spec.sheet]["sheetId"], "startRowIndex": 0,
                          "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1},
                "cell": {"userEnteredFormat": {"numberFormat": {
                             "type": "TEXT", "pattern": f'@"\n復元：{restored}"'}},
                         "note": f"バックアップから復元：{restored}（日本時間）。"
                                 "価格はバックアップ時点のものです。次の正常な反映で最終更新に戻ります。"},
                "fields": "userEnteredFormat.numberFormat,note"}})
    client.batch_update(requests)

    # 4. Read back: everything restorable must equal the backup.
    after = create_backup(client, names=names)["backup"]
    mismatches = compare(backup, after)
    if mismatches:
        raise RestoreError(f"restore read-back differs from backup: {mismatches[:5]}")
    return {k: v for k, v in steps.items() if k != "_plans"} | {"verified": True}


def _trim(rows: list) -> list:
    out = [list(r) for r in rows]
    for row in out:
        while row and _blank(row[-1]):
            row.pop()
    while out and not out[-1]:
        out.pop()
    return out


def compare(expected: dict, actual: dict) -> list[str]:
    """Differences between two backups in everything restore puts back."""
    problems = []
    for name in expected["sheets"]:
        if name not in actual["sheets"]:
            problems.append(f"{name}: missing")
            continue
        e, a = expected["sheets"][name], actual["sheets"][name]
        private = set(e.get("private_columns", [])) | set(a.get("private_columns", []))
        # Own columns appended right of the expected grid are not a difference.
        extra = sum(1 for c in a.get("private_columns", [])
                    if c >= e["column_count"] and c not in e.get("private_columns", []))
        ev, av = _trim(e["values"]), _trim(a["values"])
        for rows in (ev, av):
            for row in rows:
                for c in private:
                    if c < len(row):
                        row[c] = ""
        for key in set(e["formulas"]):  # computed values may differ; formulas must not
            r, c = map(int, key.split(","))
            for rows in (ev, av):
                if r < len(rows) and c < len(rows[r]):
                    rows[r][c] = ""
        if _trim(ev) != _trim(av):
            problems.append(f"{name}: values")
        if e["column_count"] != a["column_count"] - extra:
            problems.append(f"{name}: column_count")
        managed = _managed(e) is not None or _managed(a) is not None
        if _managed(e) != _managed(a):
            problems.append(f"{name}: managed_ranges")
        if not managed and ([c for c in e["hidden_columns"] if c not in private]
                            != [c for c in a["hidden_columns"] if c not in private]):
            problems.append(f"{name}: hidden_columns")
        for key in ("formulas", "row_count", "frozen_rows", "frozen_columns",
                    "hidden_rows", "conditional_formats", "data_validation",
                    "merges", "protected_ranges"):
            if managed and key in ("hidden_rows", "frozen_rows", "frozen_columns"):
                continue
            if e[key] != a[key]:
                problems.append(f"{name}: {key}")
    return problems
