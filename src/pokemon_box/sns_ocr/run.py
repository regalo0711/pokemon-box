"""SNS POP の取り込み（手動投入した画像の処理）。正式シートには書かない。

  python -m pokemon_box.sns_ocr.run --inbox <受け取りフォルダ> --data <データフォルダ> --master <商品マスタCSV>
        [--stores bancho,maison] [--retry-failed] [--time-limit 480]

受け取りフォルダ：<inbox>/<店舗ID>/ に画像（.jpg .jpeg .png）と posts.csv（投稿URL・本文・日時、任意）。
データフォルダ（非公開）：ledger.json（処理済み台帳）・parsed/（読み取り結果）・crops/（切り出し画像）・
dictionary/（認識辞書）・runs/<run_id>/（結果）。店舗ごとに例外を分離し、時間上限を超えた分は次回に続ける。
"""
import argparse
import json
import time
from pathlib import Path

from .engine import effective_state, run_store, save_run
from .registry import STORES

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def _meta(shop_dir: Path) -> dict:
    if not (shop_dir / "posts.csv").exists():
        return {}
    from .posts import meta_map  # noqa: PLC0415
    return meta_map(shop_dir)


def _dictionary(data_dir: Path, master_ids: set):
    from .dictionary import Dictionary  # noqa: PLC0415
    try:
        return Dictionary(data_dir / "dictionary", master_ids=master_ids)
    except TypeError:
        return Dictionary(data_dir / "dictionary")


def run(inbox: Path, data_dir: Path, master: Path, *, stores=None, retry_failed=False,
        time_limit: float | None = None, run_id: str | None = None,
        meta_by_shop: dict | None = None) -> tuple[Path, list[dict]]:
    """meta_by_shop：{店舗ID: {画像名: 投稿情報}}（確認シートの「SNS投稿」から）。無い店舗は posts.csv。"""
    from .matching import load_master  # noqa: PLC0415
    master_ids = {m.product_id for m in load_master(master)}
    dictionary = _dictionary(data_dir, master_ids)
    state_path = data_dir / "effective_prices.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    results = []
    started = time.perf_counter()
    for shop in stores or list(STORES):
        shop_dir = inbox / shop
        images = sorted(p for p in shop_dir.glob("*") if p.suffix.lower() in IMAGE_SUFFIXES) \
            if shop_dir.exists() else []
        if not images:
            continue
        remaining = None if time_limit is None else max(0.0, time_limit - (time.perf_counter() - started))
        try:
            result = run_store(shop, images, master_path=master, data_dir=data_dir, meta=(meta_by_shop or {}).get(shop) or _meta(shop_dir),
                               dictionary=dictionary, retry_failed=retry_failed,
                               timeout_seconds=remaining, previous=state.get(shop))
            results.append(result)
            if result["observations"]:      # 前回の有効価格（急変±50%・古いPOP・枠数急減の判定に使う）
                state[shop] = effective_state(result, state.get(shop))
        except Exception as exc:  # 店舗ごとに分離：他の店舗は続ける
            results.append({"shop_id": shop, "observations": [], "effective": {}, "warnings":
                            [f"店舗の処理に失敗（{type(exc).__name__}: {exc}）"], "images": [], "timing": {}})
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(state_path)
    out = save_run(results, data_dir, run_id)
    return out, results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", required=True, type=Path)
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--master", required=True, type=Path)
    ap.add_argument("--stores", default="")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--time-limit", type=float, default=None)
    a = ap.parse_args(argv)
    out, results = run(a.inbox, a.data, a.master, stores=[s for s in a.stores.split(",") if s] or None,
                       retry_failed=a.retry_failed, time_limit=a.time_limit)
    for r in results:
        reviews = {}
        for o in r["observations"]:
            reviews[str(o.review)] = reviews.get(str(o.review), 0) + 1
        print(json.dumps({"店舗": r["shop_id"], "秒": r.get("timing", {}).get("seconds"), "判定": reviews,
                          "画像": [(i["image"], i["status"], i.get("cached")) for i in r["images"]],
                          "警告": r["warnings"]}, ensure_ascii=False))
    print("結果:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
