"""Test helper: turn an old-layout 設定・ログ grid into the stage-6 layout.

New layout (stage 6): A1 「当店買取設定」, private settings in
A1:K57 around the store table F1:K12 (L 店舗表示順), store details
AG1:AJ12, システム設定 from M1, run log heading at A61, private option lists
AH60:AM155 and helper formulas AS:CB.  Every private cell holds a text with
``SECRET`` (or a formula mentioning it) so tests can prove it never leaves.
"""
from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.sheet_schema import LOG_HEADERS, LOG_SHEET, SETTINGS_HEADERS, column_letter

SECRET = "SECRET"
LOG_ROW = 61
WIDTH = 80  # A..CB


def _col(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def private_cells():
    """{(row0, col): value} of the private blocks (values and formulas)."""
    out = {}

    def put(a1, value):
        letters = "".join(ch for ch in a1 if ch.isalpha())
        out[(int(a1[len(letters):]) - 1, _col(letters))] = value
    for c in "BCDE":
        put(f"{c}1", f"{SECRET}-見出し{c}1")  # row 1 of the private settings
    for c in ("V", "W", "X", "Y", "Z", "AA", "AB", "AC", "AD", "AE", "AF",
              "AK", "AL", "AM", "AN", "AO", "AP", "AQ", "AR"):
        put(f"{c}1", f"{SECRET}-1行目{c}")
    for r in range(58, 61):
        for c in "ABCDEF":
            put(f"{c}{r}", f"{SECRET}-ログ上{c}{r}")
    put("B2", f"{SECRET}-買取モード-標準")
    for r in range(3, 6):
        put(f"B{r}", f"{SECRET}-基準ショップ{r}")
        put(f"C{r}", f"{SECRET}-理由{r}")
    for r in range(7, 13):
        for c in "ABCD":
            put(f"{c}{r}", f"={SECRET}_使用中!{c}{r}")
    put("A14", f"{SECRET}-価格帯別設定")
    for r in range(15, 36):
        for c in "ABCDEFGHIJK":
            put(f"{c}{r}", f"{SECRET}-率{c}{r}")
    for r in range(37, 43):
        put(f"A{r}", f"{SECRET}-状態{r}")
        put(f"B{r}", 0.111)  # a dummy number (no real rate)
    for r in range(44, 58):
        for c in "ABC":
            put(f"{c}{r}", f"{SECRET}-詳細{c}{r}")
    for r in range(60, 156):
        for c in ("AH", "AI", "AJ", "AK", "AL", "AM"):
            put(f"{c}{r}", f"{SECRET}-選択肢{c}{r}")
    put("AS1", f"{SECRET}-メモ更新検知")
    put("AS2", f"=NOW()&\"{SECRET}\"")
    for r in range(1, 40):
        for c in ("AT", "BA", "CB"):
            put(f"{c}{r}", f"={SECRET}_内訳!{c}{r}")
    return out


def convert(old_rows, *, log_row=LOG_ROW):
    """The new-layout grid of an old-layout 設定・ログ grid (store rows A..J,
    K 店舗表示順 if present, row-1 settings from L on, run log)."""
    header = [str(v) for v in old_rows[0]]
    old_log = next(n for n, r in enumerate(old_rows) if [str(v) for v in r[:6]] == LOG_HEADERS)
    grid = [[""] * WIDTH for _ in range(max(log_row + len(old_rows) - old_log, 160))]
    for (r, c), value in private_cells().items():
        grid[r][c] = value
    grid[0][0] = "当店買取設定"
    order = header.index("店舗表示順") if "店舗表示順" in header else None
    details = {h: _col("AG") + n for n, h in enumerate(SETTINGS_HEADERS[6:])}
    for r, row in enumerate(old_rows[:old_log]):
        row = list(row) + [""] * 12
        if r >= 12:
            if any(v not in ("", None) for v in row[:11]):
                raise ValueError("too many store rows for the new layout")
            continue
        for c, h in enumerate(SETTINGS_HEADERS[:6]):
            grid[r][5 + c] = row[c]
        for c, h in enumerate(SETTINGS_HEADERS[6:]):
            grid[r][details[h]] = row[6 + c]
        if order is not None:
            grid[r][11] = row[order]
        elif r == 0:
            grid[0][11] = "店舗表示順"  # the stage-6 sheet always has it
        elif row[0] not in ("", None):
            grid[r][11] = r  # the stores' current order (nothing moves)
    # Row-1 system settings: everything right of the store table / order,
    # moved to start at M1.
    extra = [v for c, v in enumerate(old_rows[0]) if c >= len(SETTINGS_HEADERS) and c != order]
    while extra and extra[0] in ("", None):
        extra = extra[1:]
    for n, value in enumerate(extra[:9]):
        grid[0][12 + n] = value
    # The stage-6 sheet has every システム設定 (M1 表示順, P1 新商品検知,
    # R1 商品マスタ自動登録, T1 自動登録の承認); missing ones get their defaults.
    for col, heading, value in ((12, "表示順", "発売日が新しい順"), (15, "新商品検知", "OFF"),
                                (17, "商品マスタ自動登録", "OFF"), (19, "自動登録の承認", "")):
        if heading not in grid[0][12:21]:
            if grid[0][col] not in ("", None) or grid[0][col + 1] not in ("", None):
                raise ValueError(f"row 1 of the old sheet does not fit the stage-6 settings")
            grid[0][col], grid[0][col + 1] = heading, value
    for n, row in enumerate(old_rows[old_log:]):
        for c in range(6):
            grid[log_row - 1 + n][c] = row[c] if c < len(row) else ""
    return grid


def new_layout(client: MemorySheets, **kwargs) -> MemorySheets:
    """Convert ``client``'s 設定・ログ in place (returns the client)."""
    grid = convert(client.grids[LOG_SHEET], **kwargs)
    client.grids[LOG_SHEET] = grid
    client.column_counts[LOG_SHEET] = WIDTH
    client.row_counts[LOG_SHEET] = max(client.row_counts[LOG_SHEET], len(grid), 1200)
    return client


def private_snapshot(client):
    grid = client.grids[LOG_SHEET]
    return {(r, c): (grid[r][c] if r < len(grid) and c < len(grid[r]) else "")
            for (r, c) in private_cells()}


class ReadSpy:
    """Records every range read from 設定・ログ (get_values / batch_get_values)."""

    def __init__(self, client):
        self.ranges = []
        for name in ("get_values", "batch_get_values"):
            original = getattr(client, name)

            def spy(*a, _o=original, _n=name, **k):
                ranges = a[0] if _n == "batch_get_values" else [a[0]]
                self.ranges += [r for r in ranges if LOG_SHEET in r]
                return _o(*a, **k)
            setattr(client, name, spy)

    def cells(self, row_count=1200):
        """Every (row0, col) of 設定・ログ that was read."""
        from pokemon_box.memory_sheets import _parse_range
        out = set()
        for r in self.ranges:
            _, r1, c1, r2, c2 = _parse_range(r)
            r2 = row_count - 1 if r2 is None else r2
            for row in range(r1, r2 + 1):
                for col in range(c1, c2 + 1):
                    out.add((row, col))
        return out


def letter(c):
    return column_letter(c)
