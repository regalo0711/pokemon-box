"""Save what every store published, before and after matching.

Two stages, kept apart:

* ``save_collected`` runs right after collection, before 商品マスタ matching,
  aggregation or any sheet write.  It stores every listing exactly as the
  store published it (name and price unchanged), its classification and the
  collector's judgement, plus scope failures and crashes.  Whatever was
  collected is saved even when a store or the later publish fails.
* ``save_matched`` runs after matching and stores, per record, the product
  ID, how it was matched, whether its price is compared and why not.

CSV files are UTF-8 with BOM so Excel and Google Sheets open them directly.
No credentials, tokens or spreadsheet IDs are written.
"""
import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from collectors.common import (ONE_PIECE_BOX, SPECIAL_BOX, SPECIAL_SET, START_DECK,
                               STARTER_SET, TARGET_BOX, RawListing)

from .shops import SHOP_BY_ID

# Categories with a comparison sheet; anything else is excluded on purpose.
COMPARED_CATEGORIES = {TARGET_BOX, SPECIAL_BOX, SPECIAL_SET, START_DECK, STARTER_SET,
                       ONE_PIECE_BOX}

GROUP_LABELS = {"first": "第1（有・未開封）", "second": "第2（無・カット）", "": "対象外"}
CONDITION_LABELS = {"sealed": "シュリンクあり", "unsealed": "シュリンクなし",
                    "unopened": "未開封", "tape_cut": "テープカット", "opened": "開封済み",
                    "unknown": "不明", "": ""}
STATUS_LABELS = {"success": "取得成功", "unavailable": "未掲載（価格なし）",
                 "suspended": "買取停止", "over_limit": "安全上限による除外",
                 "error": "取得失敗（価格の形式不正）", "": "比較対象外のため判定なし"}

RAW_COLUMNS = (("shop_id", "店舗ID"), ("shop", "店舗名"), ("raw_name", "元の商品名"),
               ("product_name", "正規化後の商品名"), ("raw_price", "掲載原価格"),
               ("raw_condition", "元の商品状態"), ("condition", "判定後の商品状態"),
               ("category", "商品種別"), ("price_group", "価格区分"),
               ("source_url", "取得元URL"), ("fetched_at", "取得日時"),
               ("status", "取得状態"), ("note", "除外・異常理由"))
MATCH_COLUMNS = (("shop_id", "店舗ID"), ("shop", "店舗名"), ("raw_name", "元の商品名"),
                 ("product_name", "正規化後の商品名"), ("raw_price", "採用価格"),
                 ("raw_condition", "元の商品状態"), ("condition", "判定後の商品状態"),
                 ("price_group", "価格区分"), ("source_url", "取得元URL"),
                 ("fetched_at", "取得日時"), ("status", "取得状態"),
                 ("product_id", "商品ID"), ("match", "照合結果"),
                 ("compared", "比較対象"), ("reason", "除外理由"))
ERROR_COLUMNS = (("shop_id", "店舗ID"), ("shop", "店舗名"), ("kind", "種別"),
                 ("raw_name", "元の商品名"), ("raw_price", "掲載原価格"),
                 ("raw_condition", "元の商品状態"), ("source_url", "取得元URL"),
                 ("detail", "内容"))
UNMATCHED = ("未照合", "新規（商品マスタへ要確認で追加）", "他店舗の新規商品と統合", "曖昧", "重複")


def _write_csv(path: Path, columns, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([title for _, title in columns])
        for row in rows:
            writer.writerow(["" if row.get(key) is None else row.get(key) for key, _ in columns])
    return path


def _listing_row(listing: RawListing) -> dict:
    return {"shop_id": listing.shop_id, "shop": SHOP_BY_ID[listing.shop_id].label,
            "raw_name": listing.raw_name, "product_name": listing.product_name,
            "raw_price": listing.raw_price, "raw_condition": listing.raw_condition,
            "condition": CONDITION_LABELS.get(listing.condition, listing.condition),
            "category": listing.category,
            "price_group": GROUP_LABELS.get(listing.price_group, listing.price_group),
            "source_url": listing.source_url, "fetched_at": listing.fetched_at.isoformat(),
            "status": STATUS_LABELS.get(listing.status, listing.status), "note": listing.note}


def _json_listing(listing: RawListing) -> dict:
    return {"shop_id": listing.shop_id, "raw_name": listing.raw_name,
            "product_name": listing.product_name, "raw_price": listing.raw_price,
            "raw_condition": listing.raw_condition, "condition": listing.condition,
            "category": listing.category, "price_group": listing.price_group,
            "source_url": listing.source_url, "fetched_at": listing.fetched_at.isoformat(),
            "status": listing.status, "note": listing.note,
            "store_item_id": listing.store_item_id}


def save_collected(out_dir: Path, stores: dict[str, dict], run: dict) -> dict:
    """``stores[shop_id]`` = {"state", "detail", "result" (CollectionResult|None)}."""
    raw_dir = out_dir / "raw"
    payload, excluded, errors, summary = {}, [], [], {}
    for shop_id, info in stores.items():
        label = SHOP_BY_ID[shop_id].label
        result = info.get("result")
        listings = list(result.raw) if result is not None else []
        extra = info.get("categories")  # added categories (collectors/extra.py)
        if extra is not None:
            from collectors.extra import merge_raw
            listings = merge_raw(listings, extra.raw)
        rows = [_listing_row(item) for item in listings]
        if result is not None or extra is not None:
            _write_csv(raw_dir / f"{shop_id}.csv", RAW_COLUMNS, rows)
        # Excluded on purpose (not a failure): other products, conditions
        # outside the comparison and prices at or above the safety cap.
        excluded += [row for item, row in zip(listings, rows)
                     if not item.price_group or item.status == "over_limit"
                     or item.category not in COMPARED_CATEGORIES]
        errors += [{"shop_id": shop_id, "shop": label, "kind": "商品取得異常",
                    "raw_name": item.raw_name, "raw_price": item.raw_price,
                    "raw_condition": item.raw_condition, "source_url": item.source_url,
                    "detail": item.note} for item in listings if item.status == "error"]
        over_limit = sum(item.status == "over_limit" for item in listings)
        failures = {**(result.failures if result is not None else {}),
                    **(extra.failures if extra is not None else {})}
        for scope, reason in failures.items():
            errors.append({"shop_id": shop_id, "shop": label, "kind": "取得範囲の失敗",
                           "raw_condition": scope, "detail": reason})
        if info["state"] == "error" and result is None:
            errors.append({"shop_id": shop_id, "shop": label, "kind": "店舗の取得失敗",
                           "detail": info.get("detail", "")})
        categories: dict[str, int] = {}
        for item in listings:
            categories[item.category] = categories.get(item.category, 0) + 1
        summary[shop_id] = {
            "shop": label, "state": info["state"], "detail": info.get("detail", ""),
            "listings": len(listings), "categories": categories,
            "records": (len(result.records) if result is not None else 0)
                       + (len(extra.records) if extra is not None else 0),
            "counts": {**(dict(result.counts) if result is not None else {}),
                       **(dict(extra.counts) if extra is not None else {})},
            "failures": failures,
            "item_errors": sum(item.status == "error" for item in listings),
            "over_limit": over_limit,
            "fetched_at": result.fetched_at.isoformat() if result is not None else "",
            "store_updated_at": result.store_updated_at if result is not None else "",
            "store_updated_text": result.store_updated_text if result is not None else ""}
        payload[shop_id] = {"shop": label, **summary[shop_id],
                            "listings": [_json_listing(item) for item in listings]}
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "collected.json").write_text(
        json.dumps({"run": run, "stage": "取得時点の原データ（照合前）", "stores": payload},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    _write_csv(out_dir / "excluded.csv", RAW_COLUMNS, excluded)
    _write_csv(out_dir / "errors.csv", ERROR_COLUMNS, errors)
    document = {"run": run, "saved_at": datetime.now(timezone.utc).isoformat(),
                "stores": summary, "excluded": len(excluded), "errors": len(errors),
                "matching": "未実施（照合前に保存）"}
    _write_summary(out_dir, document)
    return document


def save_matched(out_dir: Path, resolution: list[dict], document: dict,
                 publish: dict | None = None, error: str = "") -> None:
    rows = []
    for entry in resolution:
        row = dict(entry)
        row["condition"] = CONDITION_LABELS.get(row["condition"], row["condition"])
        row["price_group"] = GROUP_LABELS.get(row["price_group"], row["price_group"])
        row["status"] = STATUS_LABELS.get(row["status"], row["status"])
        row["compared"] = "比較対象" if entry["compared"] else "対象外"
        rows.append(row)
    _write_csv(out_dir / "matched" / "matched.csv", MATCH_COLUMNS, rows)
    _write_csv(out_dir / "matched" / "unmatched.csv", MATCH_COLUMNS,
               [r for r, e in zip(rows, resolution) if e["match"] in UNMATCHED])
    document = dict(document)
    counts: dict[str, dict[str, int]] = {}
    for entry in resolution:
        shop = counts.setdefault(entry["shop"], {})
        shop[entry["match"]] = shop.get(entry["match"], 0) + 1
    document["breakdown"] = store_breakdown(document.get("stores", {}), resolution)
    document["matching"] = {"by_store": counts,
                            "compared": sum(e["compared"] for e in resolution),
                            "publish": {k: v for k, v in (publish or {}).items()
                                        if k != "resolution"},
                            "error": error}
    _write_summary(out_dir, document)


BREAKDOWN_DEFINITIONS = {
    "総取得件数": "店舗の一覧から取得した全掲載件数（パック・スペシャルセット等を含む）",
    "対象外商品": "比較対象外の掲載（BOX以外の商品種別、または比較しない商品状態）",
    "取得失敗": "比較対象の掲載のうち、価格の形式が不正で読めなかった件数",
    "安全上限除外": "比較対象の掲載のうち、掲載価格が安全上限（1,000万円）以上の件数",
    "照合成功": "上記を除く比較対象の掲載のうち、商品マスタの商品に照合できた件数（未掲載・買取停止を含む）",
    "未照合": "上記を除く比較対象の掲載のうち、商品マスタの商品に照合できなかった件数",
}
BREAKDOWN_PARTS = ("対象外商品", "取得失敗", "安全上限除外", "照合成功", "未照合")


def store_breakdown(stores: dict[str, dict], resolution: list[dict]) -> dict:
    """Split each store's listings into disjoint buckets that add up to the total.

    Every listing falls in exactly one bucket, so 安全上限除外 and 取得失敗
    are never also counted as 未照合 or 照合成功.  Failures of a whole store
    or scope have no listings and are reported in errors.csv instead.
    """
    result = {}
    for info in stores.values():
        label = info["shop"]
        entries = [e for e in resolution if e["shop"] == label]
        row = {"総取得件数": info["listings"],
               "対象外商品": info["listings"] - info["records"],
               "取得失敗": sum(e["status"] == "error" for e in entries),
               "安全上限除外": sum(e["status"] == "over_limit" for e in entries)}
        rest = [e for e in entries if e["status"] not in ("error", "over_limit")]
        row["照合成功"] = sum(e["match"] not in UNMATCHED for e in rest)
        row["未照合"] = sum(e["match"] in UNMATCHED for e in rest)
        row["内訳合計"] = sum(row[key] for key in BREAKDOWN_PARTS)
        row["整合"] = row["内訳合計"] == row["総取得件数"] and len(entries) == info["records"]
        result[label] = row
    return {"definitions": BREAKDOWN_DEFINITIONS, "stores": result}


def _write_summary(out_dir: Path, document: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
