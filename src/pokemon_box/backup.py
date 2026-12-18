"""Verified backup of the three operational sheets before a layout change.

A backup holds, per sheet: cell values (unformatted), formulas, grid size,
frozen rows/columns, hidden columns and rows, column widths, conditional
formats, data validation (入力規則), merges and protected ranges.  Store
settings, product IDs, headings and the run log are cell values and are
therefore included.  No credential, token or spreadsheet ID is stored, and
the editor e-mail addresses of protected ranges are replaced by counts.

Sheet-owned cells (``private_area``: the 当店買取 columns of the comparison
sheets and the 当店買取設定 area of 設定・ログ) are never stored: only their
column positions, the own-column heading text and the marker cell are kept,
so restore can leave them in place.  Format 2 marks such redacted backups;
a format-1 file is redacted when it is loaded.

``save_backup`` writes the file, reads it back and checks a SHA-256 digest
and the content; any failure raises, and callers must not migrate then.
"""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .memory_sheets import SHEETS
from .private_area import PRIVATE_MARKER, redact_sheet
from .settings_layout import assemble, backup_ranges
from .sheet_schema import LOG_SHEET, column_letter

FORMAT_VERSION = 2
READABLE_FORMATS = (1, 2)  # 1: before the private area (redacted on load)


class BackupError(RuntimeError):
    """The backup could not be created or verified; do not change the sheet."""


def _digest(body: dict) -> str:
    text = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _protected(item: dict) -> dict:
    item = dict(item)
    if "editors" not in item and "editor_counts" in item:
        return item  # already normalised (an in-memory copy of a backup)
    editors = item.pop("editors", None) or {}
    item["editor_counts"] = {k: len(v) for k, v in editors.items() if isinstance(v, list)}
    return item


def _normalize_sheet(sheet: dict, values: list, formulas: list, managed=None) -> dict:
    props = sheet["properties"]
    data = (sheet.get("data") or [{}])[0]
    columns = data.get("columnMetadata", [])
    rows = data.get("rowMetadata", [])
    validation = {}
    for r, row in enumerate(data.get("rowData", [])):
        for c, cell in enumerate(row.get("values", [])):
            if cell.get("dataValidation"):
                validation[f"{r},{c}"] = cell["dataValidation"]
    formula_cells = {f"{r},{c}": value for r, row in enumerate(formulas)
                     for c, value in enumerate(row)
                     if isinstance(value, str) and value.startswith("=")}
    grid = props["gridProperties"]
    extra = {"managed_ranges": [list(r) for r in managed]} if managed is not None else {}
    return redact_sheet(props["title"], {**extra,
        "sheet_id": props["sheetId"],
        "row_count": grid["rowCount"], "column_count": grid["columnCount"],
        "frozen_rows": grid.get("frozenRowCount", 0),
        "frozen_columns": grid.get("frozenColumnCount", 0),
        "hidden_columns": [i for i, m in enumerate(columns) if m.get("hiddenByUser")],
        "hidden_rows": [i for i, m in enumerate(rows) if m.get("hiddenByUser")],
        "column_widths": [m.get("pixelSize") for m in columns],
        "conditional_formats": sheet.get("conditionalFormats", []),
        "data_validation": validation,
        "merges": sheet.get("merges", []),
        "protected_ranges": [_protected(p) for p in sheet.get("protectedRanges", [])],
        "values": values,
        "formulas": formula_cells,
    })


def run_source() -> dict:
    """Which workflow run and commit made a backup (no secrets)."""
    import os
    return {key: os.environ[env] for key, env in (
        ("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT"),
        ("trigger", "GITHUB_EVENT_NAME"), ("commit", "GITHUB_SHA"), ("ref", "GITHUB_REF_NAME"))
        if os.environ.get(env)}


def backup_sheet_names(client) -> list[str]:
    """The three operational sheets plus every added comparison sheet present
    (ポケカセット価格比較, ワンピBOX価格比較): up to all five sheets."""
    from .sheet_schema import CATEGORY_SPECS
    titles = {s["properties"]["title"] for s in client.metadata()["sheets"]}
    return list(SHEETS) + [spec.sheet for spec in CATEGORY_SPECS if spec.sheet in titles]


def target_fingerprint(client) -> str:
    """A short hash of the spreadsheet ID (the ID itself never goes into the
    public artifact), so a backup of a temporary verification copy can never
    be restored onto the official sheet, or the other way round."""
    sid = getattr(client, "spreadsheet_id", "") or ""
    if not sid:
        return ""
    return hashlib.sha256(f"pokemon-box:{sid}".encode("utf-8")).hexdigest()[:16]


def _batch(client, ranges: list[str], render: str) -> list:
    """One values:batchGet (a client without it: one read per range)."""
    if hasattr(client, "batch_get_values"):
        found = client.batch_get_values(ranges, render)
        if len(found) != len(ranges):
            raise BackupError(f"batch read returned {len(found)} of {len(ranges)} ranges")
        return found
    return [client.get_values(r, render) for r in ranges]


def create_backup(client, *, now: datetime | None = None, source: dict | None = None,
                  names: list[str] | None = None) -> dict:
    """Read everything needed to restore the sheets (read-only): the three
    operational sheets and the added comparison sheets that exist.

    ``names``: the sheets, when the caller has just listed them (a restore
    re-reading the sheets it is restoring); a missing one fails the backup."""
    try:
        names = list(names) if names is not None else backup_sheet_names(client)
        structure = client.get_structure(names)
        sheets = {s["properties"]["title"]: s for s in structure["sheets"]}
        missing = set(names) - set(sheets)
        if missing:
            raise BackupError(f"sheets missing from backup: {sorted(missing)}")
        body = {"format": FORMAT_VERSION,
                "created_at": (now or datetime.now(timezone.utc)).isoformat(),
                "title": structure.get("properties", {}).get("title", ""),
                "source": source or {},
                "sheets": {}}
        if target_fingerprint(client):
            body["target"] = target_fingerprint(client)
        # Every sheet's values in one values:batchGet and its formulas in a
        # second one (two requests for all sheets instead of two per sheet).
        plan = {}
        for name in names:
            grid = sheets[name]["properties"]["gridProperties"]
            located = (backup_ranges(client, grid["rowCount"], grid["columnCount"])
                       if name == LOG_SHEET else None)
            plan[name] = (located, located.ranges(grid["rowCount"]) if located is not None else
                          [f"'{name}'!A1:{column_letter(grid['columnCount'] - 1)}{grid['rowCount']}"])
        ranges = [r for _, rs in plan.values() for r in rs]
        all_values = _batch(client, ranges, "UNFORMATTED_VALUE")
        all_formulas = _batch(client, ranges, "FORMULA")
        at = 0
        for name in names:
            located, rs = plan[name]
            values, formulas = all_values[at:at + len(rs)], all_formulas[at:at + len(rs)]
            at += len(rs)
            grid = sheets[name]["properties"]["gridProperties"]
            if located is not None:
                # New 設定・ログ layout: only GitHub's blocks are read and kept
                # (store table, 店舗表示順, details, row-1 settings, run log).
                values = assemble(located, values, grid["rowCount"])
                values[0] = (list(values[0]) or [""])
                values[0][0] = PRIVATE_MARKER  # A1 (checked by the locator): the marker only
                formulas = assemble(located, formulas, grid["rowCount"])
                if not any(v not in ("", None) for v in values[0]):
                    raise BackupError(f"{name} has no heading row")
                body["sheets"][name] = _normalize_sheet(sheets[name], values, formulas,
                                                        located.managed())
                continue
            values, formulas = values[0], formulas[0]
            if not values or not values[0]:
                raise BackupError(f"{name} has no heading row")
            body["sheets"][name] = _normalize_sheet(sheets[name], values, formulas)
    except BackupError:
        raise
    except Exception as exc:  # any read failure means no backup
        raise BackupError(f"backup read failed: {type(exc).__name__}: {exc}") from exc
    return {"sha256": _digest(body), "backup": body}


def verify_backup(document: dict) -> dict:
    """Check digest and minimum content; return the backup body."""
    if not isinstance(document, dict) or "backup" not in document:
        raise BackupError("not a backup document")
    body = document["backup"]
    if _digest(body) != document.get("sha256"):
        raise BackupError("backup digest mismatch (file changed or truncated)")
    if body.get("format") not in READABLE_FORMATS:
        raise BackupError("unsupported backup format")
    if any("private_columns" not in sheet for sheet in body.get("sheets", {}).values()):
        # A format-1 file: drop any sheet-owned cells before anyone uses it.
        body = {**body, "sheets": {name: redact_sheet(name, sheet)
                                   for name, sheet in body["sheets"].items()}}
    for name in SHEETS:
        sheet = body["sheets"].get(name)
        if not sheet or not sheet["values"] or not sheet["values"][0]:
            raise BackupError(f"backup lacks {name}")
    return body


def save_backup(document: dict, path: Path) -> Path:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        reread = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"backup write failed: {type(exc).__name__}: {exc}") from exc
    if reread != document:
        raise BackupError("backup file differs after writing")
    verify_backup(reread)
    return path


def load_backup(path: Path) -> dict:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"backup unreadable: {type(exc).__name__}: {exc}") from exc
    return verify_backup(document)
