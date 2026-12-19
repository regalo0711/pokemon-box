"""SNS POP 画像の処理（店舗単位）。正式運用ルートからは呼ばれない。

  1. 読み取り（OCR・レイアウト。重い）… 画像の sha256 と読み取りの版でキャッシュし、台帳に記録。
     同じ画像は2度読まない。再圧縮・別名の同一画像は知覚ハッシュで重複として除く。
     画像ごとに例外を分離（1枚の失敗で店舗全体を止めない）、失敗は上限つきで再試行。
  2. 商品の特定（軽い）… 認識辞書（承認済み参照画像・店舗別の略称・OCR誤り・対象外）で毎回行う。
     辞書が更新されても OCR はやり直さない。過去に承認した「価格」は使わない（使うのは商品の特定だけ）。
  3. 投稿情報（本文・日時・URL）の反映 … 後から入力されても OCR はやり直さない。
  4. 安全装置 → 有効価格の決定。結果は runs/<run_id>/ に保存。
"""
import copy
import hashlib
import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from ..models import Condition
from . import imaging, safety
from .ledger import DUPLICATE, PARSED, Ledger, now_iso
from .matching import Matcher, ReferenceIndex, load_master
from .models import Availability, PriceKind, Review, SnsObservation
from .registry import parser_for
from .resolve import _when, key, resolve
from .stores.base import Context, ParseResult

ENGINE_VERSION = "engine-2"
DUPLICATE_DISTANCE = 16  # 16x16 dHash（256bit）でこの距離以下を「見た目が近い」候補にする
_HINT = {"sealed": Condition.SEALED, "unsealed": Condition.UNSEALED,
         "unopened": Condition.UNOPENED, "tape_cut": Condition.TAPE_CUT}


def observation_from_dict(d: dict) -> SnsObservation:
    d = dict(d)
    d["condition"] = Condition(d["condition"])
    d["price_kind"] = PriceKind(d["price_kind"])
    d["availability"] = Availability(d["availability"])
    d["review"] = Review(d["review"])
    d["review_reasons"] = list(d.get("review_reasons") or [])
    known = SnsObservation.__dataclass_fields__
    return SnsObservation(**{k: v for k, v in d.items() if k in known})


def _save_crop(data_dir: Path, image_id: str, slot: str, crop) -> str:
    import cv2  # noqa: PLC0415
    rel = Path("crops") / image_id / f"{slot}.png"
    (data_dir / rel).parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(data_dir / rel), crop)
    return str(rel)


def _load_crop(data_dir: Path, rel: str):
    if not rel or not (data_dir / rel).exists():
        return None
    import cv2  # noqa: PLC0415
    return cv2.imread(str(data_dir / rel), cv2.IMREAD_COLOR)


def _fingerprint(observations) -> tuple:
    """読み取り結果の要約（枠・価格・価格区分・価格の有無・商品名）。OCR の句読点の揺れは含めない。"""
    return tuple(sorted((d.get("slot", ""), str(d.get("price")), str(d.get("price_kind")),
                         str(d.get("availability")), d.get("raw_name", "")) for d in observations))


def _parse(parser, path: Path, sha: str, data_dir: Path, matcher, ledger: Ledger, shop_id: str) -> dict:
    """読み取りを実行してキャッシュに保存。戻り値はキャッシュの内容。"""
    image = imaging.load(path)
    ph = imaging.dhash(image)
    image_id = sha[:16]
    ctx = Context(shop_id, path.name, image_id, matcher, ReferenceIndex(), {})
    result: ParseResult = parser.parse(image, ctx)
    # 見た目が近い画像（再圧縮・縮小・別名）は、読み取り結果まで同じときだけ重複とする。
    # 価格だけ書き換えた新しい POP は見た目がほぼ同じなので、見た目だけでは判断しない。
    mine = _fingerprint(asdict(o) for o in result.observations)
    for other_sha, name, h in ledger.duplicates_of(shop_id):
        if other_sha == sha or imaging.hamming(h, ph) > DUPLICATE_DISTANCE:
            continue
        other = data_dir / "parsed" / f"{other_sha}.{parser.version}.json"
        if not other.exists():
            continue
        cached = json.loads(other.read_text(encoding="utf-8"))
        # 商品画像の特徴量は縮小・再圧縮で大きく変わるため比較に使わない（実測：同じ画像でも類似度 0.4〜0.6）
        if _fingerprint(cached["observations"]) == mine:
            ledger.mark(sha, shop_id=shop_id, image_name=path.name, dhash=ph, status=DUPLICATE,
                        duplicate_of=name, parser_version=parser.version)
            return {"duplicate_of": name}
    slots = {}
    for slot, crop in result.crops.items():
        if crop is not None and crop.size:
            slots[slot] = {"crop_path": _save_crop(data_dir, image_id, slot, crop),
                           "vector": [float(v) for v in result.vectors[slot]]
                           if result.vectors.get(slot) is not None else None}
    for o in result.observations:
        o.engine_version = f"{ENGINE_VERSION}/{parser.version}"
        if result.pop_date and not o.pop_date:
            o.pop_date = result.pop_date
        if not result.layout_ok:
            o.pend("レイアウト不一致（デザイン変更の疑い）")
        if o.slot in slots:
            o.crop_path = slots[o.slot]["crop_path"]
    cache = {"image": path.name, "image_id": image_id, "parser_version": parser.version,
             "layout": result.layout, "layout_ok": result.layout_ok, "pop_date": result.pop_date,
             "notes": result.notes, "slots": slots,
             "observations": [asdict(o) for o in result.observations]}
    target = data_dir / "parsed" / f"{sha}.{parser.version}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(target)
    ledger.mark(sha, shop_id=shop_id, image_name=path.name, image_id=image_id, dhash=ph, status=PARSED,
                parser_version=parser.version, engine_version=ENGINE_VERSION, parsed_at=now_iso(),
                layout=result.layout, slots=len(result.observations))
    return cache


def _fits(hint: Condition, o: SnsObservation) -> bool:
    """シュリンクの有無はポケモンBOX、テープの有無はワンピースBOXにだけ当てはまる。"""
    if o.product_type == "box" and o.game_type == "one_piece":
        return hint in (Condition.UNOPENED, Condition.TAPE_CUT)
    if o.product_type == "box" and o.game_type == "pokemon":
        return hint in (Condition.SEALED, Condition.UNSEALED, Condition.UNOPENED)
    return hint == Condition.UNOPENED


def apply_meta(o: SnsObservation, meta: dict) -> None:
    """投稿情報（手動投入）。本文から状態が明確に読めたときだけ unknown を置き換える。"""
    if not meta:
        return
    if meta.get("posted_at_error"):
        o.pend(f"投稿日時が読めない（{meta['posted_at_error']}）")
    for key, field in (("posted_at", "posted_at"), ("post_id", "post_id"), ("source_url", "source_url"),
                       ("post_text", "post_text")):
        if meta.get(key):
            setattr(o, field, meta[key])
    if meta.get("pop_date") and not o.pop_date:
        o.pop_date = meta["pop_date"]
    hint = _HINT.get(meta.get("condition_hint", ""))
    if hint is not None and not _fits(hint, o):
        o.pend(f"投稿本文の状態（{meta.get('condition_text') or hint}）がこの商品の種類に合わない")
        hint = None
    if hint is not None and o.condition == Condition.UNKNOWN:
        o.condition = hint
        o.raw_condition = meta.get("condition_text", "") or str(hint)
        o.review_reasons = [r for r in o.review_reasons if not r.startswith("商品状態が未確定")]
    if meta.get("conditions_note"):
        notes = [n for n in (o.conditions_note, meta["conditions_note"]) if n]
        o.conditions_note = "／".join(dict.fromkeys("／".join(notes).split("／")))


def identify(parser, observations: list[SnsObservation], slots: dict, matcher: Matcher,
             refs: ReferenceIndex, data_dir: Path, shop_id: str) -> None:
    by_slot: dict[str, tuple] = {}
    for o in observations:
        if getattr(parser, "identify_by", "name") == "image":
            if o.slot not in by_slot:
                info = slots.get(o.slot) or {}
                crop = _load_crop(data_dir, info.get("crop_path", ""))
                vec = info.get("vector")
                if crop is None or vec is None:
                    by_slot[o.slot] = ("", 0.0, "商品画像なし", "image", "")
                else:
                    pid, score, why = refs.best(shop_id, vec, crop=crop,
                                                min_inliers=getattr(parser, "MIN_INLIERS", None))
                    cands = ""
                    if hasattr(refs, "candidates"):
                        cands = "|".join(f"{p}:{s:.2f}" for p, s in refs.candidates(shop_id, vec, k=3))
                    by_slot[o.slot] = (pid, score, why, "image", cands)
            pid, score, why, method, cands = by_slot[o.slot]
        else:
            pid, method, why = matcher.match_name(o.raw_name, game=o.game_type)
            score = {"name": 0.95, "alias": 0.85, "dictionary": 0.9}.get(method, 0.0)
            cands = ""
            if hasattr(matcher, "candidates_for_name"):
                cands = "|".join(f"{p}:{s:.2f}" for p, s in matcher.candidates_for_name(o.raw_name, k=3))
        o.candidates = cands
        if method == "excluded":
            o.match_method = "excluded"
            o.review, o.review_reasons = Review.REJECTED, [f"対象外（{why}）"]
            continue
        item = matcher.by_id.get(pid) if pid else None
        if item is None:
            o.match_method = "none"
            if o.availability == Availability.AVAILABLE:
                o.pend(f"商品を特定できない（{why}{'：' + o.raw_name if o.raw_name else ''}）")
            continue
        o.product_id, o.product_name, o.game_type = pid, item.name, item.game_type
        if o.price_kind != PriceKind.CARTON:
            o.product_type = item.product_type
        o.match_method = method if method != "image" else "image"
        o.confidence = min(o.confidence, score)


def run_store(shop_id: str, images: list[Path], *, master_path, data_dir: Path,
              meta: dict | None = None, use_cache: bool = True, previous: dict | None = None,
              references: ReferenceIndex | None = None, timeout_seconds: float | None = None,
              dictionary=None, retry_failed: bool = False, cached: list[dict] | None = None) -> dict:
    """戻り値：{"observations", "effective", "images", "timing", "warnings", "dictionary_version"}

    cached：手元に画像ファイルが無い（Drive に残っている）読み取り済み画像 [{"sha256", "name"}]。
    読み取り結果（parsed/<sha>.<版>.json）と切り出し画像（crops/）だけで商品の特定・投稿情報・安全装置を
    やり直す（OCR はしない）。読み直しが必要なのに画像が無いものは「画像なし」として飛ばす。"""
    started = time.perf_counter()
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    parser = parser_for(shop_id)
    items = load_master(master_path)
    if dictionary is not None:
        matcher = Matcher(items, aliases=dictionary.aliases(shop_id), excluded=dictionary.excluded(shop_id))
        refs = references if references is not None else dictionary.references(shop_id)
        digest = dictionary.digest(shop_id)
    else:
        matcher = Matcher(items)
        refs = references if references is not None else ReferenceIndex()
        digest = f"refs-{len(refs.entries)}"
    ledger = Ledger(data_dir / "ledger.json")
    observations, image_reports, warnings = [], [], []
    work = [(Path(p).name, Path(p), None) for p in images]
    local = {name for name, _, _ in work}
    work += [(c["name"], None, c["sha256"]) for c in (cached or []) if c.get("sha256") and c["name"] not in local]
    for name, path, known_sha in sorted(work, key=lambda w: w[0]):
        t0 = time.perf_counter()
        report = {"image": name, "status": "ok", "seconds": 0.0, "cached": False}
        if timeout_seconds is not None and t0 - started >= timeout_seconds:
            report["status"] = "未処理（時間上限）"   # 次回の実行で続きから
            image_reports.append(report)
            continue
        try:
            sha = known_sha or imaging.sha256_file(path)
            report["image_id"] = sha[:16]
            cache_path = data_dir / "parsed" / f"{sha}.{parser.version}.json"
            run_parse, why = ledger.should_parse(sha, parser.version, retry_failed=retry_failed)
            if not use_cache:
                row = ledger.get(sha)
                run_parse = not (row and row.get("status") == DUPLICATE)
            if not run_parse and why != "処理済み":
                report["status"] = why
                continue
            if path is None and (run_parse or not cache_path.exists()):
                report["status"] = f"画像なし（{why if run_parse else '読み取り結果が無い'}・次回取得）"
                continue
            if run_parse or not cache_path.exists():
                try:
                    cache = _parse(parser, path, sha, data_dir, matcher, ledger, shop_id)
                except Exception as exc:  # 読み込み失敗・OCR の途中停止：この画像だけ失敗
                    row = ledger.fail(sha, f"{type(exc).__name__}: {exc}", shop_id=shop_id, image_name=path.name)
                    report["status"] = f"失敗（{type(exc).__name__}: {exc}）・試行{row['attempts']}回"
                    continue
                finally:
                    ledger.save()
                if "duplicate_of" in cache:
                    report["status"] = f"重複画像（{cache['duplicate_of']} と同じ）"
                    continue
            else:
                cache = json.loads(cache_path.read_text(encoding="utf-8"))
                report["cached"] = True
            obs = [observation_from_dict(d) for d in cache["observations"]]
            identify(parser, obs, cache.get("slots", {}), matcher, refs, data_dir, shop_id)
            for o in obs:
                o.dictionary_version = digest
                apply_meta(o, (meta or {}).get(name, {}))
                o.fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                safety.basic_checks(o)
            safety.cross_checks(obs)
            observations.extend(obs)
            report.update(layout=cache.get("layout", ""), pop_date=cache.get("pop_date", ""),
                          layout_ok=cache.get("layout_ok", True), slots=len(obs))
            report["vectors"] = {k: v["vector"] for k, v in cache.get("slots", {}).items()}
            report["crop_paths"] = {k: v["crop_path"] for k, v in cache.get("slots", {}).items()}
        except Exception as exc:
            report["status"] = f"失敗（{type(exc).__name__}: {exc}）"
        finally:
            report["seconds"] = round(time.perf_counter() - t0, 2)
            image_reports.append(report)
    for o in observations:
        prev = (previous or {}).get(str(key(o)))
        safety.jump_check(o, prev.get("price") if prev else None)
        safety.finalize(o)
    prev = previous or {}
    current = {key(o): prev[str(key(o))] for o in observations if str(key(o)) in prev}
    effective = resolve(observations, current)
    drop = safety.count_drop((previous or {}).get("_slots"), len(observations))
    if drop:
        warnings.append(drop)
    return {"shop_id": shop_id, "observations": observations, "effective": effective,
            "images": image_reports, "warnings": warnings, "dictionary_version": digest,
            "timing": {"seconds": round(time.perf_counter() - started, 2)}}


def effective_state(result: dict, previous: dict | None = None) -> dict:
    """次回の previous（前回の有効価格と枠数）。今回有効価格が無い key は前回の値を残す。"""
    state = {k: v for k, v in (previous or {}).items() if k != "_slots"}
    for k, o in result["effective"].items():
        state[str(k)] = {"price": o.price, "when": _when(o), "image": o.image_name}
    state["_slots"] = len(result["observations"]) or (previous or {}).get("_slots")
    return state


def save_run(results: list[dict], data_dir: Path, run_id: str | None = None) -> Path:
    """runs/<run_id>/observations.json・summary.json に保存（確認画面・出力の入力になる）。"""
    run_id = run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(data_dir) / "runs" / run_id
    out.mkdir(parents=True, exist_ok=True)
    obs = [asdict(o) for r in results for o in r["observations"]]
    (out / "observations.json").write_text(json.dumps(obs, ensure_ascii=False, default=str, indent=0),
                                           encoding="utf-8")
    summary = [{k: v for k, v in r.items() if k not in ("observations", "effective")} for r in results]
    for s in summary:
        s["images"] = [{k: v for k, v in i.items() if k not in ("vectors", "crop_paths")} for i in s["images"]]
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, default=str, indent=1),
                                      encoding="utf-8")
    (Path(data_dir) / "runs" / "latest").write_text(run_id, encoding="utf-8")
    return out
