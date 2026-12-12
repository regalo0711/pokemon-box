"""Dry run of the added categories (ポケカセット, ワンピースBOX): read-only.

Collects the four web stores' set and One Piece listings and writes, under
``--out``, without touching any spreadsheet:

* preview_<category>.csv  products × stores × price groups (what a comparison
                          sheet would show; nothing is published)
* master_proposal.csv     new products with IDs from the existing product_id()
                          scheme, all 「要確認」 (no release date is guessed)
* raw.csv                 every listing exactly as published, with the reason
                          a listing is not compared
* history/                the same observation rows the price history uses
* summary.json            counts per store, category, condition and status
"""
import argparse
import csv
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from collectors.common import CollectionResult
from collectors.extra import (ONE_PIECE, SETS, HokusaiExtra, HomuraExtra, MasaiExtra,
                              lounge_sets)

from . import history
from .export import product_id
from .shops import SHOP_BY_ID

PREVIEW = {  # category → (game, kind, groups with their headings)
    "pokemon_sets": ("pokemon", "special_set", (("first", "未開封"),)),
    "one_piece_box": ("one_piece", "box", (("first", "テープ未カット"), ("second", "テープカット"))),
}
STORES = ("homura", "hokusai", "masai", "lounge")
CANDIDATE = "候補（商品マスタ未登録・比較シート未作成）"


def collect(factories: dict | None = None) -> dict[str, CollectionResult]:
    """One CollectionResult per store; a store's failure never stops the others."""
    from collectors.lounge import LoungeCollector
    factories = factories or {
        "homura": lambda: HomuraExtra().collect_with_report(),
        "hokusai": lambda: HokusaiExtra().collect_with_report(),
        "masai": lambda: MasaiExtra().collect_with_report(),
        "lounge": lambda: lounge_sets(LoungeCollector().collect_with_report())}
    results = {}
    for shop_id in STORES:
        try:
            results[shop_id] = factories[shop_id]()
        except Exception as exc:  # noqa: BLE001 - reported per store
            now = datetime.now(timezone.utc)
            results[shop_id] = CollectionResult([], {}, now, {"店舗": f"{type(exc).__name__}: {exc}"}, [])
    return results


def build(results: dict[str, CollectionResult], run: dict) -> dict:
    products: dict[str, dict] = {}
    resolution, stores = [], []
    for shop_id, result in results.items():
        label = SHOP_BY_ID[shop_id].label
        for r in result.records:
            pid = product_id(r.game_type, r.product_type, r.product_name)
            entry = products.setdefault(pid, {
                "game": r.game_type, "kind": r.product_type, "normalized": r.product_name,
                "names": {}, "prices": {}})
            entry["names"].setdefault(shop_id, r.raw_name)
            entry["prices"][(shop_id, r.price_group.value)] = (r.price, r.status.value)
            resolution.append({
                "shop_id": shop_id, "raw_name": r.raw_name, "raw_condition": r.raw_condition,
                "price_group": r.price_group.value, "status": r.status.value,
                "fetched_at": r.fetched_at.isoformat(), "product_id": pid,
                "product_name": r.product_name, "match": CANDIDATE, "compared": False,
                "raw_price": r.price})
        state = "error" if result.failures and not result.records else (
            "warning" if result.failures else "success")
        stores.append({"shop_id": shop_id, "label": label, "enabled": True, "state": state,
                       "detail": "", "warnings": [], "failures": result.failures,
                       "listings": result.raw, "fetched_at": result.fetched_at.isoformat(),
                       "store_updated_at": result.store_updated_at,
                       "store_updated_text": result.store_updated_text})
    observations, runs = history.build(run, stores, resolution)
    return {"products": products, "observations": observations, "runs": runs}


def _write(path: Path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


def save(out: Path, results: dict[str, CollectionResult], built: dict) -> dict:
    products = built["products"]
    for name, (game, kind, groups) in PREVIEW.items():
        header = ["商品ID", "正規化名", "店舗の掲載名"]
        header += [f"{SHOP_BY_ID[s].label}（{h}）" for s in STORES for _, h in groups]
        header += ["最高値（" + h + "）" for _, h in groups]
        rows = []
        for pid, p in sorted(products.items(), key=lambda kv: kv[1]["normalized"]):
            if (p["game"], p["kind"]) != (game, kind):
                continue
            cells, best = [], []
            for group, _ in groups:
                prices = [p["prices"].get((shop, group), (None, ""))[0] for shop in STORES]
                best.append(max((v for v in prices if v), default=""))
            for shop in STORES:
                for group, _ in groups:
                    price, status = p["prices"].get((shop, group), (None, ""))
                    cells.append(price or (f"({status})" if status else ""))
            row = [pid, p["normalized"], " / ".join(p["names"].values()), *cells, *best]
            rows.append(row)
        _write(out / f"preview_{name}.csv", header, rows)
    master = []
    for pid, p in sorted(products.items(), key=lambda kv: (kv[1]["game"], kv[1]["normalized"])):
        names = list(p["names"].values())
        code = p["normalized"].upper() if p["game"] == "one_piece" else ""
        master.append([names[0], "ワンピBOX" if p["game"] == "one_piece" else "ポケカセット", "",
                       " / ".join(names[1:]), "要確認", "追加カテゴリの候補（未登録）", pid, "",
                       p["normalized"], p["game"], p["kind"], "", code])
    _write(out / "master_proposal.csv",
           ["商品名", "商品種別", "発売日", "別名・表記揺れ", "登録状態", "備考", "商品ID",
            "公式正式名称", "正規化名", "game_type", "product_type", "公式出典URL", "型番"], master)
    raw_rows = [[x.shop_id, x.category, x.raw_name, x.raw_price, x.raw_condition,
                 x.price_group, x.status, x.store_item_id, x.source_url, x.note]
                for r in results.values() for x in r.raw]
    _write(out / "raw.csv", ["店舗ID", "商品種別", "掲載名", "掲載原価格", "掲載状態", "価格区分",
                             "取得状態", "店舗側識別子", "取得元URL", "備考"], raw_rows)
    history.save_csv(out, built["observations"], built["runs"])
    summary = {"stores": {}, "products": Counter(
        f"{p['game']}/{p['kind']}" for p in products.values())}
    for shop_id, r in results.items():
        summary["stores"][shop_id] = {
            "failures": r.failures, "counts": r.counts, "listings": len(r.raw),
            "store_updated_at": r.store_updated_at}
        counter = Counter((x.category, x.raw_condition or "-", x.status or "比較しない") for x in r.raw)
        summary["stores"][shop_id]["by_category_condition_status"] = {
            " / ".join(k): v for k, v in sorted(counter.items())}
    summary["history_rows"] = len(built["observations"])
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Dry run of the added categories (read-only)")
    parser.add_argument("--out", type=Path, default=Path("category-dry-run"))
    args = parser.parse_args()
    results = collect()
    built = build(results, {"run_id": "category-dry-run-" + datetime.now(timezone.utc)
                            .strftime("%Y%m%dT%H%M%SZ"), "mode": "category-dry-run"})
    summary = save(args.out, results, built)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 1 if any(s["failures"] for s in summary["stores"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
