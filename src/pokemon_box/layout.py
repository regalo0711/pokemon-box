"""Sheet layout: the 最終更新 display under 商品名, and column widths.

最終更新 display
----------------
Each comparison sheet shows, under its 商品名 heading::

    商品名
    最終更新：2026/12/12 20:04（一部店舗未更新）

The value of A1 stays exactly 「商品名」.  Every program (and the workflow's
connection test) finds columns by their exact headings, so the time is shown
through A1's text number format (``@"…"`` displays the cell text followed by
the literal) plus a cell note with the details.  Values, row 1, the row
structure, product IDs, store order, migrate, backup/restore and sorting are
therefore unaffected.

The time is the moment that category's prices were written to the sheet
(after ``publish_prices`` returned, i.e. after its read-back check), in JST.
It is set only when at least one store's prices of that category were
written; a failed or skipped category keeps the previous display.  Dry runs,
sort_only (apply-display-order) and the width operation never change it.

Column widths
-------------
Widths are applied only by :func:`apply_layout` (``--mode apply-layout``, a
manual operation that collects no prices) and by the one-time setup steps
(migration, category sheet creation).  Scheduled runs never send a width, so
widths changed by staff are kept.  Widths are set per heading, so they follow
the columns wherever 店舗表示順 has moved them; moving columns
(moveDimension) carries each column's width with it.  Hidden internal
columns, frozen panes and conditional formats are never touched.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .sheet_schema import (LOG_SHEET, MASTER_COLUMNS, MASTER_SHEET, SETTINGS_HEADERS,
                           SORT_SETTING_HEADER, SPECS, ComparisonSpec, column_letter)
from .models import FetchStatus
from .shops import SHOP_BY_ID

UPDATED_LABEL = "最終更新："
COLOUR_LEGEND = ("店舗の価格の色：黄色＝前回の価格（今回の一覧になし・取得OFF）、"
                 "赤＝取得失敗（前回の価格）。どちらも最高値に含めません。"
                 "薄い緑・太字＝その商品・状態の最高値（同額はすべて）。"
                 "理由は非表示の「店舗名・第1異常理由」などの列に文字で入っています。")
PARTIAL_LABEL = "（一部店舗未更新）"
_JST = ZoneInfo("Asia/Tokyo")


# ---------------------------------------------------------------- 最終更新

def updated_line(at: datetime, partial: bool) -> str:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("update time needs a timezone")
    text = UPDATED_LABEL + at.astimezone(_JST).strftime("%Y/%m/%d %H:%M")
    return text + (PARTIAL_LABEL if partial else "")


def store_outcome(runs, summary: dict | None, extra_failed=()) -> tuple[list[str], list[str]]:
    """(stores whose prices were written, stores not (fully) updated) of one
    category publish.  A store with any failed price group, a contained
    collector error, or a crash counts as not updated."""
    errors = set((summary or {}).get("store_errors", {}))
    updated, missing = [], []
    for run in runs:
        label = SHOP_BY_ID[run.shop_id].label
        if label in errors:
            missing.append(label)
            continue
        # Only error records (nothing usable) is not an update (audit M3).
        fresh = [r for r in run.records if r.status != FetchStatus.ERROR]
        if fresh:
            updated.append(label)
        if run.failures or (run.records and not fresh):
            missing.append(label)
    missing += [label for label in extra_failed if label not in missing]
    return updated, missing


def updated_request(sheet_id: int, at: datetime, missing: list[str], *,
                    line_break: bool = True) -> dict:
    """One repeatCell on A1: display format and note only; the value is not sent."""
    line = updated_line(at, bool(missing))
    separator = "\n" if line_break else "　"
    note = [line + "（日本時間）",
            "このカテゴリの価格をシートに書き込んだ時刻です。"]
    if missing:
        note.append("未更新の店舗：" + "、".join(missing) + "（前回の価格を残しています）")
    # E10: the colours are also explained in text (the reason of each cell is
    # in the hidden 異常理由 column of the store).
    note.append(COLOUR_LEGEND)
    return {"repeatCell": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                  "startColumnIndex": 0, "endColumnIndex": 1},
        "cell": {"userEnteredFormat": {
                     "numberFormat": {"type": "TEXT", "pattern": f'@"{separator}{line}"'},
                     "wrapStrategy": "WRAP"},
                 "note": "\n".join(note)},
        "fields": "userEnteredFormat.numberFormat,userEnteredFormat.wrapStrategy,note"}}


def stamp_updated(client, stamps: dict[str, tuple[datetime, list[str]]],
                  props: dict | None = None) -> list[str]:
    """Show the update time on each written sheet ({sheet: (time, missing)}).

    One batchUpdate for all sheets.  Never raises: the prices are already
    written, so a display failure is only returned as a warning."""
    if not stamps:
        return []
    try:
        if props is None:
            props = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
        ids = {title: p["sheetId"] for title, p in props.items()}
        stamps = {sheet: v for sheet, v in stamps.items() if sheet in ids}
        if not stamps:
            return []
        try:
            client.batch_update([updated_request(ids[s], at, missing)
                                 for s, (at, missing) in stamps.items()])
        except Exception:
            # Fallback if a line break is refused in the format: one line.
            client.batch_update([updated_request(ids[s], at, missing, line_break=False)
                                 for s, (at, missing) in stamps.items()])
        return []
    except Exception as exc:
        return [f"最終更新の表示を更新できません: {type(exc).__name__}: {exc}"]


# ---------------------------------------------------------------- widths

NAME_WIDTHS = {"box": 300, "pokemon_sets": 400, "one_piece_box": 320}
PRICE_WIDTH = 120     # 「9,999,999」 fits; long headings wrap in row 1
COMPARISON_OTHER_WIDTHS = {"product_label": 150, "release_date": 100, "updated_at": 130}
MASTER_WIDTHS = {
    "display_name": 400, "product_label": 150, "release_date": 100, "aliases": 260,
    "registration_status": 90, "notes": 300, "product_id": 190, "normalized_name": 260,
    "game_type": 120, "product_type": 120, "release_source_url": 260, "official_name": 360}
# 設定・ログ: rows 2–8 are the store settings, the run log (実行日時, 店舗, 種別,
# 状態, 件数, 詳細) shares columns A–F below them, so both uses are covered.
SETTINGS_WIDTHS = {
    "店舗": 140,               # also 実行日時「2026-12-12 20:04」
    "取得ON/OFF": 100,         # also 店舗「だるま長野」「全店舗」
    "シュリンクあり件数": 150,  # also 種別「カテゴリ反映停止」
    "シュリンクなし件数": 130,  # also 状態
    "最終更新日時": 140,        # also 件数
    "取得状態": 420,           # also 詳細 (long run-log text)
    "件数急減閾値": 110,
    "件数急減警告": 280,
    "エラー詳細": 320,
    "備考": 240,
    "店舗表示順": 100,
}
SORT_LABEL_WIDTH, SORT_VALUE_WIDTH = 80, 180  # 表示順 | 最高買取価格が高い順


def _width(sheet_id: int, column: int, pixels: int) -> dict:
    return {"updateDimensionProperties": {
        "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                  "startIndex": column, "endIndex": column + 1},
        "properties": {"pixelSize": pixels}, "fields": "pixelSize"}}


def _wrap(sheet_id: int, column: int | None, *, start_row: int = 0,
          end_row: int | None = None) -> dict:
    rng = {"sheetId": sheet_id, "startRowIndex": start_row}
    if end_row is not None:
        rng["endRowIndex"] = end_row
    if column is not None:
        rng.update(startColumnIndex=column, endColumnIndex=column + 1)
    return {"repeatCell": {"range": rng, "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                           "fields": "userEnteredFormat.wrapStrategy"}}


def comparison_widths(spec: ComparisonSpec, header: list) -> dict[int, int]:
    """{column: px} for the visible columns of one comparison sheet, by heading."""
    position = {str(h): c for c, h in enumerate(header)}
    out = {position[spec.columns["display_name"]]: NAME_WIDTHS[spec.key]}
    for field in spec.price_fields:
        out[position[spec.columns[field]]] = PRICE_WIDTH
    for heading in spec.own_headings:  # 当店買取 (v2): width only, never a value
        if heading in position:
            out[position[heading]] = PRICE_WIDTH
    for field, pixels in COMPARISON_OTHER_WIDTHS.items():
        out[position[spec.columns[field]]] = pixels
    return out


def settings_widths(row1: list) -> dict[int, int]:
    position = {str(h).strip(): c for c, h in enumerate(row1) if str(h).strip()}
    out = {position[h]: px for h, px in SETTINGS_WIDTHS.items() if h in position}
    if SORT_SETTING_HEADER in position:
        out[position[SORT_SETTING_HEADER]] = SORT_LABEL_WIDTH
        out[position[SORT_SETTING_HEADER] + 1] = SORT_VALUE_WIDTH
    return out


def layout_requests(client) -> tuple[list[dict], dict]:
    """Width and wrap requests for every sheet that exists, and a summary."""
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    requests, summary = [], {}

    def row1(name):
        width = tabs[name]["gridProperties"]["columnCount"]
        rows = client.get_values(f"'{name}'!A1:{column_letter(width - 1)}1")
        return [str(v) for v in (rows[0] if rows else [])]

    for spec in SPECS:
        if spec.sheet not in tabs:
            continue
        header = row1(spec.sheet)
        if spec.store_order_of(header) is None:
            raise ValueError(f"{spec.sheet}: headings are not the expected layout; not changed")
        sid = tabs[spec.sheet]["sheetId"]
        # Hidden columns (v2: 最高値, 商品種別 … on the right) keep their widths.
        hidden = _hidden_columns(client, spec.sheet)
        widths = {c: px for c, px in comparison_widths(spec, header).items() if c not in hidden}
        requests += [_width(sid, c, px) for c, px in sorted(widths.items())]
        # Long names wrap; long price headings wrap in row 1 (nothing else).
        requests.append(_wrap(sid, header.index(spec.columns["display_name"]), start_row=1))
        requests.append(_wrap(sid, None, end_row=1))
        summary[spec.sheet] = {header[c]: px for c, px in sorted(widths.items())}
    if MASTER_SHEET in tabs:
        header = row1(MASTER_SHEET)
        sid = tabs[MASTER_SHEET]["sheetId"]
        widths = {header.index(MASTER_COLUMNS[k]): px for k, px in MASTER_WIDTHS.items()
                  if MASTER_COLUMNS[k] in header}
        hidden = _hidden_columns(client, MASTER_SHEET)
        widths = {c: px for c, px in widths.items() if c not in hidden}
        requests += [_width(sid, c, px) for c, px in sorted(widths.items())]
        if MASTER_COLUMNS["display_name"] in header:
            requests.append(_wrap(sid, header.index(MASTER_COLUMNS["display_name"]), start_row=1))
        summary[MASTER_SHEET] = {header[c]: px for c, px in sorted(widths.items())}
    if LOG_SHEET in tabs:
        from .settings_layout import NEW, read_settings
        # Only GitHub's blocks are read (never the private settings).  In the
        # new layout the columns are shared with the operator's private
        # settings, so their widths are the operator's: not changed here.
        rows = read_settings(client)
        if rows.located.kind == NEW:
            summary[LOG_SHEET] = {"skipped": "新レイアウト：列幅は当店側の設定に合わせるため変更しません"}
            return requests, summary
        header = [str(v) for v in (rows[0] if rows else [])]
        if header[:len(SETTINGS_HEADERS)] != SETTINGS_HEADERS:
            raise ValueError(f"{LOG_SHEET}: headings are not the expected layout; not changed")
        sid = tabs[LOG_SHEET]["sheetId"]
        widths = settings_widths(header)
        requests += [_width(sid, c, px) for c, px in sorted(widths.items())]
        summary[LOG_SHEET] = {column_letter(c): px for c, px in sorted(widths.items())}
    return requests, summary


def _hidden_columns(client, name: str) -> set[int]:
    try:
        sheet = client.get_structure([name])["sheets"][0]
    except Exception:
        return set()
    meta = (sheet.get("data") or [{}])[0].get("columnMetadata", [])
    return {c for c, m in enumerate(meta) if m.get("hiddenByUser")}


def apply_layout(client) -> dict:
    """Manual 表示調整: set the column widths and wraps of every sheet.

    Collects no prices and writes no values; one batchUpdate."""
    requests, summary = layout_requests(client)
    if requests:
        client.batch_update(requests)
    return {"requests": len(requests), "widths": summary}
