"""Where GitHub's blocks are on 設定・ログ: one locator for both layouts.

GitHub owns only these blocks of 設定・ログ; everything else on the sheet
belongs to the operator and is never read, written, cleared, backed up or
logged by GitHub.

Old layout (official sheet until the switch)::

    A1:J  店舗表 (店舗, 取得ON/OFF, 件数, 最終更新日時, 取得状態, 件数急減閾値,
          件数急減警告, エラー詳細, 備考), K 店舗表示順, row 1 M..U システム設定,
          run log (実行日時 …) in A:F below the store rows.
          V1 「当店買取設定」 and everything right of it: private.

New layout (stage 6, 2026-12-18)::

    A1 「当店買取設定」 marker; A1:K57 private buyback settings except the
    store table, which sits at F1:K12 (店舗 … 取得状態), L 店舗表示順,
    AG1:AJ12 store details (件数急減閾値, 件数急減警告, エラー詳細, 備考),
    M1:U1 システム設定 (same cells as before), and the run log from its
    「実行日時」 heading (A58 or lower) in A:F.  Row 13 (F13:L13) must be
    empty: the private rate table starts right below it.  AH60:AM155,
    AS:CB and any other cell are private.

Blocks are found from headings, never from fixed column positions: the
「店舗」 heading with 「取得ON/OFF」 right of it, the other store headings,
「店舗表示順」, the four detail headings and the run-log heading.  Anything
ambiguous (two store tables, a missing or repeated heading, a store table
that would run into row 13, no 当店買取設定 marker in A1 while the store
table is not in A) raises ``SettingsLayoutError``: callers write nothing.

Reads in the new layout touch only the ranges listed in ``Located.ranges``;
``read_settings`` returns a grid with every other cell blank (it was never
read), so the readers written for the old layout (store rows by name, run log
below its heading, row-1 settings by heading) work unchanged on it.
"""
from __future__ import annotations

from dataclasses import dataclass

from .sheet_schema import LOG_HEADERS, LOG_PRIVATE_MARKER, LOG_SHEET, SETTINGS_HEADERS, column_letter

OLD, NEW = "old", "new"
STORE_HEADER = "店舗"
ORDER_HEADER = "店舗表示順"
STORE_CORE = tuple(SETTINGS_HEADERS[:6])      # 店舗 … 取得状態 (contiguous)
STORE_DETAILS = tuple(SETTINGS_HEADERS[6:])   # 件数急減閾値 … 備考
ROW1_LAST = 21                # row 1 is read up to U (index 20) in both layouts
DETAIL_WINDOW = (21, 44)      # new layout: the detail headings are searched in V1:AR1
NEW_STORE_LAST_ROW = 12       # new layout: store rows 2..12 at most
NEW_SEPARATOR_ROW = 13        # must stay empty (the private rate table follows)
NEW_LOG_FIRST_ROW = 58        # the run-log heading is searched from row 58 down
SYSTEM_COLUMNS = (12, 21)     # M1:U1
LOG_WIDTH = len(LOG_HEADERS)  # A:F
# Read depth of 設定・ログ (sheet_logging.LAST_ROW; repeated to avoid an import cycle).
DEFAULT_LAST_ROW = 1104

_CACHE = "_pokemon_box_settings_layout"


class SettingsLayoutError(ValueError):
    """The GitHub blocks of 設定・ログ cannot be located unambiguously:
    nothing is read further and nothing is written."""


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _blank(value) -> bool:
    return value in ("", None)


@dataclass(frozen=True)
class Located:
    """Positions are 0-based columns and 1-based rows (like the sheet)."""
    kind: str
    columns: dict            # SETTINGS_HEADERS heading -> column
    order_column: int | None  # 店舗表示順 column (None: not set up yet)
    log_row: int             # row of the run-log heading
    store_first: int = 0     # new layout: column of 「店舗」
    store_last_row: int | None = None  # new layout: last row a store may use
    order_problem: str = ""  # 店舗表示順 heading duplicated / misplaced (order unusable)

    @property
    def order_target(self) -> int:
        """Column for 店舗表示順 (existing, or where add-store-order writes it):
        right of the store table (K in the old layout, L in the new)."""
        if self.order_column is not None:
            return self.order_column
        return (len(SETTINGS_HEADERS) if self.kind == OLD else self.store_first + len(STORE_CORE))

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
        # L (店舗表示順) is GitHub's only while it holds that heading or is empty.
        width = len(STORE_CORE) + (0 if self.order_problem else 1)
        store = (0, self.store_first, last, self.store_first + width)
        details = [(0, c0, last, c1) for c0, c1 in _runs(sorted(
            self.columns[h] for h in STORE_DETAILS))]
        system = (0, max(SYSTEM_COLUMNS[0], store[3]), 1, SYSTEM_COLUMNS[1])
        log = (self.log_row - 1, 0, None, LOG_WIDTH)
        return [store, *details, system, log]

    def is_managed(self, row0: int, col: int) -> bool:
        return any(r0 <= row0 and (r1 is None or row0 < r1) and c0 <= col < c1
                   for r0, c0, r1, c1 in self.managed())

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


def _runs(columns: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for c in columns:
        if out and out[-1][1] == c:
            out[-1] = (out[-1][0], c + 1)
        else:
            out.append((c, c + 1))
    return out


class SettingsRows(list):
    """設定・ログ rows from A1 (only managed cells filled) with their layout."""
    located: Located


def _hits(row: list, text: str, start: int = 0, stop: int | None = None) -> list[int]:
    stop = len(row) if stop is None else min(stop, len(row))
    return [c for c in range(start, stop) if _text(row[c]) == text]


def _cell(rows, r0, c):
    return rows[r0][c] if r0 < len(rows) and c < len(rows[r0]) else ""


def locate_row1(row1: list) -> dict:
    """Layout facts that row 1 alone decides.  ``row1``: row 1 from A, at
    least to U; for the new layout also V..AR (the detail headings)."""
    row1 = list(row1)
    if [_text(v) for v in row1[:2]] == [STORE_HEADER, "取得ON/OFF"]:
        head = [_text(v) for v in row1[:len(SETTINGS_HEADERS)]]
        if not set(SETTINGS_HEADERS).issubset(head) or any(head.count(h) > 1 for h in SETTINGS_HEADERS):
            raise SettingsLayoutError("settings/log headings changed")
        order = _hits(row1, ORDER_HEADER, 0, ROW1_LAST)
        problem = "店舗表示順 heading appears more than once" if len(order) > 1 else ""
        return {"kind": OLD, "columns": {h: head.index(h) for h in SETTINGS_HEADERS},
                "order_column": order[0] if len(order) == 1 else None, "store_first": 0,
                "order_problem": problem}
    starts = [c for c in _hits(row1, STORE_HEADER, 0, ROW1_LAST)
              if _text(_cell([row1], 0, c + 1)) == "取得ON/OFF"]
    if not starts:
        raise SettingsLayoutError("設定・ログ: the store table (「店舗」「取得ON/OFF」) is not in row 1")
    if len(starts) > 1:
        raise SettingsLayoutError("設定・ログ: more than one store table in row 1")
    c = starts[0]
    if _text(row1[0]) != LOG_PRIVATE_MARKER:
        raise SettingsLayoutError("設定・ログ: the store table is not in column A and A1 is not "
                                  f"「{LOG_PRIVATE_MARKER}」; layout unknown")
    if [_text(v) for v in row1[c:c + len(STORE_CORE)]] != list(STORE_CORE):
        raise SettingsLayoutError("設定・ログ: store table headings changed")
    if c + len(STORE_CORE) + 1 > SYSTEM_COLUMNS[0]:
        raise SettingsLayoutError("設定・ログ: the store table would overlap M1:U1")
    for h in STORE_CORE:
        if len(_hits(row1, h, 0, ROW1_LAST)) != 1:
            raise SettingsLayoutError(f"設定・ログ: heading 「{h}」 is not unique in row 1")
    columns = {h: c + n for n, h in enumerate(STORE_CORE)}
    for h in STORE_DETAILS:
        if _hits(row1, h, 0, DETAIL_WINDOW[0]):
            raise SettingsLayoutError(f"設定・ログ: 「{h}」 is left of column V")
        found = _hits(row1, h, *DETAIL_WINDOW)
        if len(found) != 1:
            raise SettingsLayoutError(f"設定・ログ: 「{h}」 must appear exactly once in V1:AR1")
        columns[h] = found[0]
    order_col = c + len(STORE_CORE)
    order = _hits(row1, ORDER_HEADER)
    problem = ""
    if order and order != [order_col]:
        problem = (f"店舗表示順 heading must be in {column_letter(order_col)}1 only "
                   "(right of 取得状態)")
    elif not order and not _blank(_cell([row1], 0, order_col)):
        problem = f"{column_letter(order_col)}1 holds another heading than 店舗表示順"
    return {"kind": NEW, "columns": columns,
            "order_column": order_col if order == [order_col] else None,
            "store_first": c, "order_problem": problem}


def _log_heading_rows(rows: list, first_row: int) -> list[int]:
    return [n for n in range(first_row, len(rows) + 1)
            if [_text(v) for v in (list(rows[n - 1]) + [""] * LOG_WIDTH)[:LOG_WIDTH]] == LOG_HEADERS]


def _check_new_rows(facts: dict, rows: list, log_row: int) -> Located:
    located = Located(NEW, facts["columns"], facts["order_column"], log_row,
                      facts["store_first"], NEW_STORE_LAST_ROW, facts["order_problem"])
    c0 = facts["store_first"]
    width = len(STORE_CORE) + (0 if facts["order_problem"] else 1)
    separator = [_cell(rows, NEW_SEPARATOR_ROW - 1, c) for c in range(c0, c0 + width)]
    if any(not _blank(v) for v in separator):
        raise SettingsLayoutError(
            f"設定・ログ: row {NEW_SEPARATOR_ROW} ({column_letter(c0)}{NEW_SEPARATOR_ROW}:"
            f"{column_letter(c0 + len(STORE_CORE))}{NEW_SEPARATOR_ROW}) must stay empty; "
            f"the store table holds at most rows 2..{NEW_STORE_LAST_ROW}")
    return located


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
        hits = _log_heading_rows(rows, 1)
        if len(hits) != 1 or hits[0] < 3:
            raise SettingsLayoutError("run log heading row is missing or duplicated")
        return Located(OLD, facts["columns"], facts["order_column"], hits[0],
                       order_problem=facts["order_problem"])
    hits = _log_heading_rows(rows, NEW_LOG_FIRST_ROW)
    if len(hits) != 1:
        raise SettingsLayoutError(f"run log heading 「実行日時」 must appear once in A{NEW_LOG_FIRST_ROW}:F")
    return _check_new_rows(facts, rows, hits[0])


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


def _virtual(located: Located, row1: list, store: list, details: dict, log: list,
             log_first: int) -> SettingsRows:
    grid: list[list] = []
    managed_row1 = [v if located.is_managed(0, c) else "" for c, v in enumerate(row1)]
    _place(grid, 1, 0, [managed_row1])
    c0 = located.store_first
    width = len(STORE_CORE) + (0 if located.order_problem else 1)
    _place(grid, 2, c0, store[1:], rows=NEW_STORE_LAST_ROW - 1, width=width)
    for start, values in details.items():
        _place(grid, 2, start, values[1:], rows=NEW_STORE_LAST_ROW - 1)
    heading = located.log_row - log_first  # index in ``log``
    _place(grid, located.log_row, 0, log[heading:], width=LOG_WIDTH)
    while grid and all(_blank(v) for v in grid[-1]):
        grid.pop()
    out = SettingsRows(grid)
    out.located = located
    return out


def read_settings(client, last_row: int = DEFAULT_LAST_ROW) -> SettingsRows:
    """設定・ログ rows from A1 with only GitHub's blocks read (see module doc).

    Old layout: A1:U{last_row} (as before).  New layout: row 1 (A1:U1 and
    V1:AR1), the store table F1:L13, the details AG1:AJ12 and the run log
    A58:F{last_row}; every other cell is blank in the result.
    Raises ``SettingsLayoutError`` when the layout is ambiguous."""
    cached = getattr(client, _CACHE, None)
    if cached == OLD:
        rows = client.get_values(f"'{LOG_SHEET}'!A1:{column_letter(ROW1_LAST - 1)}{last_row}")
        if rows and [_text(v) for v in rows[0][:2]] == [STORE_HEADER, "取得ON/OFF"]:
            return _wrap_old(rows)
        del rows  # the layout changed since the last read: never used
    elif isinstance(cached, tuple):
        result = _read_new(client, last_row, cached)
        if result is not None:
            return result
    _forget(client)
    row1 = (client.get_values(f"'{LOG_SHEET}'!A1:{column_letter(ROW1_LAST - 1)}1") or [[]])[0]
    if [_text(v) for v in row1[:2]] == [STORE_HEADER, "取得ON/OFF"]:
        locate_row1(row1)
        rows = client.get_values(f"'{LOG_SHEET}'!A1:{column_letter(ROW1_LAST - 1)}{last_row}")
        result = _wrap_old(rows)
        _remember(client, OLD)
        return result
    row1 = (list(row1) + [""] * ROW1_LAST)[:ROW1_LAST]
    if _text(row1[0]) != LOG_PRIVATE_MARKER:
        locate_row1(row1)  # raises with the reason
        raise SettingsLayoutError("設定・ログ: layout unknown")
    window = (client.get_values(f"'{LOG_SHEET}'!{column_letter(DETAIL_WINDOW[0])}1:"
                                f"{column_letter(DETAIL_WINDOW[1] - 1)}1") or [[]])[0]
    facts = locate_row1(row1 + list(window))
    result = _read_new(client, last_row, _key(facts), facts=facts, row1=row1 + list(window))
    if result is None:
        raise SettingsLayoutError("設定・ログ changed while it was read; nothing written")
    return result


def _key(facts: dict) -> tuple:
    return (facts["store_first"], tuple(sorted(facts["columns"][h] for h in STORE_DETAILS)),
            len(STORE_CORE) + (0 if facts["order_problem"] else 1))


def _wrap_old(rows: list) -> SettingsRows:
    out = SettingsRows(rows)
    out.located = locate_grid(rows)
    return out


def _read_new(client, last_row: int, key: tuple, *, facts: dict | None = None,
              row1: list | None = None) -> SettingsRows | None:
    """One values:batchGet of the new layout's blocks at the positions
    ``key`` (store column, detail columns).  None if row 1 no longer puts
    them there (the caller locates again)."""
    store_first, detail_cols, store_width = key
    detail_runs = _runs(list(detail_cols))
    ranges = []
    if facts is None:
        ranges += [f"'{LOG_SHEET}'!A1:{column_letter(ROW1_LAST - 1)}1",
                   f"'{LOG_SHEET}'!{column_letter(DETAIL_WINDOW[0])}1:"
                   f"{column_letter(DETAIL_WINDOW[1] - 1)}1"]
    ranges.append(f"'{LOG_SHEET}'!{column_letter(store_first)}1:"
                  f"{column_letter(store_first + store_width - 1)}{NEW_SEPARATOR_ROW}")
    ranges += [f"'{LOG_SHEET}'!{column_letter(c0)}1:{column_letter(c1 - 1)}{NEW_STORE_LAST_ROW}"
               for c0, c1 in detail_runs]
    ranges.append(f"'{LOG_SHEET}'!A{NEW_LOG_FIRST_ROW}:{column_letter(LOG_WIDTH - 1)}{last_row}")
    got = client.batch_get_values(ranges)
    if facts is None:
        first = (list((got[0] or [[]])[0]) + [""] * ROW1_LAST)[:ROW1_LAST]
        if _text(first[0]) != LOG_PRIVATE_MARKER:
            return None
        row1 = first + list((got[1] or [[]])[0])
        try:
            facts = locate_row1(row1)
        except SettingsLayoutError:
            return None
        if facts["kind"] != NEW or _key(facts) != key:
            return None
        got = got[2:]
    store, details_values, log = got[0], got[1:1 + len(detail_runs)], got[-1]
    log_hits = _log_heading_rows(log, 1)
    if len(log_hits) != 1:
        raise SettingsLayoutError(f"run log heading 「実行日時」 must appear once in A{NEW_LOG_FIRST_ROW}:F")
    log_row = NEW_LOG_FIRST_ROW - 1 + log_hits[0]
    # Row 13 of the store columns, as read (store row 1 = sheet row 1).
    probe = [[]] * (NEW_SEPARATOR_ROW - 1) + [list(store[NEW_SEPARATOR_ROW - 1])
                                               if len(store) >= NEW_SEPARATOR_ROW else []]
    probe = [[""] * store_first + row for row in probe]
    located = _check_new_rows(facts, probe, log_row)
    _remember(client, key)
    details = {c0: values for (c0, _), values in zip(detail_runs, details_values)}
    return _virtual(located, row1, store, details, log, NEW_LOG_FIRST_ROW)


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


# --- backups: only the managed blocks ---------------------------------------------
# Cells of the new layout that are never GitHub's, whatever the headings say
# (0-based, half-open; None = to the end).  A backup whose managed blocks
# touch any of them is refused (``private_area.check_backup_file``).
NEW_LAYOUT_PRIVATE = (
    (0, 0, NEW_LOG_FIRST_ROW - 1, 5),               # A1:E57 当店買取設定・基準ショップ・率表・詳細設定
    (NEW_SEPARATOR_ROW - 1, 0, NEW_LOG_FIRST_ROW - 1, 12),  # A13:L57 (rate table under the store table)
    (NEW_SEPARATOR_ROW - 1, 32, None, 44),          # AG13:AR (option lists AH60:AM155 …)
    (0, 36, None, None),                            # AK.. (AS:CB helpers, memo trigger)
)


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


def backup_ranges(client, row_count: int) -> Located | None:
    """The new layout's located blocks for a backup of ``row_count`` rows,
    or None for the old layout (its private area is the columns from V,
    handled by ``private_area``).  Raises when the layout is ambiguous."""
    row1 = (client.get_values(f"'{LOG_SHEET}'!A1:{column_letter(ROW1_LAST - 1)}1") or [[]])[0]
    if [_text(v) for v in row1[:1]] == [STORE_HEADER]:
        return None
    return read_settings(client, row_count).located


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


def _a1_rect(range_a1: str) -> tuple:
    import re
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
