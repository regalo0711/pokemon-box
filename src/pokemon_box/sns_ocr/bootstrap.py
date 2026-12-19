"""初期認識データの構築：目視で作成した正解データ（確認済みの行だけ）から認識辞書を作る。

  python -m pokemon_box.sns_ocr.bootstrap --private <非公開フォルダ> --data <データフォルダ> \
      --images tuning|all|<画像名,画像名…|画像名一覧ファイル> [--dry-run]

辞書は <データフォルダ>/dictionary/ に置く（--dictionary で変更可。公開リポジトリの外に置く）。
  ・登録するのは confidence=certain かつ商品IDがあり、商品マスタに存在する行だけ。不確かな行は
    登録せず「確認待ちの候補」として一覧に出す
  ・だるま長野・番長：Parser が切り出した商品画像（枠 r{行}c{列}）を参照画像として登録
  ・メゾン：POP の表記（略称・省略名）を店舗別の別名、OCR の誤認識を ocr_correction として登録。
    9種まとめ商品は商品マスタに追加せず対象外データとして登録
  ・店舗・レイアウトごとに POP テンプレートを1件
  ・--images tuning なら調整用の画像だけを使う（未知画像での評価を正しく行うため）
  ・再実行しても重複しない（店舗・種類・商品・出典が同じものは登録済みとして扱う）

運用辞書への引き継ぎ（評価用に作った辞書 → 運用のデータフォルダ）：

  python -m pokemon_box.sns_ocr.bootstrap seed --from <辞書フォルダ> --to <データフォルダ> \
      --reviewer <引き継ぎ担当> [--master <商品マスタCSV>] [--pack <sns_state.tar.gz>] [--dry-run]

  ・引き継ぐのは目視で確認した承認済みエントリだけ（確認者があり、根拠が「目視」または「確認画面で承認」）。
    確認待ち（pending）は引き継がない。商品ID・表記・出典・根拠・確認者は元のまま（seeded_from に元の
    エントリID・辞書版・引き継ぎ担当を記録）。--master を付けると商品マスタに無い商品IDは引き継がない
  ・元の辞書で取り消し済みのエントリは取り消し済みとして引き継ぐ（表記の取り消しが同じ表記の承認にも効く
    ように、登録・取り消しを元の版の順に再生する）。運用側で取り消したものは復活させない
  ・再実行しても重複しない（同じ内容のエントリは登録済み）
  ・--pack：引き継いだデータフォルダを Drive の保存データ（sns_state.tar.gz）の形で書き出す
    （Drive にまだ保存データが無いときの初回投入用。既にあるときは上書きせず、復元したフォルダに seed する）

管理者による辞書エントリの取り消し：

  python -m pokemon_box.sns_ocr.bootstrap revoke --to <データフォルダ> --entry <エントリID> --reviewer <名前> --reason <理由>
"""
import argparse
import csv
import difflib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from . import imaging
from .dictionary import Dictionary
from .matching import Matcher, ReferenceIndex, label_key, load_master

REVIEWER = "初期登録（正解データ・目視 2026-12-19）"
STORES = ("daruma_nagano", "bancho", "maison")
IMAGE_STORES = {"daruma_nagano", "bancho"}
EXCLUDED_REASON = "9種まとめ商品（商品マスタ対象外）"
OCR_EVIDENCE = "OCR誤認識→正解（目視）"
OCR_MIN_SIMILARITY = 0.75   # OCR 文字列と正解の商品名の類似度の下限
OCR_MARGIN = 0.15           # 正解の商品と、2番目に近い別商品との類似度の差の下限

TEMPLATE_INFO = {
    "daruma_nagano": {"detection": "赤字の価格の行（R-G≥100・R-B≥80）→ 格子位置", "grid": "列×行（価格の行から算出）",
                      "colours": "価格=赤字（背景は羊皮紙／金色で可変）", "identify": "参照画像（全体特徴→ORB 幾何整合）",
                      "condition": "画像に無い（投稿本文から）", "date": "画像に無い（投稿本文から）"},
    "bancho": {"detection": "横長の黄帯・赤帯（充填率・文字色の純度・高さ）", "grid": "黄帯の格子位置",
               "colours": "pokemon: 黄=シュリンクあり/赤=なし、one_piece: 黄=テープ付きBOX/赤=カートン、special: 黄のみ未開封",
               "identify": "参照画像（全体特徴→ORB 幾何整合）", "condition": "凡例の文字", "date": "右下 YYYY.MM.DD"},
    "maison": {"detection": "白文字の行→「¥価格」の行を基準に左=状態ラベル・上=商品名",
               "grid": "価格の行の格子位置", "colours": "白文字", "identify": "商品名 OCR＋商品マスタ＋店舗別辞書",
               "condition": "ラベルの文字", "date": "右上 YYYY/MM/DD / ページ", "price_kinds": "通常・店頭限定・PickUp（表題）"},
}


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _select_images(spec: str, shop: str, all_names: list[str], split: dict) -> list[str]:
    if spec == "all":
        return list(all_names)
    if spec == "tuning":
        tuning = set(split.get(shop, []))
        return [n for n in all_names if n in tuning]
    path = Path(spec)
    names = path.read_text(encoding="utf-8").split() if path.is_file() else [s.strip() for s in spec.split(",")]
    wanted = {n for n in names if n}
    return [n for n in all_names if n in wanted]


def _slot_rows(rows: list[dict]) -> dict:
    """{(image, page, row, col): [正解行…]}"""
    out = defaultdict(list)
    for r in rows:
        out[(r["image"], r.get("page", ""), int(r["row"]), int(r["col"]))].append(r)
    return out


def _certain(rows: list[dict], master_ids: set) -> tuple[str, str]:
    """(商品ID, 登録しない理由)。枠の全ての行が確認済みで同じ商品IDのときだけ。"""
    pids = {r["product_id"] for r in rows}
    if any(r["confidence"] != "certain" for r in rows):
        return "", "確認済みでない（confidence≠certain）"
    if len(pids) != 1 or not next(iter(pids)):
        return "", "商品IDなし" if pids == {""} else "枠内で商品IDが一致しない"
    pid = next(iter(pids))
    if pid not in master_ids:
        return "", f"商品マスタに無い商品ID（{pid}）"
    return pid, ""


def _is_nine_set(rows: list[dict]) -> bool:
    text = " ".join(r["notes"] + " " + r["raw_name"] for r in rows)
    return "9種" in text and ("マスタ該当なし" in text or "まとめ" in text)


def _parse(shop: str, path: Path, matcher):
    from .registry import parser_for  # noqa: PLC0415
    from .stores.base import Context  # noqa: PLC0415
    sha = imaging.sha256_file(path)
    parser = parser_for(shop)
    result = parser.parse(imaging.load(path), Context(shop, path.name, sha[:16], matcher, ReferenceIndex(), {}))
    return sha, parser.version, result


def _ocr_candidate(ocr_raw: str, pid: str, gt_label: str, matcher: Matcher) -> tuple[bool, str]:
    """OCR の文字列が正解の商品だと明らかに分かるか（類似度が高く、別商品との差が十分）。"""
    key = label_key(ocr_raw)
    if len(key) < 2:
        return False, "OCR文字列が短い"
    found, method, _ = matcher.match_name(ocr_raw, game="pokemon")
    if found == pid:
        return False, f"すでに照合できる（{method}）"
    if found:
        return False, f"別の商品に照合される（{found}）"
    item = matcher.by_id[pid]
    own = max(difflib.SequenceMatcher(None, key, label_key(t)).ratio() for t in (item.name, *item.aliases, gt_label))
    others = [s for p, s in matcher.candidates_for_name(ocr_raw, k=5) if p != pid]
    second = max(others, default=0.0)
    if own < OCR_MIN_SIMILARITY:
        return False, f"正解との類似度が低い（{own:.2f}）"
    if own - second < OCR_MARGIN:
        return False, f"別商品と紛らわしい（{own:.2f}／{second:.2f}）"
    return True, f"類似度{own:.2f}（次点{second:.2f}）"


def build(private: Path, dictionary: Dictionary | None, *, images: str, stores=STORES,
          observations_csv: Path | None = None, log=print) -> dict:
    """辞書に登録（dictionary=None なら試行のみ）。戻り値は集計。"""
    master_items = load_master(private / "master_lookup.csv")
    master_ids = {it.product_id for it in master_items}
    names = {it.product_id: it.name for it in master_items}
    matcher = Matcher(master_items)
    split = json.loads((private / "ground_truth" / "split.json").read_text(encoding="utf-8"))
    report = {"images": images, "added": Counter(), "existing": Counter(), "skipped": [], "pending": [], "labels": [],
              "used_images": {}}

    def plan(_kind, _shop, _fn, **kw):
        if _kind != "reference":
            report["labels"].append({"shop": _shop, "kind": _kind, "label": kw.get("label", ""),
                                     "product_id": kw.get("product_id", ""), "source": kw.get("source", "")})
        if dictionary is None:
            report["added"][f"{_shop}/{_kind}"] += 1
            return
        before = len(dictionary.entries())
        _fn(**kw)
        report["added" if len(dictionary.entries()) > before else "existing"][f"{_shop}/{_kind}"] += 1

    for shop in stores:
        paths = sorted((private / "images" / shop).glob("*.jpeg"))
        chosen = set(_select_images(images, shop, [p.name for p in paths], split))
        report["used_images"][shop] = sorted(chosen)
        truth = _slot_rows([r for r in _read_csv(private / "ground_truth" / f"{shop}.csv") if r["image"] in chosen])
        parsed = {}
        for path in paths:
            if path.name in chosen:
                log(f"[{shop}] 読み取り {path.name}")
                parsed[path.name] = _parse(shop, path, matcher)
        layouts = defaultdict(set)
        for name, (sha, version, result) in parsed.items():
            layouts[(result.layout or "unknown", version)].add(name)
        for (layout, version), imgs in sorted(layouts.items()):
            info = dict(TEMPLATE_INFO.get(shop, {}), layout=layout, parser_version=version, images=sorted(imgs))
            if dictionary is None:
                report["added"][f"{shop}/template"] += 1
            else:
                before = len(dictionary.entries())
                dictionary.add_template(shop_id=shop, name=f"{layout} ({version})", info=info, reviewer=REVIEWER)
                report["added" if len(dictionary.entries()) > before else "existing"][f"{shop}/template"] += 1

        ocr_raw = defaultdict(set)   # (image, row, col) → {(ページ, OCR の商品名)}（メゾン）

        def ocr_texts(image, page, row, col):
            """同じ枠の OCR の商品名（ページを読めなかった結果は画像・行・列で対応させる）。"""
            return {t for p, t in ocr_raw.get((image, row, col), set()) if not p or not page or p == page}

        if shop == "maison":
            for name, (_, _, result) in parsed.items():
                for o in result.observations:
                    if o.raw_name:
                        ocr_raw[(name, o.row, o.col)].add((o.page, o.raw_name))
            if observations_csv and observations_csv.exists():
                for r in _read_csv(observations_csv):
                    if r["image_name"] in chosen and r["raw_name"]:
                        ocr_raw[(r["image_name"], int(r["row"]), int(r["col"]))].add((r.get("page", ""), r["raw_name"]))

        for key, rows in sorted(truth.items()):
            image, page, row, col = key
            slot = f"r{row}c{col}"
            label = rows[0]["raw_name"]
            where = f"{image} {page + ' ' if page else ''}{slot}"
            pid, why = _certain(rows, master_ids)
            if shop == "maison" and not pid and _is_nine_set(rows):
                labels = {label} | ocr_texts(*key)
                for text in sorted(labels):
                    if len(label_key(text)) < 2:
                        continue
                    plan("excluded", shop, getattr(dictionary, "add_excluded", None), shop_id=shop, label=text,
                         reason=EXCLUDED_REASON, reviewer=REVIEWER, source=where)
                continue
            if not pid:
                report["pending"].append({"shop": shop, "where": where, "raw_name": label, "reason": why})
                continue
            if shop in IMAGE_STORES:
                sha, version, result = parsed[image]
                crop, vec = result.crops.get(slot), result.vectors.get(slot)
                if crop is None or vec is None or getattr(crop, "size", 0) == 0:
                    report["skipped"].append({"shop": shop, "where": where, "raw_name": label,
                                              "reason": "商品画像の切り出しなし"})
                    continue
                plan("reference", shop, getattr(dictionary, "add_reference", None), shop_id=shop, product_id=pid,
                     crop=crop, vector=vec, source=f"{sha[:16]}:{image} {slot}",
                     evidence=f"正解データ（目視）：{label}／{version}", reviewer=REVIEWER,
                     official_name=names[pid])
                continue
            # メゾン：POP の表記を店舗別の別名に（商品マスタの名前そのものは不要）
            found, method, _ = matcher.match_name(label, game="pokemon")
            if found == pid and method == "name":
                report["skipped"].append({"shop": shop, "where": where, "raw_name": label,
                                          "reason": "商品マスタの名前と同じ（別名不要）"})
            else:
                plan("alias", shop, getattr(dictionary, "add_alias", None), shop_id=shop, label=label,
                     product_id=pid, kind="alias", source=where, evidence="POPの表記（正解データ・目視）",
                     reviewer=REVIEWER, official_name=names[pid])
            for text in sorted(ocr_texts(*key)):
                ok, note = _ocr_candidate(text, pid, label, matcher)
                if not ok:
                    if not note.startswith("すでに照合できる"):
                        report["skipped"].append({"shop": shop, "where": where, "raw_name": text,
                                                  "reason": f"OCR誤認識として登録しない：{note}"})
                    continue
                plan("ocr_correction", shop, getattr(dictionary, "add_alias", None), shop_id=shop, label=text,
                     product_id=pid, kind="ocr_correction", source=where, evidence=f"{OCR_EVIDENCE}：{label}（{note}）",
                     reviewer=REVIEWER, official_name=names[pid])
    if dictionary is not None:
        dictionary.save()
    return report


HUMAN_MARKS = ("目視", "確認画面で承認")
SEED_KINDS = ("reference", "alias", "ocr_correction", "excluded", "template")


def human_confirmed(e: dict) -> bool:
    """目視の正解データ・確認画面での承認から作られたエントリか（確認者と根拠で判定）。"""
    reviewer = (e.get("reviewer") or "").strip()
    return bool(reviewer) and any(m in reviewer + " " + (e.get("evidence") or "") for m in HUMAN_MARKS)


def seed(src_root: Path, dst: Dictionary, *, seeded_by: str, log=print) -> dict:
    """評価用辞書（src_root）の目視確認済みエントリを運用辞書（dst）へ引き継ぐ。"""
    if not (seeded_by or "").strip():
        raise ValueError("引き継ぎ担当（--reviewer）が必要")
    src_root = Path(src_root)
    if not (src_root / Dictionary.FILE).is_file():
        raise FileNotFoundError(f"辞書がない：{src_root / Dictionary.FILE}")
    src = Dictionary(src_root, autosave=False, allow_inside_repo=False)
    report = {"from_version": src.version, "added": Counter(), "existing": Counter(), "revoked": Counter(),
              "skipped": []}
    events = []
    for e in src.entries():
        if e["status"] == "pending":
            report["skipped"].append((e["id"], "確認待ち（pending）"))
            continue
        if e["kind"] not in SEED_KINDS or e["status"] not in ("approved", "revoked"):
            report["skipped"].append((e["id"], f"対象外の種類・状態（{e['kind']}/{e['status']}）"))
            continue
        if not human_confirmed(e):
            report["skipped"].append((e["id"], "目視確認の記録が無い"))
            continue
        events.append((int(e.get("version_added") or 0), 0, e))
        if e["status"] == "revoked":
            events.append((int(e.get("version_revoked") or 10 ** 9), 1, e))
    new_ids: dict = {}
    for _, is_revoke, e in sorted(events, key=lambda x: (x[0], x[1])):
        key = f"{e['shop_id']}/{e['kind']}"
        if is_revoke:
            if e["id"] in new_ids and not dst.is_revoked(new_ids[e["id"]]):
                dst.revoke(new_ids[e["id"]], reviewer=e.get("revoked_by") or seeded_by,
                           reason=f"{e.get('revoke_reason') or '取り消し'}（引き継ぎ元 {e['id']} で取り消し済み）")
                report["revoked"][key] += 1
            continue
        crop = None
        if e["kind"] == "reference" and e.get("crop_path"):
            path = (src_root / e["crop_path"]).resolve()
            if src_root.resolve() in path.parents and path.is_file():
                crop = path.read_bytes()
        try:
            new_id, added = dst.import_entry(e, crop_png=crop, provenance={
                "entry_id": e["id"], "dictionary_version": src.version, "seeded_by": seeded_by})
        except ValueError as exc:
            report["skipped"].append((e["id"], str(exc)))
            continue
        new_ids[e["id"]] = new_id
        report["added" if added else "existing"][key] += 1
    dst.save()
    return report


def seed_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.bootstrap seed",
                                 description="評価用の認識辞書（目視確認済みのエントリ）を運用のデータフォルダへ引き継ぐ")
    ap.add_argument("--from", dest="src", required=True, type=Path, help="引き継ぎ元の辞書フォルダ（dictionary.json がある所）")
    ap.add_argument("--to", required=True, type=Path, help="運用のデータフォルダ（<to>/dictionary に入れる）")
    ap.add_argument("--reviewer", required=True)
    ap.add_argument("--master", type=Path, default=None, help="商品マスタCSV（無い商品IDは引き継がない）")
    ap.add_argument("--pack", type=Path, default=None, help="保存データ（sns_state.tar.gz）として書き出す先")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    import shutil  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    master_ids = {it.product_id for it in load_master(a.master)} if a.master else None
    if master_ids is None:
        print("注意：--master が無いため商品マスタとの照合をしない", file=sys.stderr)
    root = a.to / "dictionary"
    tmp = None
    if a.dry_run:               # 試行：運用の辞書の写しに対して行い、元は変えない
        tmp = tempfile.TemporaryDirectory()
        if root.exists():
            shutil.copytree(root, Path(tmp.name) / "dictionary")
        root = Path(tmp.name) / "dictionary"
    try:
        dst = Dictionary(root, master_ids=master_ids, autosave=False)
        before = dst.version
        report = seed(a.src, dst, seeded_by=a.reviewer, log=lambda m: print(m, file=sys.stderr))
        print(f"== 辞書の引き継ぎ（元の版 {report['from_version']} → 運用の版 {before}→{dst.version}"
              f"{'・試行のみ' if a.dry_run else ''}）")
        print("追加:", json.dumps(dict(sorted(report["added"].items())), ensure_ascii=False))
        print("登録済み（重複せず）:", json.dumps(dict(sorted(report["existing"].items())), ensure_ascii=False))
        print("取り消し済みとして引き継ぎ:", json.dumps(dict(sorted(report["revoked"].items())), ensure_ascii=False))
        print(f"引き継がなかった {len(report['skipped'])}件")
        for eid, why in report["skipped"]:
            print(f"  {eid} … {why}")
        for shop in STORES:
            print(f"  {shop} digest={dst.digest(shop)}")
        if a.pack and not a.dry_run:
            from .state import pack  # noqa: PLC0415
            a.pack.parent.mkdir(parents=True, exist_ok=True)
            a.pack.write_bytes(pack(a.to))
            print(f"保存データ {a.pack}（{a.pack.stat().st_size}バイト）")
    finally:
        if tmp is not None:
            tmp.cleanup()
    return 0


def revoke_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.bootstrap revoke",
                                 description="認識辞書のエントリを取り消す（削除せず履歴に残す・管理者用）")
    ap.add_argument("--to", required=True, type=Path, help="データフォルダ")
    ap.add_argument("--entry", required=True)
    ap.add_argument("--reviewer", required=True)
    ap.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    d = Dictionary(a.to / "dictionary")
    d.revoke(a.entry, reviewer=a.reviewer, reason=a.reason)
    print(f"取り消し {a.entry}（辞書版 {d.version}）")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "seed":
        return seed_main(argv[1:])
    if argv and argv[0] == "revoke":
        return revoke_main(argv[1:])
    ap = argparse.ArgumentParser(description="正解データ（目視）から初期の認識辞書を作る")
    ap.add_argument("--private", required=True, type=Path)
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--dictionary", type=Path, default=None, help="辞書フォルダ（既定 <data>/dictionary）")
    ap.add_argument("--images", default="tuning", help="tuning | all | 画像名,… | 画像名一覧ファイル")
    ap.add_argument("--stores", default=",".join(STORES))
    ap.add_argument("--observations", type=Path, default=None,
                    help="メゾンの OCR 結果 CSV（既定 <private>/results_v3/maison_observations.csv）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    root = a.dictionary or (a.data / "dictionary")
    obs_csv = a.observations or (a.private / "results_v3" / "maison_observations.csv")
    dictionary = None
    if not a.dry_run:
        master_ids = {it.product_id for it in load_master(a.private / "master_lookup.csv")}
        dictionary = Dictionary(root, master_ids=master_ids, autosave=False)
    report = build(a.private, dictionary, images=a.images, stores=a.stores.split(","), observations_csv=obs_csv,
                   log=lambda m: print(m, file=sys.stderr))
    print(f"== 初期認識データ（images={a.images}{'・試行のみ' if a.dry_run else ''}）")
    print("登録" + ("予定" if a.dry_run else "") + ":", json.dumps(dict(sorted(report["added"].items())), ensure_ascii=False))
    if report["existing"]:
        print("登録済み（重複せず）:", json.dumps(dict(sorted(report["existing"].items())), ensure_ascii=False))
    for x in report["labels"]:
        print(f"  [{x['shop']}/{x['kind']}] {x['label'][:30]} → {x['product_id'] or '（対象外）'}  ({x['source']})")
    print(f"確認待ちの候補（登録しない） {len(report['pending'])}件")
    for p in report["pending"]:
        print(f"  [{p['shop']}] {p['where']} {p['raw_name'][:30]} … {p['reason']}")
    print(f"登録しなかった行 {len(report['skipped'])}件")
    reasons = Counter((s["shop"], s["reason"].split("（")[0]) for s in report["skipped"])
    for (shop, reason), n in sorted(reasons.items()):
        print(f"  [{shop}] {reason}: {n}")
    for s in report["skipped"]:
        if s["reason"].startswith("OCR") or s["reason"].startswith("商品画像"):
            print(f"    {s['where']} {s['raw_name'][:30]} … {s['reason']}")
    if dictionary is not None:
        print(f"辞書 {root} 版 {dictionary.version}")
        for shop in a.stores.split(","):
            print(f"  {shop} digest={dictionary.digest(shop)}")
        out = dict(report, added=dict(report["added"]), existing=dict(report["existing"]), version=dictionary.version)
        (root / "bootstrap_report.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
