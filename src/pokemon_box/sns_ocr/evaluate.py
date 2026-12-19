"""実証試験：正解データ（目視で作成、認識結果から逆算しない）との照合。

  python -m pokemon_box.sns_ocr.evaluate --private <非公開フォルダ> --out <結果フォルダ>

非公開フォルダの images/<店舗>/*.jpeg・ground_truth/<店舗>.csv・master_lookup.csv を使う。
画像照合の店舗（だるま長野・番長）は、参照画像を次の2通りで用意して評価する：
  split … 調整用の画像の正解だけを参照にし、評価用の画像で測る（未知の商品は確認待ちになるのが正しい）
  loio  … 1枚ずつ、それ以外の全画像の正解を参照にして測る（一度承認した商品の再認識の能力）
結果（CSV・JSON）は公開リポジトリに入れない。"""
import argparse
import csv
import json
import time
from collections import Counter, defaultdict
from pathlib import Path

from .engine import run_store
from .matching import ReferenceIndex
from .models import ROW_FIELDS, Review

STORES = ("daruma_nagano", "bancho", "maison")
# 調整用（古い・別レイアウト）の画像名は非公開フォルダの ground_truth/split.json に置く（{店舗: [画像名…]}）。
IMAGE_MATCHED = {"daruma_nagano", "bancho"}


def load_truth(path: Path) -> dict:
    """{(image, row, col): [正解行…]}（同じ枠の価格は掲載順）"""
    slots = defaultdict(list)
    with path.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            slots[(r["image"], int(r["row"]), int(r["col"]))].append(r)
    return slots


def build_refs(shop, truth, vectors, images, crops=None) -> ReferenceIndex:
    refs = ReferenceIndex()
    for (image, row, col), rows in truth.items():
        if image not in images:
            continue
        pid = rows[0]["product_id"]
        vec = vectors.get(image, {}).get(f"r{row}c{col}")
        if pid and rows[0]["confidence"] == "certain" and vec is not None:
            refs.add(shop, pid, vec, source=f"{image} r{row}c{col}", approved_by="正解データ（目視）",
                     crop=(crops or {}).get(image, {}).get(f"r{row}c{col}"))
    return refs


def compare(shop, truth, observations, images) -> dict:
    pred = defaultdict(list)
    for o in observations:
        pred[(o.image_name, o.row, o.col)].append(o)
    c = Counter()
    errors = []
    for key, rows in truth.items():
        if key[0] not in images:
            continue
        got = pred.get(key, [])
        c["正解の枠"] += 1
        c["正解の価格行"] += len(rows)
        if got:
            c["検出した枠"] += 1
        for i, t in enumerate(rows):
            o = got[i] if i < len(got) else None
            tprice = int(t["price"]) if t["price"] else None
            if o is None:
                c["価格行_未検出"] += 1
                continue
            c["価格行_検出"] += 1
            if tprice is not None:
                c["価格あり_正解"] += 1
                if o.price == tprice:
                    c["価格_一致"] += 1
                elif o.price is None:
                    c["価格_読めず"] += 1
                else:
                    c["価格_誤り"] += 1
                    errors.append(("価格", key, t["price"], o.price, o.price_text, str(o.review)))
            else:
                c["価格なし_正解"] += 1
                if o.price is None:
                    c["価格なし_一致"] += 1
                else:
                    c["価格なし_誤って価格"] += 1
                    errors.append(("価格なしを価格", key, t["price_text"], o.price, o.price_text, str(o.review)))
            if t["product_id"]:
                c["商品ID_正解あり"] += 1
                if o.product_id == t["product_id"]:
                    c["商品ID_一致"] += 1
                elif o.product_id:
                    c["商品ID_誤り"] += 1
                    errors.append(("商品ID", key, t["product_id"], o.product_id, o.raw_name, str(o.review)))
                else:
                    c["商品ID_未特定"] += 1
            elif o.product_id:
                c["正解IDなしに紐付け"] += 1
                errors.append(("正解IDなし", key, t["raw_name"], o.product_id, o.raw_name, str(o.review)))
            if t["condition"] != "unknown":
                c["状態_正解あり"] += 1
                c["状態_一致"] += str(o.condition) == t["condition"]
            c["価格区分_一致"] += str(o.price_kind) == t["price_kind"]
            if t["pop_date"]:
                c["日付_正解あり"] += 1
                c["日付_一致"] += o.pop_date == t["pop_date"]
            if o.review == Review.AUTO:
                c["自動採用"] += 1
                wrong = (o.price != tprice or o.product_id != t["product_id"] or str(o.condition) != t["condition"]
                         or str(o.price_kind) != t["price_kind"])
                if wrong:
                    c["誤った自動採用"] += 1
                    errors.append(("誤った自動採用", key, t["price"], o.price, o.product_id, t["product_id"]))
            elif o.review == Review.PENDING:
                c["確認待ち"] += 1
            else:
                c["不採用"] += 1
        extra = len(got) - len(rows)
        if extra > 0:
            c["余分な価格行"] += extra
    for key, got in pred.items():
        if key[0] in images and key not in truth:
            c["正解に無い枠の検出"] += 1
            errors.append(("余分な枠", key, "", got[0].price, got[0].price_text, str(got[0].review)))
    return {"counts": dict(c), "errors": errors}


def evaluate_store(shop, private: Path, out: Path) -> dict:
    tuning_all = {k: set(v) for k, v in json.loads(
        (private / "ground_truth" / "split.json").read_text(encoding="utf-8")).items()}
    images_dir = private / "images" / shop
    paths = sorted(images_dir.glob("*.jpeg"))
    truth = load_truth(private / "ground_truth" / f"{shop}.csv")
    master = private / "master_lookup.csv"
    work = out / "work"
    result = {"shop_id": shop, "modes": {}}
    if shop in IMAGE_MATCHED:
        t0 = time.perf_counter()
        first = run_store(shop, paths, master_path=master, data_dir=work, use_cache=False,
                          references=ReferenceIndex())
        result["seconds_without_refs"] = round(time.perf_counter() - t0, 2)
        vectors = {r["image"]: r.get("vectors", {}) for r in first["images"]}
        crops = {r["image"]: r.get("crops", {}) for r in first["images"]}
        tuning = tuning_all.get(shop, set())
        evals = {p.name for p in paths} - tuning
        refs = build_refs(shop, truth, vectors, tuning, crops)
        t0 = time.perf_counter()
        split = run_store(shop, [p for p in paths if p.name in evals], master_path=master, data_dir=work,
                          use_cache=False, references=refs)
        result["modes"]["split"] = compare(shop, truth, split["observations"], evals)
        result["modes"]["split"]["seconds"] = round(time.perf_counter() - t0, 2)
        result["modes"]["split"]["references"] = len(refs.entries)
        loio_obs = []
        t0 = time.perf_counter()
        for p in paths:
            refs = build_refs(shop, truth, vectors, {q.name for q in paths} - {p.name}, crops)
            loio_obs += run_store(shop, [p], master_path=master, data_dir=work, use_cache=False,
                                  references=refs)["observations"]
        result["modes"]["loio"] = compare(shop, truth, loio_obs, {p.name for p in paths})
        result["modes"]["loio"]["seconds"] = round(time.perf_counter() - t0, 2)
        obs = split["observations"] + [o for o in loio_obs if o.image_name in tuning]
        result["images"] = [{k: v for k, v in r.items() if k not in ("vectors", "crops")} for r in first["images"]]
    else:
        t0 = time.perf_counter()
        run = run_store(shop, paths, master_path=master, data_dir=work, use_cache=False)
        seconds = round(time.perf_counter() - t0, 2)
        tuning = tuning_all.get(shop, set())
        evals = {p.name for p in paths} - tuning
        result["modes"]["tuning"] = compare(shop, truth, run["observations"], tuning)
        result["modes"]["evaluation"] = compare(shop, truth, run["observations"], evals)
        result["modes"]["all"] = compare(shop, truth, run["observations"], {p.name for p in paths})
        result["modes"]["all"]["seconds"] = seconds
        result["effective"] = len(run["effective"])
        obs = run["observations"]
        result["images"] = [{k: v for k, v in r.items() if k not in ("vectors", "crops")} for r in run["images"]]
    with (out / f"{shop}_observations.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ROW_FIELDS)
        w.writeheader()
        for o in sorted(obs, key=lambda o: (o.image_name, o.row, o.col)):
            w.writerow(o.as_row())
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--private", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--stores", default=",".join(STORES))
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    results = {}
    t0 = time.perf_counter()
    for shop in a.stores.split(","):
        results[shop] = evaluate_store(shop, a.private, a.out)
        print(json.dumps({shop: {m: v["counts"] for m, v in results[shop]["modes"].items()}},
                         ensure_ascii=False, indent=1))
    results["total_seconds"] = round(time.perf_counter() - t0, 2)
    (a.out / "evaluation.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str),
                                           encoding="utf-8")
    print("total_seconds", results["total_seconds"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
