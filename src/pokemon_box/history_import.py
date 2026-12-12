"""Turn earlier saved runs into price-history rows (one folder per run).

Sources, in the order given:

* a collected-data folder or its artifact zip (work/artifacts/<run ID>/collected-data.zip): raw/collected.json
  and, when present, matched/matched.csv — the matching done at that time is
  kept as it was (記録区分 「取込（取得時の照合）」);
* a folder of collector CLI output (<store>.json, PriceRecord lists) — these
  have no published raw price, so 原価格 stays blank; product IDs are taken
  from a reference matched.csv and marked 「取込（再照合: …）」.

Every row keeps the fetch time recorded at that time.  A store already
imported with the same fetch time is skipped (the same fetch saved twice).
Nothing is ever dated with the current time.
"""
import argparse
import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from . import history
from .raw_export import GROUP_LABELS, STATUS_LABELS
from .shops import SHOP_BY_ID, SHOPS

AT_THE_TIME = "取込（取得時の照合）"
NO_MATCHING = "取込（照合結果なし）"
_GROUP = {v: k for k, v in GROUP_LABELS.items()}
_STATUS = {v: k for k, v in STATUS_LABELS.items()}
_NEEDED = ("店舗ID", "元の商品名", "元の商品状態", "価格区分", "取得状態", "取得日時",
           "商品ID", "照合結果", "比較対象", "採用価格", "正規化後の商品名")


def _read_matched(path: Path) -> list[dict] | None:
    if not path.exists():
        return None
    rows = list(csv.DictReader(path.read_bytes().decode("utf-8-sig").splitlines()))
    if rows and not all(name in rows[0] for name in _NEEDED):
        return None
    out = []
    for row in rows:
        price = row["採用価格"]
        out.append({"shop_id": row["店舗ID"], "raw_name": row["元の商品名"],
                    "raw_condition": row["元の商品状態"],
                    "price_group": _GROUP.get(row["価格区分"], row["価格区分"]),
                    "status": _STATUS.get(row["取得状態"], row["取得状態"]),
                    "fetched_at": row["取得日時"], "product_id": row["商品ID"],
                    "product_name": row["正規化後の商品名"], "match": row["照合結果"],
                    "compared": row["比較対象"] == "比較対象",
                    "raw_price": int(price) if price.isdigit() else None})
    return out


def _run_id(run: dict, fetched: list[str]) -> str:
    if run.get("run_id"):
        return str(run["run_id"])
    first = min(datetime.fromisoformat(t) for t in fetched).astimezone(timezone.utc)
    return "local-" + first.strftime("%Y%m%dT%H%M%SZ")


def _run_hint(path: Path) -> str:
    """A GitHub run ID taken from the folder names (work/artifacts/<run ID>/…)."""
    return next((part for part in reversed(path.parts) if part.isdigit() and len(part) >= 8), "")


def _unzip(archive: Path, target: Path) -> Path:
    """Extract an artifact zip (only plain relative paths) into ``target``."""
    import zipfile
    with zipfile.ZipFile(archive) as zf:
        for name in zf.namelist():
            if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                raise ValueError(f"unsafe path in {archive.name}: {name}")
        zf.extractall(target)
    return target


def from_collected(folder: Path, hint: str = "") -> tuple[dict, list[dict], list[dict] | None, str]:
    document = json.loads((folder / "raw" / "collected.json").read_text(encoding="utf-8"))
    stores = []
    for shop in SHOPS:
        info = document["stores"].get(shop.shop_id)
        if info is None:
            continue
        stores.append({"shop_id": shop.shop_id, "label": shop.label, "enabled": True,
                       "state": info["state"], "detail": info.get("detail", ""),
                       "warnings": [], "failures": info.get("failures", {}),
                       "listings": info["listings"] if info["state"] != "error" else [],
                       "fetched_at": info.get("fetched_at", ""),
                       "store_updated_at": info.get("store_updated_at", ""),
                       "store_updated_text": info.get("store_updated_text", "")})
    run = dict(document.get("run") or {})
    if not run.get("run_id") and hint:
        run["run_id"] = hint
    run["run_id"] = _run_id(run, [s["fetched_at"] for s in stores if s["fetched_at"]])
    run.setdefault("mode", "")
    resolution = _read_matched(folder / "matched" / "matched.csv")
    return run, stores, resolution, AT_THE_TIME if resolution is not None else NO_MATCHING


def from_records(folder: Path, reference: Path) -> tuple[dict, list[dict], list[dict], str]:
    """Collector CLI output: PriceRecord dicts per store (no raw price)."""
    lookup = {(r["shop_id"], r["raw_name"], r["raw_condition"], r["price_group"]): r
              for r in _read_matched(reference) or []}
    stores, resolution = [], []
    for shop in SHOPS:
        path = folder / f"{shop.shop_id}.json"
        if not path.exists():
            continue
        records = json.loads(path.read_text(encoding="utf-8"))
        if not records or "status" not in records[0] or "shop_id" not in records[0]:
            continue  # not PriceRecords (e.g. a raw listing dump): reported by the caller
        listings = []
        for r in records:
            listings.append({"raw_name": r["raw_name"], "raw_price": None,
                             "raw_condition": r["raw_condition"], "category": "対象BOX",
                             "price_group": r["price_group"] or "", "status": r["status"],
                             "condition": r["condition"], "product_name": r["product_name"],
                             "source_url": r["source_url"], "fetched_at": r["fetched_at"]})
            ref = lookup.get((r["shop_id"], r["raw_name"], r["raw_condition"],
                              r["price_group"] or ""))
            resolution.append({"shop_id": r["shop_id"], "raw_name": r["raw_name"],
                               "raw_condition": r["raw_condition"],
                               "price_group": r["price_group"] or "", "status": r["status"],
                               "fetched_at": r["fetched_at"],
                               "product_id": ref["product_id"] if ref else "",
                               "product_name": ref["product_name"] if ref else r["product_name"],
                               "match": ref["match"] if ref else "未照合",
                               "compared": bool(ref and ref["compared"]) and r["status"] == "success",
                               "raw_price": r["price"]})
        fetched = min(r["fetched_at"] for r in records)
        stores.append({"shop_id": shop.shop_id, "label": shop.label, "enabled": True,
                       "state": "success", "detail": "", "warnings": [], "failures": {},
                       "listings": listings, "fetched_at": fetched})
    run = {"run_id": _run_id({}, [s["fetched_at"] for s in stores]), "mode": "collector-cli"}
    kind = f"取込（再照合: {reference.parent.parent.name} の照合結果で対応付け）"
    return run, stores, resolution, kind


def import_runs(sources: list[Path], out_dir: Path, *, reference: Path | None = None) -> dict:
    """Write history/ folders under ``out_dir/<run_id>/``; return a report."""
    seen: set[tuple[str, str]] = set()
    report = {"imported": [], "skipped": []}
    import tempfile
    scratch = tempfile.TemporaryDirectory()
    for number, source in enumerate(sources):
        hint, origin = _run_hint(source), source
        try:
            if source.suffix == ".zip":
                source = _unzip(source, Path(scratch.name) / str(number))
            if (source / "raw" / "collected.json").exists():
                run, stores, resolution, kind = from_collected(source, hint)
            elif reference is not None and any(source.glob("*.json")):
                run, stores, resolution, kind = from_records(source, reference)
                found = {s["shop_id"] for s in stores}
                for path in sorted(source.glob("*.json")):
                    if path.stem in SHOP_BY_ID and path.stem not in found:
                        report["skipped"].append({"source": str(path), "reason":
                            "原データの形式（価格の採用前）で、価格区分と取得状態を確定できないため"})
            else:
                report["skipped"].append({"source": str(source), "reason": "対応する形式のデータなし"})
                continue
        except (OSError, ValueError, KeyError, __import__("zipfile").BadZipFile) as exc:
            report["skipped"].append({"source": str(origin), "reason": f"{type(exc).__name__}: {exc}"})
            continue
        fresh = []
        for store in stores:
            key = (store["shop_id"], store["fetched_at"])
            if store["fetched_at"] and key in seen:
                report["skipped"].append({"source": str(origin), "store": store["shop_id"],
                                          "reason": "同じ取得結果を取込済み（同一の取得日時）"})
                continue
            seen.add(key)
            fresh.append(store)
        if not fresh:
            continue
        observations, runs = history.build(run, fresh, resolution, source_kind=kind)
        folder = history.save_csv(out_dir / run["run_id"], observations, runs)
        report["imported"].append({"source": str(origin), "run_id": run["run_id"],
                                   "kind": kind, "stores": [s["shop_id"] for s in fresh],
                                   "rows": len(observations), "folder": str(folder)})
    scratch.cleanup()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Import earlier runs into price-history CSVs")
    parser.add_argument("sources", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reference", type=Path,
                        help="matched.csv used to give product IDs to collector CLI output")
    args = parser.parse_args()
    report = import_runs(args.sources, args.out, reference=args.reference)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
