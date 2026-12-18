"""Read-only rehearsal of the multi-store migration and publish.

The official workbook is read once into a full in-memory copy (values,
formulas, layout, conditional formats, validation).  Everything after that —
migration, store collection and publish, restore and re-migration — runs on
the copy only.  Stores listed in ``enable`` are switched ON in the copy, never
in the official sheet.  The report lists what the user needs to approve the
real migration.
"""
from .backup import create_backup
from .memory_sheets import MemorySheets
from .migration import migrate, plan
from .pipeline import run_all
from .restore import compare, plan_restore, restore
from .export import resolve_sort_setting


def sort_setting_value(client) -> str:
    """表示順 as a publish would use it: an invalid M1 is reported with the
    fallback (never raises, like publish-all)."""
    sort = resolve_sort_setting(client)
    return sort["order"] if not sort["warning"] else f"{sort['order']}（M1不正のため代替）"
from .sheet_logging import _log_header_row, read_layout
from .sheet_schema import (BOX_SPEC, COMPARISON_COLUMNS, COMPARISON_SHEET, LOG_SHEET,
                           MASTER_SHEET, SETTINGS_HEADERS, column_letter, is_sheet_owned, shop_key)
from .shops import GROUP_PREFIXES, SHOPS


def _rows(client, name):
    grid = client.get_values(f"'{name}'!A1:{column_letter(client.column_counts[name] - 1)}"
                             f"{client.row_counts[name]}")
    header = [str(h) for h in grid[0]]
    # 当店買取 (sheet-owned) values never enter the report.
    return header, [{h: (r[i] if i < len(r) else "") for i, h in enumerate(header)
                     if h and not is_sheet_owned(h)}
                    for r in grid[1:] if any(v not in ("", None) for v in r)]


def _by_id(client):
    _, rows = _rows(client, COMPARISON_SHEET)
    return {r["商品ID"]: r for r in rows}


def _diff(before: dict, after: dict, headings=None) -> list[dict]:
    out = []
    for pid, old in before.items():
        new = after.get(pid)
        if new is None:
            out.append({"product_id": pid, "problem": "row missing"})
            continue
        for h, v in old.items():
            if (headings is None or h in headings) and new.get(h, "") != v:
                out.append({"product_id": pid, "heading": h, "before": v, "after": new.get(h, "")})
    return out


def _price_columns():
    return [(shop, prefix, COMPARISON_COLUMNS[shop_key(shop.shop_id, prefix, "price")],
             COMPARISON_COLUMNS[shop_key(shop.shop_id, prefix, "status")])
            for shop in SHOPS for prefix, _, _ in GROUP_PREFIXES]


def _check_summaries(rows) -> tuple[list[dict], list[dict]]:
    """Recompute 最高値 from success cells and return samples and mismatches."""
    samples, wrong = [], []
    for row in rows:
        for prefix, _, visible in GROUP_PREFIXES:
            prices = {shop.label: row[price] for shop, p, price, status in _price_columns()
                      if p == prefix and row.get(status) == "success"
                      and isinstance(row.get(price), (int, float)) and row[price] > 0}
            want_high = max(prices.values()) if prices else ""
            got_high = row[COMPARISON_COLUMNS[f"{prefix}_highest"]]
            entry = {"商品名": row["商品名"], "区分": visible, "店舗価格": prices,
                     "最高値": got_high}
            if got_high != want_high:
                wrong.append(entry | {"期待値": want_high})
            elif len(prices) >= 3 and len(samples) < 6:
                samples.append(entry)
    return samples, wrong


def _release_order_ok(rows) -> bool:
    dates = [r["発売日"] for r in rows]
    present = [d for d in dates if isinstance(d, (int, float))]
    blanks_last = all(not isinstance(d, (int, float)) for d in dates[len(present):])
    return present == sorted(present, reverse=True) and blanks_last


def _category_report(memory, result) -> dict:
    """What each added sheet would show (rows, prices per store, summaries)."""
    from .sheet_schema import SPEC_BY_KEY
    out = {}
    for key, summary in (result.get("categories") or {}).items():
        spec = SPEC_BY_KEY[key]
        entry = {"sheet": spec.sheet, **{k: v for k, v in summary.items()
                                         if k in ("records", "products", "new_products",
                                                  "matched", "unmatched", "ambiguous",
                                                  "store_errors", "error", "skipped")}}
        if spec.sheet in memory.grids:
            header, rows = _rows(memory, spec.sheet)
            entry["columns"] = len(header)
            entry["headings_ok"] = spec.store_order_of(header) is not None
            entry["rows"] = len(rows)
            entry["hidden_from"] = min(memory.meta[spec.sheet]["hidden_columns"], default=None)
            prices = {}
            for shop in SHOPS:
                for prefix, _, visible in spec.groups:
                    heading = spec.columns[shop_key(shop.shop_id, prefix, "price")]
                    n = sum(1 for r in rows if r.get(heading) not in ("", None))
                    if n:
                        prices[heading] = n
            entry["prices"] = prices
        out[key] = entry
    return out


def rehearse(live, *, enable=("masai", "lounge"), factory=None, raw_dir=None,
             run_info=None, categories=(), category_factory=None,
             official_check: str = "off", official_fetchers=None) -> dict:
    document = create_backup(live)              # the only access to the official sheet
    memory = MemorySheets.from_backup(document["backup"])
    report = {"source_title": document["backup"]["title"],
              "before": {"comparison_columns": memory.column_counts[COMPARISON_SHEET],
                         "products": len(_by_id(memory))}}

    before_ids = _by_id(memory)
    _, before_master = _rows(memory, MASTER_SHEET)
    def new_layout():
        first = memory.grids[LOG_SHEET][0] if memory.grids[LOG_SHEET] else []
        return not first or str(first[0]).strip() != "店舗"

    def log_rows():
        if new_layout():  # only GitHub's blocks (settings_layout)
            rows = read_layout(memory)["rows"]
        else:
            rows = memory.get_values(f"'{LOG_SHEET}'!A1:F{memory.row_counts[LOG_SHEET]}")
        return [r[:6] for r in rows[_log_header_row(rows):] if r]

    def store_rows():
        if new_layout():
            layout = read_layout(memory)
            return [[row[layout["columns"][h]] for h in SETTINGS_HEADERS]
                    for _, row in layout["stores"].values()]
        rows = memory.get_values(f"'{LOG_SHEET}'!A1:J{memory.row_counts[LOG_SHEET]}")
        return [r for r in rows[1:_log_header_row(rows) - 1] if r and r[0]]

    log_before, stores_before = log_rows(), store_rows()
    sort_before = sort_setting_value(memory)

    report["plan"] = plan(memory)
    migrate(memory, enable_stores=tuple(enable))
    header = memory.grids[COMPARISON_SHEET][0]
    found = BOX_SPEC.layout_of(header)
    visible = min(memory.meta[COMPARISON_SHEET]["hidden_columns"], default=len(header))
    report["after_migration"] = {
        "headings_match_spec": found is not None,
        "layout": found[0] if found else None,  # v1 until migrate-v2
        "columns": len(header),
        "visible": {column_letter(i): h for i, h in enumerate(header[:visible])},
        "hidden": f"{column_letter(visible)}..{column_letter(len(header) - 1)}",
        "all_headings": header,
        "existing_value_changes": _diff(before_ids, _by_id(memory)),
        "master_unchanged": _rows(memory, MASTER_SHEET)[1] == before_master,
        "store_rows_before": stores_before,
        "store_rows_after": store_rows(),
        "run_log_kept": log_rows() == log_before,
        "run_log_rows": len(log_before),
        "sort_setting": [sort_before, sort_setting_value(memory)],
        "conditional_rules": len(memory.meta[COMPARISON_SHEET]["rules"]),
    }

    kwargs = {"factory": factory} if factory else {}
    if categories:
        # The category sheets are created in the in-memory copy only.
        from .category_sheets import add_category_sheets
        report["category_sheets"] = add_category_sheets(memory)
        kwargs.update(categories=tuple(categories), category_factory=category_factory)
    if official_check != "off":
        # Only "preview" here: the official check on the in-memory copy, which
        # never writes 商品マスタ (and the live sheet is never written at all).
        if official_check != "preview":
            raise ValueError("dry-run runs the official check only as preview")
        kwargs.update(official_check="preview", official_fetchers=official_fetchers)
    result = run_all(memory, raw_dir=raw_dir, run_info=run_info, **kwargs)
    if official_check != "off":
        report["official_check"] = result.get("official")
    if categories:
        report["categories"] = _category_report(memory, result)
    publish = result["publish"] or {}
    after_ids = _by_id(memory)
    _, master_after = _rows(memory, MASTER_SHEET)
    old_master = {r["商品ID"]: r for r in before_master}
    homura_prices = [COMPARISON_COLUMNS[shop_key("homura", p, "price")] for p, _, _ in GROUP_PREFIXES]
    samples, wrong = _check_summaries(list(after_ids.values()))
    def lounge(prefix, field):
        return COMPARISON_COLUMNS[shop_key("lounge", prefix, field)]
    lounge_rows = list(after_ids.values())
    report["publish"] = {
        "stores": result["stores"],
        "matched": publish.get("matched"),
        "unmatched": publish.get("unmatched"),
        "ambiguous": publish.get("ambiguous"),
        "store_errors": publish.get("store_errors"),
        "products_after": len(after_ids),
        "existing_master_rows_changed": [pid for pid, row in old_master.items()
                                         if {h: v for h, v in row.items()} !=
                                         next((r for r in master_after if r["商品ID"] == pid), None)],
        "new_master_rows": [r["商品名"] for r in master_after if r["商品ID"] not in old_master],
        "homura_price_updates": _diff(before_ids, after_ids, homura_prices),
        "summary_samples": samples,
        "summary_mismatches": wrong,
        # Approved rule: plain 「未開封」 → first group, 「シュリンクなし」 → second.
        "lounge_first_prices_published": sum(1 for r in lounge_rows
                                             if r.get(lounge("first", "price")) not in ("", None)),
        "lounge_first_raw_conditions": sorted({str(r.get(lounge("first", "raw_condition")))
                                               for r in lounge_rows
                                               if r.get(lounge("first", "status")) == "success"}),
        "lounge_second_raw_conditions": sorted({str(r.get(lounge("second", "raw_condition")))
                                                for r in lounge_rows
                                                if r.get(lounge("second", "status")) == "success"}),
        "release_order_ok": _release_order_ok(_rows(memory, COMPARISON_SHEET)[1]),
        "sort_setting": sort_setting_value(memory),
        "store_rows": store_rows(),
        "run_log_old_rows_kept": log_rows()[:len(log_before)] == log_before,
    }

    steps = plan_restore(memory, document)
    report["restore"] = {
        "delete_columns": {k: len(v) for k, v in steps["delete_columns"].items()},
        "delete_rows": steps["delete_rows"],
        "migration_cells": steps["migration_cells"],
        "changes_after_backup": len(steps["changes"]),
    }
    try:
        restore(memory, document)
        report["restore"]["refused_without_discard"] = False
    except Exception as exc:  # expected: published prices are changes
        report["restore"]["refused_without_discard"] = type(exc).__name__
    restore(memory, document, discard_changes=True)
    report["restore"]["differences_after_restore"] = compare(
        document["backup"], create_backup(memory)["backup"])
    migrate(memory)
    report["restore"]["remigrated_headings_match_spec"] = (
        BOX_SPEC.store_order_of(memory.grids[COMPARISON_SHEET][0]) is not None)
    report["official_sheet_writes"] = 0  # the live client is only read above
    return report
