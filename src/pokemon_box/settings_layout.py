"""Where GitHub's blocks are on 設定・ログ: one locator for both layouts.

GitHub owns only these blocks of 設定・ログ; everything else on the sheet
belongs to the operator and is never written, cleared, backed up or logged
by GitHub, and in the new layout never read either.

Old layout (official sheet until the switch)::

    A1:J1 exactly 店舗, 取得ON/OFF, シュリンクあり件数, シュリンクなし件数,
    最終更新日時, 取得状態, 件数急減閾値, 件数急減警告, エラー詳細, 備考;
    K1 「店舗表示順」 (or empty until add-store-order), row 1 up to U
    システム設定, run log (実行日時 …) in A:F below the store rows, exactly
    once.  A sheet wider than U must have 「当店買取設定」 in V1 (the only
    cell right of U ever read); V and everything right of it: private.

New layout (stage 6, 2026-12-18)::

    A1 「当店買取設定」 (the marker: the only cell of A1:E57 ever read);
    F1:K1 exactly 店舗 … 取得状態 with the store rows 2..12, L1 「店舗表示順」,
    M1 「表示順」, P1 「新商品検知」, R1 「商品マスタ自動登録」, T1 「自動登録の
    承認」 (values right of each), AG1:AJ1 exactly 件数急減閾値 … 備考 with
    rows 2..12, and the run log from its single 「実行日時」 heading (A58 or
    lower) in A:F.  F13:L13 is read too (part of the store block): it must
    be empty, the private rate table starts below it.  Everything else
    (A1:K57 around the store table, V1:AF1, AK.., AH60:AM155, AS:CB …) is
    private.

Every heading above is checked.  One missing, renamed, moved or repeated,
a store row in row 13, the log heading not found exactly once, the two
layouts mixed (A1 「店舗」 with the new F1:K1, or the marker with the old
ones), or A1 neither → ``SettingsLayoutError``: callers write nothing and
no backup is taken of a new-layout sheet.  (A backup still accepts the
old family by A1:B1 and the V1 marker so that legacy and half-migrated
sheets stay restorable; their private columns are left out by marker.)

Reads, in order: A1 and F1:K1 in one request tell the layouts apart
(both are GitHub's cells in either layout).  Old: the grid width (when
wider than U, V1 is read with A1:U) and A1:U.  New: F1:U1, AG1:AJ1 and
column A from row 58 to find the log heading, then F2:L13, AG2:AJ12 and
A{log}:F.  Later reads in the same process skip the search (the layout is
remembered on the client) but still read A1 (old: A1 and F1:K1) first.
``read_settings`` returns a grid from A1 with every cell outside the
GitHub blocks blank, so the readers written for the old layout (store
rows by name, run log below its heading, row-1 settings by heading) work
unchanged on it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .sheet_schema import LOG_HEADERS, LOG_PRIVATE_MARKER, LOG_SHEET, SETTINGS_HEADERS, column_letter

OLD, NEW = "old", "new"
STORE_HEADER = "店舗"
ORDER_HEADER = "店舗表示順"
STORE_CORE = tuple(SETTINGS_HEADERS[:6])      # 店舗 … 取得状態
STORE_DETAILS = tuple(SETTINGS_HEADERS[6:])   # 件数急減閾値 … 備考
ROW1_LAST = 21                # old layout: row 1 (and every row) is read up to U
NEW_STORE_FIRST = 5           # F
NEW_DETAIL_FIRST = 32         # AG
NEW_STORE_LAST_ROW = 12       # new layout: store rows 2..12 at most
NEW_SEPARATOR_ROW = 13        # must stay empty (the private rate table follows)
NEW_LOG_FIRST_ROW = 58        # the run-log heading is searched from row 58 down
SYSTEM_COLUMNS = (12, 21)     # M1:U1
LOG_WIDTH = len(LOG_HEADERS)  # A:F
# Read depth of 設定・ログ (sheet_logging.LAST_ROW; repeated to avoid an import cycle).
DEFAULT_LAST_ROW = 1104

# Cells of the new layout that are never GitHub's (0-based, half-open; None =
# to the end).  A located layout, a write or a backup touching any of them is
# refused.
NEW_LAYOUT_PRIVATE = (
    (0, 0, NEW_LOG_FIRST_ROW - 1, 5),               # A1:E57 当店買取設定・基準ショップ・詳細設定
    (NEW_SEPARATOR_ROW, 0, NEW_LOG_FIRST_ROW - 1, 12),  # A14:L57 価格帯別設定表・値引き
    (NEW_SEPARATOR_ROW - 1, 32, None, 44),          # AG13:AR (option lists AH60:AM155 …)
    (0, 21, None, 32),                              # V:AF
    (0, 36, None, None),                            # AK.. (AS:CB helpers, memo trigger)
)

# Row-1 system settings (システム設定) of the new layout, fixed positions
# (0-based columns; the value sits right of each heading).  The texts are
# those of export.SORT_HEADER and official_check.*_HEADER (not imported:
# import cycle).
SORT_HEADING = "表示順"
NEW_SYSTEM_HEADINGS = ((12, SORT_HEADING), (15, "新商品検知"), (17, "商品マスタ自動登録"),
                       (19, "自動登録の承認"))
SYSTEM_HEADINGS = tuple(h for _, h in NEW_SYSTEM_HEADINGS)
OLD_ORDER_COLUMN = len(SETTINGS_HEADERS)  # K

_CACHE = "_pokemon_box_settings_layout"


class SettingsLayoutError(ValueError):
    """The GitHub blocks of 設定・ログ cannot be located unambiguously:
    nothing is read further and nothing is written."""


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _blank(value) -> bool:
    return value in ("", None)


def _runs(columns: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for c in columns:
        if out and out[-1][1] == c:
            out[-1] = (out[-1][0], c + 1)
        else:
            out.append((c, c + 1))
    return out


def rect_inside(rect, outer) -> bool:
    r0, c0, r1, c1 = rect
    o0, oc0, o1, oc1 = outer
    return (r0 >= o0 and c0 >= oc0 and (oc1 is None or (c1 is not None and c1 <= oc1))
            and (o1 is None or (r1 is not None and r1 <= o1)))


def rects_overlap(a, b) -> bool:
    ar0, ac0, ar1, ac1 = a
    br0, bc0, br1, bc1 = b
    rows = (ar1 is None or br0 < ar1) and (br1 is None or ar0 < br1)
    cols = (ac1 is None or bc0 < ac1) and (bc1 is None or ac0 < bc1)
    return rows and cols


def cell_in(rects, r0: int, c: int) -> bool:
    return any(a <= r0 and (b is None or r0 < b) and cc0 <= c and (cc1 is None or c < cc1)
               for a, cc0, b, cc1 in rects)


def grid_range_rect(grid_range: dict) -> tuple:
    """(row0, col0, row1|None, col1|None) of an API GridRange."""
    return (grid_range.get("startRowIndex", 0), grid_range.get("startColumnIndex", 0),
            grid_range.get("endRowIndex"), grid_range.get("endColumnIndex"))


@dataclass(frozen=True)
class Located:
    """Positions are 0-based columns and 1-based rows (like the sheet)."""
    kind: str
    columns: dict            # SETTINGS_HEADERS heading -> column
    order_column: int | None  # 店舗表示順 column (None: not set up yet)
    log_row: int             # row of the run-log heading
    store_first: int = 0     # new layout: column of 「店舗」 (F)
    store_last_row: int | None = None  # new layout: last row a store may use
    order_problem: str = ""  # 店舗表示順 heading duplicated / misplaced (order unusable)

    @property
    def order_target(self) -> int:
        """Column for 店舗表示順 (existing, or where add-store-order writes it):
        right of the store table (K in the old layout, L in the new)."""
        if self.order_column is not None:
            return self.order_column
        return (len(SETTINGS_HEADERS) if self.kind == OLD else self.store_first + len(STORE_CORE))

    @property
    def store_width(self) -> int:
        """New layout: F..L, or F..K while L is not 店舗表示順 / empty."""
        return len(STORE_CORE) + (0 if self.order_problem else 1)

    def store_rows(self) -> range:
        """Rows that may hold a store (1-based)."""
        if self.kind == OLD:
            return range(2, self.log_row)
        return range(2, min(self.store_last_row or NEW_STORE_LAST_ROW, self.log_row - 1) + 1)

    def managed(self) -> list[tuple[int, int, int | None, int]]:
        """GitHub-managed rectangles (row0, col0, row1 or None = to the end,
        col1), 0-based and half-open.  Old layout: A:U, every row (the private
        area there is the columns from V)."""
        if self.kind == OLD:
            return [(0, 0, None, ROW1_LAST)]
        last = self.store_last_row or NEW_STORE_LAST_ROW
        store = (0, self.store_first, last, self.store_first + self.store_width)
        details = [(0, c0, last, c1) for c0, c1 in _runs(sorted(
            self.columns[h] for h in STORE_DETAILS))]
        system = (0, max(SYSTEM_COLUMNS[0], store[3]), 1, SYSTEM_COLUMNS[1])
        log = (self.log_row - 1, 0, None, LOG_WIDTH)
        return [store, *details, system, log]

    def is_managed(self, row0: int, col: int) -> bool:
        return cell_in(self.managed(), row0, col)

    def ranges(self, last_row: int) -> list[str]:
        """A1 ranges of the managed blocks, down to ``last_row``."""
        out = []
        for r0, c0, r1, c1 in self.managed():
            end = last_row if r1 is None else r1
            out.append(f"'{LOG_SHEET}'!{column_letter(c0)}{r0 + 1}:{column_letter(c1 - 1)}{end}")
        return out

    def describe(self) -> dict:
        return {"layout": self.kind, "ranges": self.ranges(DEFAULT_LAST_ROW),
                "log_heading": f"A{self.log_row}",
                "store_order": (f"{column_letter(self.order_column)}1"
                                if self.order_column is not None else None)}


class SettingsRows(list):
    """設定・ログ rows from A1 (only managed cells filled) with their layout."""
    located: Located


def _cell(rows, r0, c):
    return rows[r0][c] if r0 < len(rows) and c < len(rows[r0]) else ""


def _row(values: list, width: int) -> list:
    row = list((values or [[]])[0]) if values else []
    return (row + [""] * width)[:width]


# --- old layout -------------------------------------------------------------------
def is_old_header(row1: list) -> bool:
    """A1:J1 are exactly the old store-table headings."""
    return [_text(v) for v in _row([row1], len(SETTINGS_HEADERS))] == list(SETTINGS_HEADERS)


def _repeated(texts: list, headings) -> list[str]:
    return [h for h in headings if texts.count(h) > 1]


def _old_facts(row1: list) -> dict:
    """Old layout: A1:J1 exactly the store table, K1 「店舗表示順」 or empty
    (before add-store-order), no heading of the store table or 店舗表示順
    repeated in A1:U1."""
    if not is_old_header(row1):
        raise SettingsLayoutError("settings/log headings changed")
    texts = [_text(v) for v in _row([row1], ROW1_LAST)]
    if texts[OLD_ORDER_COLUMN] not in (ORDER_HEADER, ""):
        raise SettingsLayoutError(f"設定・ログ: K1 must be 「{ORDER_HEADER}」 or empty in the old layout")
    # (A repeated システム設定 heading is handled where it is read, as before.)
    repeated = _repeated(texts, (*SETTINGS_HEADERS, ORDER_HEADER))
    if repeated:
        raise SettingsLayoutError(f"設定・ログ: heading 「{repeated[0]}」 appears more than once in row 1")
    if ORDER_HEADER in texts and texts.index(ORDER_HEADER) != OLD_ORDER_COLUMN:
        raise SettingsLayoutError(f"設定・ログ: 「{ORDER_HEADER}」 must be in K1 in the old layout")
    return {"kind": OLD, "columns": {h: n for n, h in enumerate(SETTINGS_HEADERS)},
            "order_column": OLD_ORDER_COLUMN if texts[OLD_ORDER_COLUMN] == ORDER_HEADER else None,
            "store_first": 0, "order_problem": ""}


# --- new layout -------------------------------------------------------------------
def _new_facts(a1, f_to_u: list, ag_to_aj: list) -> dict:
    """``f_to_u``: row 1 F..U; ``ag_to_aj``: row 1 AG..AJ."""
    if _text(a1) != LOG_PRIVATE_MARKER:
        raise SettingsLayoutError(f"設定・ログ: A1 is neither 「{LOG_PRIVATE_MARKER}」 nor the old "
                                  "store table; layout unknown")
    f_to_u = [_text(v) for v in (list(f_to_u) + [""] * 16)[:16]]
    details = [_text(v) for v in (list(ag_to_aj) + [""] * 4)[:4]]
    if f_to_u[:len(STORE_CORE)] != list(STORE_CORE):
        raise SettingsLayoutError("設定・ログ: F1:K1 are not the store table headings "
                                  "(店舗 … 取得状態)")
    if details != list(STORE_DETAILS):
        raise SettingsLayoutError("設定・ログ: AG1:AJ1 are not 件数急減閾値・件数急減警告・"
                                  "エラー詳細・備考")
    order_col = NEW_STORE_FIRST + len(STORE_CORE)
    expected = {order_col: ORDER_HEADER, **dict(NEW_SYSTEM_HEADINGS)}
    for col, heading in expected.items():
        if f_to_u[col - NEW_STORE_FIRST] != heading:
            raise SettingsLayoutError(f"設定・ログ: {column_letter(col)}1 must be 「{heading}」 "
                                      "in the new layout")
    repeated = _repeated(f_to_u + details, (*STORE_CORE, *STORE_DETAILS, ORDER_HEADER,
                                            *SYSTEM_HEADINGS))
    if repeated:
        raise SettingsLayoutError(f"設定・ログ: heading 「{repeated[0]}」 appears more than once in row 1")
    columns = {h: NEW_STORE_FIRST + n for n, h in enumerate(STORE_CORE)}
    columns.update({h: NEW_DETAIL_FIRST + n for n, h in enumerate(STORE_DETAILS)})
    return {"kind": NEW, "columns": columns, "order_column": order_col,
            "store_first": NEW_STORE_FIRST, "order_problem": ""}


def _new_located(facts: dict, log_row: int, separator: list) -> Located:
    located = Located(NEW, facts["columns"], facts["order_column"], log_row,
                      facts["store_first"], NEW_STORE_LAST_ROW, facts["order_problem"])
    if log_row < NEW_LOG_FIRST_ROW:
        raise SettingsLayoutError(f"run log heading must be at A{NEW_LOG_FIRST_ROW} or below")
    if any(not _blank(v) for v in list(separator)[:located.store_width]):
        raise SettingsLayoutError(
            f"設定・ログ: row {NEW_SEPARATOR_ROW} (F{NEW_SEPARATOR_ROW}:"
            f"{column_letter(NEW_STORE_FIRST + located.store_width - 1)}{NEW_SEPARATOR_ROW}) "
            f"must stay empty; the store table holds at most rows 2..{NEW_STORE_LAST_ROW}")
    if any(rects_overlap(m, p) for m in located.managed() for p in NEW_LAYOUT_PRIVATE):
        raise SettingsLayoutError("設定・ログ: a GitHub block would overlap the private settings")
    return located


def _log_heading_in_column_a(values: list, first_row: int) -> int:
    """Row of the single 「実行日時」 in column-A ``values`` read from ``first_row``."""
    hits = [first_row + n for n, row in enumerate(values) if row and _text(row[0]) == LOG_HEADERS[0]]
    if len(hits) != 1:
        raise SettingsLayoutError(
            f"run log heading 「実行日時」 must appear once in A{first_row}:A")
    return hits[0]


def locate_row1(row1: list) -> dict:
    """Layout facts of a whole row 1 read from A (tests and old callers)."""
    row1 = list(row1)
    if _text(row1[0] if row1 else "") == LOG_PRIVATE_MARKER:
        padded = row1 + [""] * 40
        return _new_facts(padded[0], padded[5:21], padded[32:36])
    if _text(row1[0] if row1 else "") == STORE_HEADER:
        return _old_facts(row1)
    raise SettingsLayoutError(f"設定・ログ: A1 is neither 「{LOG_PRIVATE_MARKER}」 nor the old "
                              "store table; layout unknown")


def locate_grid(rows: list) -> Located:
    """The layout of 設定・ログ rows read from A1 (a whole grid, or a
    ``SettingsRows`` from ``read_settings``)."""
    known = getattr(rows, "located", None)
    if known is not None:
        return known
    if not rows:
        raise SettingsLayoutError("store settings are empty")
    facts = locate_row1(rows[0])
    if facts["kind"] == OLD:
        hits = [n for n, row in enumerate(rows, start=1)
                if [_text(v) for v in (list(row) + [""] * LOG_WIDTH)[:LOG_WIDTH]] == LOG_HEADERS]
        if len(hits) != 1 or hits[0] < 3:
            raise SettingsLayoutError("run log heading row is missing or duplicated")
        return Located(OLD, facts["columns"], facts["order_column"], hits[0],
                       order_problem=facts["order_problem"])
    column_a = [[_cell(rows, r, 0)] for r in range(NEW_LOG_FIRST_ROW - 1, len(rows))]
    log_row = _log_heading_in_column_a(column_a, NEW_LOG_FIRST_ROW)
    if [_text(_cell(rows, log_row - 1, c)) for c in range(LOG_WIDTH)] != LOG_HEADERS:
        raise SettingsLayoutError(f"A{log_row}:F{log_row} are not the run-log headings")
    separator = [_cell(rows, NEW_SEPARATOR_ROW - 1, c)
                 for c in range(NEW_STORE_FIRST, NEW_STORE_FIRST + len(STORE_CORE) + 1)]
    return _new_located(facts, log_row, separator)


# --- reading ------------------------------------------------------------------------
def _place(grid: list, first_row: int, first_col: int, values: list, *, rows: int | None = None,
           width: int | None = None) -> None:
    for i, row in enumerate(values):
        if rows is not None and i >= rows:
            break
        r0 = first_row - 1 + i
        while len(grid) <= r0:
            grid.append([])
        target = grid[r0]
        for j, value in enumerate(row):
            if width is not None and j >= width:
                break
            c = first_col + j
            if len(target) <= c:
                target.extend([""] * (c + 1 - len(target)))
            target[c] = value


def _rng(c0: int, r0: int, c1: int, r1: int) -> str:
    return f"'{LOG_SHEET}'!{column_letter(c0)}{r0}:{column_letter(c1)}{r1}"


def _a1(client):
    return _row(client.get_values(f"'{LOG_SHEET}'!A1:A1"), 1)[0]


_UNREAD = object()
OLD_F_TO_J = tuple(SETTINGS_HEADERS[5:])  # F1:J1 of the old layout (取得状態 … 備考)


def _probe(client) -> tuple:
    """A1 and F1:K1 in one request.  Both are GitHub's cells in either layout
    (new: the marker and the store headings; old: inside A:U), so the layout
    is told apart before any other cell is read."""
    a1, f_to_k = client.batch_get_values([f"'{LOG_SHEET}'!A1:A1",
                                          _rng(NEW_STORE_FIRST, 1, NEW_STORE_FIRST + 5, 1)])
    return _row(a1, 1)[0], [_text(v) for v in _row(f_to_k, 6)]


def _kind(a1, f_to_k: list) -> str:
    """OLD or NEW from A1 and F1:K1, or SettingsLayoutError (a mix of both,
    or neither)."""
    core = f_to_k == list(STORE_CORE)
    if _text(a1) == LOG_PRIVATE_MARKER:
        if not core:
            raise SettingsLayoutError("設定・ログ: A1 is 「当店買取設定」 but F1:K1 are not the store "
                                      "table headings (店舗 … 取得状態); layout unknown")
        return NEW
    if _text(a1) == STORE_HEADER:
        if core:
            raise SettingsLayoutError("設定・ログ: A1 is 「店舗」 (old layout) but F1:K1 are the new "
                                      "layout's store headings; the two layouts are mixed")
        if f_to_k[:5] != list(OLD_F_TO_J):
            raise SettingsLayoutError("settings/log headings changed")
        if f_to_k[5] not in (ORDER_HEADER, ""):
            raise SettingsLayoutError(f"設定・ログ: K1 must be 「{ORDER_HEADER}」 or empty in the old layout")
        return OLD
    raise SettingsLayoutError(f"設定・ログ: A1 is neither 「{LOG_PRIVATE_MARKER}」 nor the old "
                              "store table; layout unknown")


def read_settings(client, last_row: int = DEFAULT_LAST_ROW, *, a1=_UNREAD) -> SettingsRows:
    """設定・ログ rows from A1 with only GitHub's blocks read (module doc).
    Raises ``SettingsLayoutError`` when the layout is ambiguous.  ``a1``: the
    value of A1 when the caller has just read it as the 当店買取設定 marker
    (not read again)."""
    cached = getattr(client, _CACHE, None)
    if a1 is not _UNREAD and _text(a1) == LOG_PRIVATE_MARKER:
        return _read_new(client, last_row, cached if isinstance(cached, tuple) else None)
    if isinstance(cached, tuple):
        # New layout seen before: A1 again, then the blocks (re-checked).
        if _text(_a1(client)) == LOG_PRIVATE_MARKER:
            return _read_new(client, last_row, cached)
        _forget(client)
    first, f_to_k = _probe(client)
    if _kind(first, f_to_k) == NEW:
        _forget(client)
        return _read_new(client, last_row, None)
    return _read_old(client, last_row, check_marker=cached != OLD)


def _read_old(client, last_row: int, *, check_marker: bool = True) -> SettingsRows:
    """A1:U (the old layout's GitHub columns).  ``check_marker``: when the
    sheet is wider than U, V1 must be the 当店買取設定 marker (else the
    columns from V could be anything, and nothing is read or written)."""
    ranges = [_rng(0, 1, ROW1_LAST - 1, last_row)]
    if check_marker:
        props = next(s["properties"] for s in client.metadata()["sheets"]
                     if s["properties"]["title"] == LOG_SHEET)
        if props["gridProperties"]["columnCount"] > ROW1_LAST:
            ranges.append(_rng(ROW1_LAST, 1, ROW1_LAST, 1))  # V1 only
    found = client.batch_get_values(ranges)
    rows = found[0]
    if len(ranges) > 1 and _text(_row(found[1], 1)[0]) != LOG_PRIVATE_MARKER:
        raise SettingsLayoutError(f"設定・ログ has columns right of U but V1 is not the "
                                  f"「{LOG_PRIVATE_MARKER}」 marker (private area); layout unknown")
    if not rows or not is_old_header(rows[0]):
        raise SettingsLayoutError("settings/log headings changed")
    out = SettingsRows(rows)
    out.located = locate_grid(rows)
    _remember(client, OLD)
    return out


def _read_new(client, last_row: int, known: tuple | None) -> SettingsRows:
    """The new layout's blocks (A1 already checked).  ``known``: (log
    heading row, store width) remembered from an earlier read (checked
    again; on any difference the blocks are searched again)."""
    detail_end = NEW_DETAIL_FIRST + len(STORE_DETAILS) - 1
    if known is not None:
        log_row, width = known
        store_end = NEW_STORE_FIRST + width - 1
        head, details, store, log = client.batch_get_values([
            _rng(NEW_STORE_FIRST, 1, SYSTEM_COLUMNS[1] - 1, 1),
            _rng(NEW_DETAIL_FIRST, 1, detail_end, NEW_STORE_LAST_ROW),
            _rng(NEW_STORE_FIRST, 2, store_end, NEW_SEPARATOR_ROW),
            _rng(0, log_row, LOG_WIDTH - 1, last_row)])
        facts = _new_facts(LOG_PRIVATE_MARKER, _row(head, 16), _row(details, 4))
        same_width = len(STORE_CORE) + (0 if facts["order_problem"] else 1) == width
        if same_width and [_text(v) for v in _row(log, LOG_WIDTH)] == LOG_HEADERS:
            return _assemble_new(client, facts, head, details[1:], store, log, log_row)
        _forget(client)  # the log heading or 店舗表示順 changed: search again
    head, details, column_a = client.batch_get_values([
        _rng(NEW_STORE_FIRST, 1, SYSTEM_COLUMNS[1] - 1, 1),
        _rng(NEW_DETAIL_FIRST, 1, detail_end, 1),
        _rng(0, NEW_LOG_FIRST_ROW, 0, last_row)])
    facts = _new_facts(LOG_PRIVATE_MARKER, _row(head, 16), _row(details, 4))
    log_row = _log_heading_in_column_a(column_a, NEW_LOG_FIRST_ROW)
    store_cols = NEW_STORE_FIRST + len(STORE_CORE) - (1 if facts["order_problem"] else 0)
    store, details_rows, log = client.batch_get_values([
        _rng(NEW_STORE_FIRST, 2, store_cols, NEW_SEPARATOR_ROW),
        _rng(NEW_DETAIL_FIRST, 2, detail_end, NEW_STORE_LAST_ROW),
        _rng(0, log_row, LOG_WIDTH - 1, last_row)])
    if [_text(v) for v in _row(log, LOG_WIDTH)] != LOG_HEADERS:
        raise SettingsLayoutError(f"A{log_row}:F{log_row} are not the run-log headings")
    return _assemble_new(client, facts, head, details_rows, store, log, log_row)


def _assemble_new(client, facts: dict, head: list, detail_rows: list, store: list,
                  log: list, log_row: int) -> SettingsRows:
    """``store``: F2..13 (width up to L); ``detail_rows``: AG2..AJ12;
    ``log``: A{log_row}:F."""
    separator = list(store[NEW_SEPARATOR_ROW - 2]) if len(store) >= NEW_SEPARATOR_ROW - 1 else []
    located = _new_located(facts, log_row, separator)
    grid: list[list] = []
    row1 = [v if located.is_managed(0, NEW_STORE_FIRST + c) else ""
            for c, v in enumerate(_row(head, 16))]
    _place(grid, 1, NEW_STORE_FIRST, [row1])
    _place(grid, 1, NEW_DETAIL_FIRST, [list(STORE_DETAILS)])
    _place(grid, 2, NEW_STORE_FIRST, store, rows=NEW_STORE_LAST_ROW - 1, width=located.store_width)
    _place(grid, 2, NEW_DETAIL_FIRST, detail_rows, rows=NEW_STORE_LAST_ROW - 1,
           width=len(STORE_DETAILS))
    _place(grid, log_row, 0, log, width=LOG_WIDTH)
    while grid and all(_blank(v) for v in grid[-1]):
        grid.pop()
    out = SettingsRows(grid)
    out.located = located
    _remember(client, (log_row, located.store_width))
    return out


def _remember(client, value) -> None:
    try:
        setattr(client, _CACHE, value)
    except Exception:  # pragma: no cover - a client without attributes
        pass


def _forget(client) -> None:
    try:
        if hasattr(client, _CACHE):
            delattr(client, _CACHE)
    except Exception:  # pragma: no cover
        pass


def locate(client, last_row: int = DEFAULT_LAST_ROW) -> Located:
    return read_settings(client, last_row).located


def sort_setting_row(client) -> list:
    """Row 1 of 設定・ログ as the 表示順 setting is read: GitHub's row-1 cells
    only (``read_settings``), positions from A."""
    rows = read_settings(client)
    return [list(rows[0]) if rows else []]


# --- backups -------------------------------------------------------------------------
def backup_ranges(client, row_count: int, column_count: int) -> Located | None:
    rows = backup_settings(client, row_count, column_count)
    return None if rows is None else rows.located


def backup_settings(client, row_count: int, column_count: int) -> SettingsRows | None:
    """The new layout's located blocks for a backup of ``row_count`` rows,
    or None for the old layout (店舗 / 取得ON/OFF in A1:B1; its private area is
    the columns from the 当店買取設定 marker, handled by ``private_area``).

    Old layout with more than 21 columns: the marker must be in row 1 no
    further right than V, or the backup is refused (otherwise private
    columns would be saved unredacted).  Raises when the layout is unclear."""
    a1, f_to_k = _probe(client)
    if _text(a1) == LOG_PRIVATE_MARKER or f_to_k == list(STORE_CORE):
        _kind(a1, f_to_k)  # a mix of both layouts raises here
        return read_settings(client, row_count, a1=a1)
    if _text(a1) != STORE_HEADER:
        raise SettingsLayoutError(f"設定・ログ: A1 is neither 「{LOG_PRIVATE_MARKER}」 nor the old "
                                  "store table; not backed up")
    last = min(ROW1_LAST, column_count - 1)  # never past the grid
    head = _row(client.get_values(_rng(0, 1, last, 1)), ROW1_LAST + 1)  # A1:V1
    # The old family (also legacy and half-migrated sheets, which restore
    # needs): 店舗 / 取得ON/OFF in A1:B1.
    if [_text(v) for v in head[:2]] != [STORE_HEADER, "取得ON/OFF"]:
        raise SettingsLayoutError("設定・ログ: A1:B1 are not 店舗 / 取得ON/OFF; not backed up")
    if column_count > ROW1_LAST and LOG_PRIVATE_MARKER not in [_text(v) for v in head]:
        raise SettingsLayoutError(f"設定・ログ has columns right of U (private area) but no 「{LOG_PRIVATE_MARKER}」 "
                                  "marker in A1:V1; not backed up")
    return None


def assemble(located: Located, results: list, row_count: int) -> list[list]:
    """A grid from A1 holding the values read with ``located.ranges(row_count)``
    (same order); every other cell is blank."""
    grid: list[list] = []
    for (r0, c0, r1, c1), values in zip(located.managed(), results):
        end = row_count if r1 is None else r1
        _place(grid, r0 + 1, c0, values, rows=end - r0, width=c1 - c0)
    while grid and all(_blank(v) for v in grid[-1]):
        grid.pop()
    return grid or [[]]


# --- writes ---------------------------------------------------------------------------
def _a1_rect(range_a1: str) -> tuple:
    address = range_a1.rsplit("!", 1)[1]
    start, _, end = address.partition(":")
    end = end or start

    def parse(ref):
        m = re.fullmatch(r"([A-Z]+)(\d+)", ref)
        if not m:
            raise SettingsLayoutError(f"unexpected write range {range_a1}")
        n = 0
        for ch in m.group(1):
            n = n * 26 + ord(ch) - 64
        return int(m.group(2)) - 1, n - 1
    (r0, c0), (r1, c1) = parse(start), parse(end)
    return (r0, c0, r1 + 1, c1 + 1)


def check_writes(located: Located, data: list[dict]) -> None:
    """Fail closed: every 設定・ログ write range must lie inside one GitHub
    block of ``located`` (raises before anything is sent)."""
    rects = located.managed()
    for item in data:
        rng = str(item.get("range", ""))
        if not rng.startswith(f"'{LOG_SHEET}'!"):
            continue
        rect = _a1_rect(rng)
        if not any(rect_inside(rect, m) for m in rects):
            raise SettingsLayoutError(f"write outside GitHub's blocks of {LOG_SHEET} refused: "
                                      f"{rng.rsplit('!', 1)[1]}")
