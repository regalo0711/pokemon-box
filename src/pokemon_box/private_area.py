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
    # Comparison sheets: every column except A whose heading is not one
    # GitHub writes (the same rule as export.writable_columns) is private —
    # a hand-typed or blank heading over own prices included (review 1').
    for spec in SPECS:
        if spec.sheet == name:
            from .migration import LEGACY_COMPARISON_HEADERS  # (no import cycle at load)
            known = (set(spec.columns.values()) | spec.legacy_headings
                     | set(spec.seven_day_columns.values())  # layout v3 (GitHub-written)
                     | set(spec.headers_v1) | set(LEGACY_COMPARISON_HEADERS))
            known = {h for h in known if not h.startswith(OWN_PREFIX)}
            cols.update(c for c in range(1, width)
                        if _text(header[c] if c < len(header) else "") not in known
                        and _text(header[c] if c < len(header) else ""))
    return sorted(cols)


def blank_heading_columns(name: str, header: list, column_count: int = 0) -> list[int]:
    """Comparison-sheet columns (not A) with an empty heading.  GitHub never
    leaves a heading empty, so their values are never saved in a backup (a
    deleted B1 formula over own prices must not leak); restore still treats
    them as ordinary columns, e.g. ones a failed migration inserted."""
    if not any(spec.sheet == name for spec in SPECS):
        return []
    width = max(column_count, len(header))
    return [c for c in range(1, width) if not _text(header[c] if c < len(header) else "")]


def _intersects(grid_range: dict, columns: set[int]) -> bool:
    start = grid_range.get("startColumnIndex", 0)
    end = grid_range.get("endColumnIndex")
    return any(c >= start and (end is None or c < end) for c in columns)


def _is_marker(r: int, c: int, value) -> bool:
    return (r, c) == (0, 0) and _text(value) == PRIVATE_MARKER


def _redact_managed(sheet: dict) -> dict:
    """New 設定・ログ layout: keep only what lies inside the GitHub-managed
    blocks (``managed_ranges``, settings_layout).  Values, formulas and input
    rules elsewhere are dropped; conditional formats, merges and protected
    ranges are kept only when wholly inside the blocks (the others stay on
    the sheet, untouched by restore)."""
    from .settings_layout import cell_in, grid_range_rect, rect_inside
    rects = [tuple(r) for r in sheet["managed_ranges"]]

    def inside(grid_range):
        rect = grid_range_rect(grid_range)
        return any(rect_inside(rect, m) for m in rects)
    out = dict(sheet)
    out["private_columns"] = []
    # The A1 marker 「当店買取設定」 itself is kept (like the old layout's
    # marker cell) so a copy of the backup is recognised as the new layout.
    out["values"] = [[v if cell_in(rects, r, c) or _is_marker(r, c, v) else ""
                      for c, v in enumerate(row)]
                     for r, row in enumerate(sheet.get("values") or [])]
    out["formulas"] = {k: f for k, f in sheet.get("formulas", {}).items()
                       if cell_in(rects, *map(int, k.split(",")))}
    out["data_validation"] = {k: v for k, v in sheet.get("data_validation", {}).items()
                              if cell_in(rects, *map(int, k.split(",")))}
    rules = list(sheet.get("conditional_formats", []))
    private_rules = [i for i, rule in enumerate(rules)
                     if not rule.get("ranges") or not all(inside(g) for g in rule["ranges"])]
    out["conditional_formats"] = [r for i, r in enumerate(rules) if i not in private_rules]
    out["private_conditional_format_indices"] = private_rules
    out["merges"] = [m for m in sheet.get("merges", []) if inside(m)]
    out["protected_ranges"] = [p for p in sheet.get("protected_ranges", [])
                               if p.get("range") and inside(p["range"])]
    return out


def redact_sheet(name: str, sheet: dict) -> dict:
    """A normalised backup sheet without anything of its private columns.

    Idempotent: a sheet that already carries ``private_columns`` is returned
    unchanged (its digest covers the redacted content)."""
    if "private_columns" in sheet:
        return sheet
    if name == LOG_SHEET and sheet.get("managed_ranges") is not None:
        return _redact_managed(sheet)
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
    if not cols and not blank_heading_columns(name, header, sheet.get("column_count", 0)):
        return out
    if name == LOG_SHEET:
        keep_header = {cols[0]}  # only the marker cell itself
    else:  # the heading text (never the formula), so headings still map columns
        keep_header = {c for c in cols
                       if _text(header[c] if c < len(header) else "").startswith(OWN_PREFIX)}
    blanks = blank_heading_columns(name, header, sheet.get("column_count", 0))
    redacted = []
    for r, row in enumerate(values):
        row = list(row)
        for c in cols:
            if c < len(row) and not (r == 0 and c in keep_header):
                row[c] = ""
        for c in blanks:
            if c < len(row):
                row[c] = ""
        redacted.append(row)
    out["values"] = redacted
    dropped = colset | set(blanks)
    out["formulas"] = {k: f for k, f in sheet.get("formulas", {}).items()
                       if int(k.split(",")[1]) not in dropped}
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
        if sheet.get("managed_ranges") is not None:
            problems += _managed_problems(name, sheet)
            continue
        if name == LOG_SHEET and sheet.get("column_count", 0) > 21 and (
                not sheet["private_columns"] or min(sheet["private_columns"]) > 21):
            # Old layout wider than U: the 当店買取設定 marker must start the
            # private area at V or left of it, or private columns were saved.
            problems.append(f"{name}: columns right of U without the {PRIVATE_MARKER} marker")
            continue
        values = sheet.get("values") or []
        header = list(values[0]) if values else []
        # Union with what was stored: a heading redacted at save time (e.g.
        # #REF! over an own column) is blank now (review finding 8).
        cols = (set(private_columns(name, header, sheet.get("column_count", 0)))
                | set(sheet["private_columns"])
                | set(blank_heading_columns(name, header, sheet.get("column_count", 0))))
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


def _managed_problems(name: str, sheet: dict) -> list[str]:
    """New 設定・ログ layout: every saved value, formula, input rule and
    conditional format lies inside the managed blocks, and no block touches
    the layout's private cells (A1:E57, A13:L57, AG13:AR, AK..)."""
    from .settings_layout import (NEW_LAYOUT_PRIVATE, cell_in, grid_range_rect,
                                  rect_inside, rects_overlap)
    problems = []
    if name != LOG_SHEET:
        return [f"{name}: managed ranges on a sheet other than {LOG_SHEET}"]
    rects = [tuple(r) for r in sheet["managed_ranges"]]
    if any(rects_overlap(m, p) for m in rects for p in NEW_LAYOUT_PRIVATE):
        problems.append(f"{name}: a managed block overlaps the private settings")
    for r, row in enumerate(sheet.get("values") or []):
        if any(_text(v) and not cell_in(rects, r, c) and not _is_marker(r, c, v)
               for c, v in enumerate(row)):
            problems.append(f"{name}: row {r + 1} holds a private value")
            break
    for key, label in (("formulas", "formula"), ("data_validation", "input rule")):
        if any(not cell_in(rects, *map(int, k.split(","))) for k in sheet.get(key, {})):
            problems.append(f"{name}: private {label} saved")
    for rule in sheet.get("conditional_formats", []):
        if not all(any(rect_inside(grid_range_rect(g), m) for m in rects)
                   for g in rule.get("ranges", [{}])):
            problems.append(f"{name}: private conditional format saved")
            break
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
