"""Register reviewed products into 商品マスタ: reproducible, idempotent, append-only.

Input: CSV files whose header is exactly ``MASTER_HEADERS`` (UTF-8, BOM
allowed), one row per product, 発売日 as ``YYYY/MM/DD`` or blank.

``plan`` only reads.  It refuses (ValueError) when

* a row is malformed (identity, label, status or date),
* a 商品ID already in the sheet has different content,
* a name, alias, normalized name or loose match key of a new product is
  also one of another product (existing or new) of the same game and kind,
  i.e. a listing could no longer be matched to exactly one product.

Rows whose 商品ID is already in the sheet with the same content count as
``already_present``, so a re-run appends nothing.

``register`` appends only the missing rows after the last row, writes the
release date as a Sheets date serial (blank stays blank), then reads the
sheet back and checks that every existing row is unchanged and the new rows
are exactly as planned.  Existing rows are never changed or reordered.

CLI (credentials as in pipeline.py: SPREADSHEET_ID, ACCESS_TOKEN)::

    python3 -m pokemon_box.master_import --plan a.csv b.csv
    python3 -m pokemon_box.master_import --register a.csv b.csv
"""
import argparse
import csv
import hashlib
import io
import json
import os
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

from .export import _master_lookup, product_id
from .normalize import normalize_name
from .release_dates import sheets_date_serial
from .sheet_schema import (MASTER_COLUMNS, MASTER_HEADERS, MASTER_SHEET, column_letter,
                           header_index, product_label)

STATUSES = ("確定", "要確認")
_DATE = re.compile(r"(\d{4})/(\d{2})/(\d{2})")


def read_csv(path) -> dict:
    """One CSV file: its rows (by internal key), row count and sha256."""
    path = Path(path)
    data = path.read_bytes()
    text = data.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    if header != MASTER_HEADERS:
        raise ValueError(f"{path.name}: header must be exactly the 商品マスタ headings")
    labels = {label: key for key, label in MASTER_COLUMNS.items()}
    rows = []
    for n, values in enumerate(reader, start=2):
        if not any(v.strip() for v in values):
            continue
        if len(values) != len(header):
            raise ValueError(f"{path.name} line {n}: {len(values)} cells, expected {len(header)}")
        rows.append({labels[h]: v for h, v in zip(header, values)})
    return {"file": path.name, "path": str(path), "rows": rows, "row_count": len(rows),
            "sha256": hashlib.sha256(data).hexdigest()}


def release_serial(text: str) -> int | str:
    """'YYYY/MM/DD' -> Sheets date serial; blank stays blank."""
    if text == "":
        return ""
    found = _DATE.fullmatch(text)
    if not found:
        raise ValueError(f"release date must be YYYY/MM/DD or blank: {text!r}")
    return sheets_date_serial(date(*map(int, found.groups())).isoformat())


def _check_row(row: dict, where: str) -> None:
    game, kind, name = row["game_type"], row["product_type"], row["normalized_name"]
    try:
        label = product_label(game, kind)
    except KeyError:
        raise ValueError(f"{where}: unsupported game/kind {game}/{kind}") from None
    if not row["display_name"].strip() or not name:
        raise ValueError(f"{where}: 商品名 and 正規化名 are required")
    if name != normalize_name(name):
        raise ValueError(f"{where}: 正規化名 is not normalized: {name!r}")
    if row["product_id"] != product_id(game, kind, name):
        raise ValueError(f"{where}: 商品ID does not match 正規化名: {row['product_id']}")
    if row["product_label"] != label:
        raise ValueError(f"{where}: 商品種別 must be {label}")
    if row["registration_status"] not in STATUSES:
        raise ValueError(f"{where}: 登録状態 must be one of {STATUSES}")
    release_serial(row["release_date"])


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _sheet_row(row: dict, header: list, indexes: dict) -> list:
    values = [""] * len(header)
    for key, index in indexes.items():
        values[index] = release_serial(row[key]) if key == "release_date" else row[key]
    return values


def _read_master(client) -> tuple[dict, list]:
    tabs = {s["properties"]["title"]: s["properties"] for s in client.metadata()["sheets"]}
    if MASTER_SHEET not in tabs:
        raise ValueError(f"required sheet is missing: {MASTER_SHEET}")
    props = tabs[MASTER_SHEET]
    grid = props["gridProperties"]
    rows = client.get_values(f"'{MASTER_SHEET}'!A1:{column_letter(grid['columnCount'] - 1)}"
                             f"{grid['rowCount']}")
    if not rows:
        raise ValueError(f"{MASTER_SHEET} is empty")
    width = len(rows[0])
    return props, [[_cell(v) for v in (r + [""] * width)[:width]] for r in rows]


def plan(client, csv_paths) -> dict:
    """Read-only: what ``register`` would append, or ValueError if unsafe."""
    files = [read_csv(p) for p in csv_paths]
    props, master = _read_master(client)
    header = master[0]
    indexes = header_index(header, MASTER_COLUMNS)
    existing = _master_lookup(master, indexes)[0]
    seen: dict[str, str] = {}
    to_append, present = [], []
    for f in files:
        f["appended"] = f["already_present"] = 0
        for n, row in enumerate(f["rows"], start=1):
            where = f"{f['file']} row {n}"
            _check_row(row, where)
            pid = row["product_id"]
            if pid in seen:
                raise ValueError(f"{where}: 商品ID {pid} is also in {seen[pid]}")
            seen[pid] = where
            values = _sheet_row(row, header, indexes)
            if pid in existing:
                if [_cell(v) for v in existing[pid]] != values:
                    diff = [header[i] for i, (a, b) in enumerate(zip(existing[pid], values))
                            if _cell(a) != b]
                    raise ValueError(f"{where}: 商品ID {pid} already exists with different "
                                     f"content ({', '.join(diff)})")
                present.append(pid)
                f["already_present"] += 1
            else:
                to_append.append(values)
                f["appended"] += 1

    # Collisions: the lookup publish_prices uses, over existing + new rows.
    new_ids = {values[indexes["product_id"]] for values in to_append}
    _, by_name, by_key = _master_lookup([header, *master[1:], *to_append], indexes)
    names = {values[indexes["product_id"]]: values[indexes["display_name"]]
             for values in [*master[1:], *to_append] if values[indexes["product_id"]]}
    collisions = []
    for kind, table in (("名前・別名", by_name), ("照合キー", by_key)):
        for (game, product_type, text), pids in sorted(table.items()):
            if len(pids) > 1 and pids & new_ids:
                collisions.append(f"{game}/{product_type} {kind}「{text}」: " +
                                  " / ".join(sorted(f"{names[p]}（{p}）" for p in pids)))
    if collisions:
        raise ValueError("name collision with another product:\n" + "\n".join(collisions))
    return {"sheet": MASTER_SHEET, "existing_rows": len(master) - 1,
            "append": to_append, "_master": master,
            "appended": len(to_append), "already_present": len(present),
            "manifest": [{k: f[k] for k in ("file", "row_count", "sha256", "appended",
                                            "already_present")} for f in files],
            "status_counts": _status_counts(files)}


def _status_counts(files) -> dict:
    counts = {}
    for f in files:
        c = defaultdict(int)
        for row in f["rows"]:
            c[row["registration_status"]] += 1
        counts[f["file"]] = dict(c)
    return counts


def register(client, csv_paths) -> dict:
    """Append only the missing rows, then verify by reading the sheet back."""
    result = plan(client, csv_paths)
    rows = result.pop("append")
    planned = result.pop("_master")
    if not rows:
        result["verified"] = True
        return result
    props, before = _read_master(client)
    if before != planned:
        raise RuntimeError("商品マスタ changed while planning; run again")
    header = before[0]
    indexes = header_index(header, MASTER_COLUMNS)
    first = len(before) + 1          # 1-based sheet row after the last used row
    last = first + len(rows) - 1
    grid = props["gridProperties"]
    if last > grid["rowCount"]:
        client.batch_update([{"appendDimension": {
            "sheetId": props["sheetId"], "dimension": "ROWS",
            "length": last - grid["rowCount"]}}])
    client.batch_update_values([{
        "range": f"'{MASTER_SHEET}'!A{first}:{column_letter(len(header) - 1)}{last}",
        "values": rows}])
    column = indexes["release_date"]
    client.batch_update([{"repeatCell": {
        "range": {"sheetId": props["sheetId"], "startRowIndex": first - 1,
                  "endRowIndex": last, "startColumnIndex": column,
                  "endColumnIndex": column + 1},
        "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE",
                                                        "pattern": "yyyy/mm/dd"}}},
        "fields": "userEnteredFormat.numberFormat"}}])
    _, after = _read_master(client)
    if after[:len(before)] != before:
        raise RuntimeError("商品マスタ readback: an existing row changed")
    if after[len(before):] != rows:
        raise RuntimeError("商品マスタ readback: appended rows differ from the plan")
    check = plan(client, csv_paths)
    check.pop("_master")
    if check["appended"] or check["already_present"] != result["appended"] + result["already_present"]:
        raise RuntimeError("商品マスタ readback: a re-run would still append rows")
    result.update({"verified": True, "rows": [first, last]})
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Register reviewed products into 商品マスタ")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="read only: show what would be added")
    mode.add_argument("--register", action="store_true", help="append the missing rows")
    parser.add_argument("csv", nargs="+", type=Path)
    args = parser.parse_args(argv)
    from .sheets import SheetsClient

    client = SheetsClient(os.environ["SPREADSHEET_ID"].strip(), os.environ["ACCESS_TOKEN"])
    try:
        result = (register if args.register else plan)(client, args.csv)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=1))
        return 1
    result.pop("append", None)
    result.pop("_master", None)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
