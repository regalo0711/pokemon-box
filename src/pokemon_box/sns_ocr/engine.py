"""SNS POP 画像の処理（店舗単位）。正式運用ルートからは呼ばれない。

1. 画像の sha256 で処理済みを判定（同じ画像・同じ Parser 版はキャッシュを使い OCR しない）
2. 知覚ハッシュで再圧縮・別名の同一画像を検出（重複として不採用）
3. 店舗 Parser で読み取り（画像ごとに例外を分離。1枚の失敗で店舗全体を止めない）
4. 安全装置 → 有効価格の決定
"""
import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from ..models import Condition
from . import imaging, safety
from .matching import Matcher, ReferenceIndex, load_master
from .models import Availability, PriceKind, Review, SnsObservation
from .registry import parser_for
from .resolve import resolve
from .stores.base import Context, ParseResult

DUPLICATE_DISTANCE = 6   # 16x16 dHash（256bit）でこの距離以下は同じ画像とみなす


def _from_dict(d: dict) -> SnsObservation:
    d = dict(d)
    d["condition"] = Condition(d["condition"])
    d["price_kind"] = PriceKind(d["price_kind"])
    d["availability"] = Availability(d["availability"])
    d["review"] = Review(d["review"])
    return SnsObservation(**d)


def run_store(shop_id: str, images: list[Path], *, master_path, data_dir: Path,
              meta: dict | None = None, use_cache: bool = True, previous: dict | None = None,
              references: ReferenceIndex | None = None, timeout_seconds: float | None = None) -> dict:
    """戻り値：{"observations": [...], "effective": {...}, "images": [...], "timing": {...}, "warnings": [...]}"""
    started = time.perf_counter()
    data_dir = Path(data_dir)
    cache_dir = data_dir / "cache" / shop_id
    cache_dir.mkdir(parents=True, exist_ok=True)
    parser = parser_for(shop_id)
    matcher = Matcher(load_master(master_path))
    refs = references if references is not None else ReferenceIndex(data_dir / "references.json")
    seen_hashes: list[tuple[str, str]] = []
    observations, image_reports, warnings = [], [], []
    for path in sorted(images):
        t0 = time.perf_counter()
        report = {"image": path.name, "status": "ok", "seconds": 0.0, "cached": False}
        if timeout_seconds and t0 - started > timeout_seconds:
            # 店舗ごとの時間上限：残りは次回に回す（途中までの結果は保持）
            report["status"] = "未処理（時間上限）"
            image_reports.append(report)
            continue
        try:
            sha = imaging.sha256_file(path)
            image_id = sha[:16]
            report["image_id"] = image_id
            cache = cache_dir / f"{sha}.{parser.version}.json"
            if use_cache and cache.exists():
                cached = json.loads(cache.read_text(encoding="utf-8"))
                obs = [_from_dict(d) for d in cached["observations"]]
                report.update(cached=True, layout=cached.get("layout", ""), pop_date=cached.get("pop_date", ""))
            else:
                image = imaging.load(path)
                ph = imaging.dhash(image)
                dup = next((name for name, h in seen_hashes if imaging.hamming(h, ph) <= DUPLICATE_DISTANCE), None)
                seen_hashes.append((path.name, ph))
                if dup:
                    report["status"] = f"重複画像（{dup} と同じ）"
                    image_reports.append(report)
                    continue
                ctx = Context(shop_id, path.name, image_id, matcher, refs, (meta or {}).get(path.name, {}))
                result: ParseResult = parser.parse(image, ctx)
                obs = result.observations
                for o in obs:
                    o.fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    if result.pop_date and not o.pop_date:
                        o.pop_date = result.pop_date
                    if not result.layout_ok:
                        o.pend("レイアウト不一致（デザイン変更の疑い）")
                report.update(layout=result.layout, pop_date=result.pop_date, notes=result.notes,
                              layout_ok=result.layout_ok)
                report["vectors"] = result.vectors
                report["crops"] = result.crops
                cache.write_text(json.dumps({"layout": result.layout, "pop_date": result.pop_date,
                                             "observations": [asdict(o) for o in obs]},
                                            ensure_ascii=False, default=str), encoding="utf-8")
            for o in obs:
                safety.basic_checks(o)
            safety.cross_checks(obs)
            observations.extend(obs)
            report["slots"] = len(obs)
        except Exception as exc:  # 画像の取得失敗・OCR の途中停止：この画像だけ失敗扱い
            report["status"] = f"失敗（{type(exc).__name__}: {exc}）"
        report["seconds"] = round(time.perf_counter() - t0, 2)
        image_reports.append(report)
    for o in observations:
        prev = (previous or {}).get(str((o.shop_id, o.product_id, o.game_type, str(o.condition),
                                         str(o.price_kind), o.conditions_note)))
        safety.jump_check(o, prev.get("price") if prev else None)
        safety.finalize(o)
    effective = resolve(observations)
    drop = safety.count_drop((previous or {}).get("_slots"), len(observations))
    if drop:
        warnings.append(drop)
    return {"shop_id": shop_id, "observations": observations, "effective": effective,
            "images": image_reports, "warnings": warnings,
            "timing": {"seconds": round(time.perf_counter() - started, 2)}}
