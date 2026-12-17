"""Cells that belong to the sheet, not to GitHub (stage 2, 当店買取).

* Comparison sheets: a column whose row-1 heading starts with 「当店買取」
  (its values are computed by a sheet formula from the shop's own rates).
* 設定・ログ: the row-1 cell 「当店買取設定」 marks the private area: that
  column and every column right of it, all rows.

GitHub never stores, prints, compares, writes, clears or deletes these
cells.  Backups keep only the heading text of an own column (row 1, value
only, never its formula) and the marker cell, so a restore can find and skip
the columns; every other value, formula, input rule and conditional format
inside them is dropped before anything is saved or compared.
"""
from .sheet_schema import LOG_SHEET, SPECS

OWN_PREFIX = "当店買取"
PRIVATE_MARKER = "当店買取設定"


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def private_columns(name: str, header: list, column_count: int = 0,
                    header_formulas: dict | None = None) -> list[int]:
    """Indices (0-based) of the sheet-owned columns of ``name``.

    ``header`` is row 1 as values; ``header_formulas`` maps a column index to
    the row-1 formula text, so an own column whose formula shows an error
    (#REF! etc.) instead of its heading is still recognised."""
    width = max(column_count, len(header))
    if name == LOG_SHEET:
        for c, value in enumerate(header):
            if _text(value) == PRIVATE_MARKER:
                return list(range(c, width))
        return []
    formulas = header_formulas or {}
    cols = {c for c in range(width)
            if _text(header[c] if c < len(header) else "").startswith(OWN_PREFIX)
            or f'"{OWN_PREFIX}' in _text(formulas.get(c, ""))}
    # Belt and braces: on a sheet recognised as layout v2 the own-price
    # positions (B, and C for two states) are private whatever they show.
    for spec in SPECS:
        if spec.sheet == name:
            found = spec.layout_of([_text(h) for h in header])
            if found and found[0] == "v2":
                cols.update(range(1, 1 + len(spec.own_headings)))
    return sorted(cols)


def _intersects(grid_range: dict, columns: set[int]) -> bool:
    start = grid_range.get("startColumnIndex", 0)
    end = grid_range.get("endColumnIndex")
    return any(c >= start and (end is None or c < end) for c in columns)


def redact_sheet(name: str, sheet: dict) -> dict:
    """A normalised backup sheet without anything of its private columns.

    Idempotent: a sheet that already carries ``private_columns`` is returned
    unchanged (its digest covers the redacted content)."""
    if "private_columns" in sheet:
        return sheet
    values = sheet.get("values") or []
    header = list(values[0]) if values else []
    row1_formulas = {int(k.split(",")[1]): f for k, f in sheet.get("formulas", {}).items()
                     if k.split(",")[0] == "0"}
    cols = private_columns(name, header, sheet.get("column_count", 0), row1_formulas)
    out = dict(sheet)
    out["private_columns"] = cols
    rules = list(sheet.get("conditional_formats", []))
    colset = set(cols)
    private_rules = [i for i, rule in enumerate(rules)
                     if any(_intersects(r, colset) for r in rule.get("ranges", []))]
    out["conditional_formats"] = [r for i, r in enumerate(rules) if i not in private_rules]
    out["private_conditional_format_indices"] = private_rules
    if not cols:
        return out
    if name == LOG_SHEET:
        keep_header = {cols[0]}  # only the marker cell itself
    else:  # the heading text (never the formula), so headings still map columns
        keep_header = {c for c in cols
                       if _text(header[c] if c < len(header) else "").startswith(OWN_PREFIX)}
    redacted = []
    for r, row in enumerate(values):
        row = list(row)
        for c in cols:
            if c < len(row) and not (r == 0 and c in keep_header):
                row[c] = ""
        redacted.append(row)
    out["values"] = redacted
    out["formulas"] = {k: f for k, f in sheet.get("formulas", {}).items()
                       if int(k.split(",")[1]) not in colset}
    out["data_validation"] = {k: v for k, v in sheet.get("data_validation", {}).items()
                              if int(k.split(",")[1]) not in colset}
    return out


def check_backup_file(path) -> list[str]:
    """Problems that show private cells were saved (empty list = clean)."""
    import json
    from pathlib import Path
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    body = document.get("backup", {})
    problems = []
    for name, sheet in body.get("sheets", {}).items():
        if "private_columns" not in sheet:
            problems.append(f"{name}: not redacted")
            continue
        values = sheet.get("values") or []
        header = list(values[0]) if values else []
        cols = set(private_columns(name, header, sheet.get("column_count", 0)))
        if not cols >= set(sheet["private_columns"]):
            problems.append(f"{name}: private columns changed")
        cols |= set(sheet["private_columns"])
        for r, row in enumerate(values[1:], start=1):
            if any(c < len(row) and _text(row[c]) for c in cols):
                problems.append(f"{name}: row {r + 1} holds a private value")
                break
        if name == LOG_SHEET and cols:
            first = min(cols)
            if any(_text(header[c]) for c in cols if c != first and c < len(header)):
                problems.append(f"{name}: private headings saved")
        if any(int(k.split(",")[1]) in cols for k in sheet.get("formulas", {})):
            problems.append(f"{name}: private formula saved")
        if any(int(k.split(",")[1]) in cols for k in sheet.get("data_validation", {})):
            problems.append(f"{name}: private input rule saved")
    return problems


def main(argv=None) -> int:
    """``python -m pokemon_box.private_area FILE...``: refuse to upload a backup
    that holds private cells.  Prints only sheet names and row numbers."""
    import sys
    problems = []
    for path in (argv if argv is not None else sys.argv[1:]):
        problems += [f"{path}: {p}" for p in check_backup_file(path)]
    for problem in problems:
        print(f"::error title=非公開エリア::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
