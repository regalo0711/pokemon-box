"""SNS POP の一括処理（スタッフは端末を使わない。GitHub Actions の別ワークフローから毎時実行する想定）。

  1. 非公開データ（認識辞書・処理済み台帳・承認記録・取り込み台帳）を Drive から復元
  2. Drive の POP 画像フォルダから新しい画像・変更された画像だけを取り込む（取り込み台帳の
     ファイルID・md5 で判定。変更の無い画像は取得も OCR もせず、保存済みの読み取り結果を使う）
  3. 確認シート「SNS投稿」から投稿URL・本文・日時を読む
  4. 確認シート「SNS確認」の判定（承認・修正・対象外・保留）を反映 → 認識辞書へ
  5. 新しい画像の OCR（読み取り済みの画像は読み直さない）
  6. 確認待ちだけを「SNS確認」に表示（記入中の行は残す）
  7. 承認済み・状態確定・24時間以内の価格だけを、比較シートの SNS 3店舗の列に反映
     （期限切れ・未承認・状態不明・店頭限定・カートン・停止・訂正前は比較から外す）
  8. 非公開データを Drive に保存

変更が何も無い回（新しい・変更された画像なし、「SNS確認」の判定に変化なし、「SNS投稿」に変化なし、
認識辞書に変化なし）は 5〜7 を省略し、報告に skipped（理由）を残す（期限切れの除外は毎回最初に行う）。
--force（または SNS_FORCE=1）で省略せずに全工程を行う（手動実行：Actions の「Run workflow」で force）。

各段階は独立して失敗を記録し、他の段階は続ける（ただし判定の反映に失敗したら、その判定の
元になった確認待ちを上書きしないよう 6 は行わない）。既存4店舗の更新とは別のジョブで、
SNS 3店舗の列以外は書かない。ログには件数だけを出す（公開リポジトリのため商品名・価格は出さない）。

  python -m pokemon_box.sns_ocr.job [--mode full|expire-only|dry-run] [--force] [--work <作業フォルダ>]
環境変数：ACCESS_TOKEN・SPREADSHEET_ID・SNS_DRIVE_FOLDER_ID（Drive の SNS フォルダ。
その中の「POP画像/<店舗>」が入力、「処理データ」に非公開データ、「確認用画像」に切り出し画像）。
"""
import argparse
from dataclasses import asdict
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

MODES = ("full", "expire-only", "dry-run", "ocr-check")
OCR_CHECK_FOLDER = "OCR確認"
OCR_CHECK_NAME = "ocr_check_result.json"   # 利用者が事前に作って共有したファイルを上書きする   # ocr-check の結果（非公開。Mac の結果との比較用）
IMAGES_FOLDER, STATE_FOLDER, CROPS_FOLDER = "POP画像", "処理データ", "確認用画像"
SOURCES_FILE, JOB_STATE_FILE = "sources.json", "job_state.json"   # 保存データ（state.KEEP）に含める
SKIP_REASON = "変更なし（新しい画像・判定・投稿・認識辞書）"


def _digest(value) -> str:
    import hashlib  # noqa: PLC0415
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _file_digest(path: Path) -> str:
    import hashlib  # noqa: PLC0415
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else ""


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _dictionary_digests(data_dir: Path, master_ids: set) -> dict:
    from .dictionary import Dictionary  # noqa: PLC0415
    from .registry import STORES  # noqa: PLC0415
    d = Dictionary(Path(data_dir) / "dictionary", master_ids=master_ids)
    return {shop: d.digest(shop) for shop in STORES}


def master_from_sheet(client, work: Path) -> Path:
    """商品マスタ（シート）を load_master が読める JSON に保存する（ローカルの作業フォルダだけ）。"""
    rows = client.get_values("商品マスタ!A:L")
    path = Path(work) / "master.json"
    path.write_text(json.dumps({"values": rows}, ensure_ascii=False), encoding="utf-8")
    return path


def _decided_ids(data_dir: Path) -> set:
    """判定済み（承認・修正・対象外）の確認ID。保留・承認取消・要再確認は含めない。"""
    from .review import decided_ids  # noqa: PLC0415
    return decided_ids(Path(data_dir) / "approved.log")


def _applied(data_dir: Path) -> dict:
    from .review import applied_state  # noqa: PLC0415
    return applied_state(Path(data_dir) / "approved.log")


def _settings_digest(client, master_path) -> str:
    """SNS 店舗の取得ON/OFF と商品マスタの要約。変われば省略しない（ON にした店舗・追加された商品の
    価格を次の変更まで待たせない）。"""
    from ..sheet_logging import read_layout  # noqa: PLC0415
    from .publish import _enabled  # noqa: PLC0415
    enabled = sorted(_enabled(read_layout(client)).items())
    master = hashlib.sha256(Path(master_path).read_bytes()).hexdigest() if master_path else ""
    return _digest([repr(enabled), master])


def _latest_observations(data_dir: Path):
    from .review import load_observations  # noqa: PLC0415
    runs = Path(data_dir) / "runs"
    dirs = sorted(p for p in runs.iterdir() if (p / "observations.json").is_file()) if runs.is_dir() else []
    return load_observations(dirs[-1] / "observations.json") if dirs else []


def _dictionary_counts(data_dir: Path) -> dict:
    """認識辞書の状態ごとの件数（ログ用。内容は出さない）。"""
    path = Path(data_dir) / "dictionary" / "dictionary.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8")).get("entries", []) if path.is_file() else []
    except (ValueError, AttributeError):
        return {}
    counts: dict = {}
    for e in entries if isinstance(entries, list) else []:
        key = str(e.get("status", "")) if isinstance(e, dict) else ""
        counts[key] = counts.get(key, 0) + 1
    return counts


def _source_links(data_dir: Path) -> dict:
    """画像ID（sha256 の先頭16文字）→ Drive の元の POP 画像のリンク（取り込み台帳から）。"""
    manifest = _read_json(Path(data_dir) / SOURCES_FILE)
    return {rec["sha256"][:16]: f"https://drive.google.com/file/d/{rec['file_id']}/view"
            for rec in manifest.values()
            if isinstance(rec, dict) and rec.get("sha256") and rec.get("file_id") and not rec.get("moved_to")}


def _crop_links(drive, folder_id: str | None, data_dir: Path, items) -> dict:
    """確認待ちの切り出し画像を Drive の「確認用画像」に置き、確認ID → リンク。同じ名前は再利用。
    サービスアカウントは Drive の容量を持たず新しいファイルを作れないことがあるため、置けなければ
    元の POP 画像（スタッフが Drive に置いたもの）へのリンクにする（「位置」列で枠を探す）。"""
    links, originals, can_upload = {}, None, folder_id is not None
    for rid, o in items:
        src = Path(data_dir) / o.crop_path if o.crop_path else None
        if can_upload and src and src.is_file():
            try:
                name = hashlib.sha256(rid.encode()).hexdigest()[:24] + ".png"
                found = drive.find(folder_id, name)
                fid = found["id"] if found else drive.upload(folder_id, name, src.read_bytes(), "image/png")["id"]
                links[rid] = f"https://drive.google.com/file/d/{fid}/view"
                continue
            except Exception:  # noqa: BLE001 - 容量なし等：以降は元画像へのリンク
                can_upload = False
        if originals is None:
            originals = _source_links(data_dir)
        if o.image_id in originals:
            links[rid] = originals[o.image_id]
    return links


def run_job(*, client, source, work: Path, master_path: Path | None = None, mode: str = "full",
            state=None, drive=None, crops_folder: str | None = None, now: datetime | None = None,
            log=print, force: bool = False, update_store_rows: bool = False) -> dict:
    """戻り値は段階ごとの件数・所要秒・失敗（ログ用。価格・商品名は含めない）。
    変更が無く省略した回は report["skipped"] に理由。force=True なら省略しない。"""
    from . import sheet_review  # noqa: PLC0415
    from .export import load_approved, master_names_from_lookup, to_price_records  # noqa: PLC0415
    from .review import apply_decisions, assign_ids  # noqa: PLC0415

    if mode not in MODES:
        raise ValueError(f"mode は {MODES} のいずれか")
    now = now or datetime.now(timezone.utc)
    work = Path(work)
    data, inbox = work / "data", work / "inbox"
    data.mkdir(parents=True, exist_ok=True)
    report: dict = {"mode": mode, "force": bool(force), "steps": {}, "errors": []}

    def step(name, fn):
        t = time.perf_counter()
        try:
            out = fn()
            report["steps"][name] = {"seconds": round(time.perf_counter() - t, 1), **(out or {})}
            return True
        except Exception as exc:  # 段階ごとに失敗を記録して続ける
            report["steps"][name] = {"seconds": round(time.perf_counter() - t, 1), "failed": True}
            report["errors"].append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
            return False

    ctx: dict = {}
    if mode == "ocr-check":
        return _ocr_check(client=client, source=source, work=work, master_path=master_path, drive=drive,
                          report=report, step=step)
    if mode != "dry-run":
        # 期限切れ（24時間）の除外は最初に、商品マスタ・保存データ・画像に依存せず行う
        def expire():
            from .publish import expire_only  # noqa: PLC0415
            out = expire_only(client, now)
            return {k: v for k, v in out.items() if isinstance(v, int)} if isinstance(out, dict) else {}
        step("期限切れ除外", expire)
        if mode == "expire-only":
            return report
    def restore():
        restored = state.load(data)
        counts = _dictionary_counts(data)
        if not counts.get("approved"):
            log("::warning title=SNS::認識辞書の承認済み登録が0件です（保存データが無い・移動された可能性。"
                "初回でなければ処理データの sns_state.tar.gz を確認してください）")
        return {"restored": restored, "dictionary": counts.get("approved", 0)}
    if state is not None and not step("復元", restore):
        report["errors"].append("復元に失敗したため、以降の処理と保存を行わない（期限切れの除外だけ実施）")
        return report
    def load_master_step():
        from .matching import load_master  # noqa: PLC0415
        ctx["master"] = master_path or master_from_sheet(client, work)
        ctx["names"] = master_names_from_lookup(ctx["master"])
        ctx["display"] = {m.product_id: m.name for m in load_master(ctx["master"])}
        return {"products": len(ctx["display"])}
    if not step("商品マスタ", load_master_step):
        return report
    names, master_display = ctx["names"], ctx["display"]

    if mode == "dry-run":
        step("画像一覧", lambda: {"images": len(source.list_images())})
        return report

    skipped = False
    if mode == "full":
        sources_path, job_state_path = data / SOURCES_FILE, data / JOB_STATE_FILE
        before = _read_json(job_state_path)
        manifest_before = _file_digest(sources_path)
        step("シート準備", lambda: {"created": len(sheet_review.ensure_tabs(client))})

        def intake():
            from .run import need_file_for  # noqa: PLC0415
            from .source import sync  # noqa: PLC0415
            new = sync(source, inbox, manifest_path=sources_path, need_file=need_file_for(data))
            ctx["new_images"] = len(new)
            return {"new": len(new)}
        intake_ok = step("画像取込", intake)

        def posts():
            ctx["posts"] = sheet_review.read_posts(client)
            ctx["posts_digest"] = _digest(ctx["posts"])
            return {"images": sum(len(v) for v in ctx["posts"].values())}
        posts_ok = step("投稿情報", posts)

        def decisions():
            from .dictionary import Dictionary  # noqa: PLC0415
            by_id = assign_ids(_latest_observations(data))
            decs, errs = sheet_review.read_decisions(client, master_ids=set(master_display), known_ids=set(by_id),
                                                     observations_by_id=by_id, master=master_display,
                                                     applied=_applied(data))
            ctx["decisions_digest"] = _digest([repr(d) for d in decs] + [repr(e) for e in errs])
            if not decs and not errs:
                return {"decisions": 0}
            if ctx["decisions_digest"] == before.get("decisions") and not force:
                return {"decisions": 0, "unchanged": len(decs) + len(errs)}   # 前回反映済み（保留・誤りの行）
            summary = apply_decisions(decs, by_id, dictionary=Dictionary(data / "dictionary",
                                                                          master_ids=set(master_display)),
                                      approved_path=data / "approved", master=master_display, data_dir=data)
            if state is not None:        # 判定を確定保存してから、シートの行を「反映済み」にする
                state.save(data)
            sheet_review.mark_applied(client, sheet_review.outcomes(summary, errs))
            return {"decisions": len(decs), "approved": summary.get("approved", 0),
                    "errors": len(errs) + len(summary.get("errors", []))}
        decided_ok = step("判定反映", decisions)

        def changes():
            ctx["dictionary_digest"] = _dictionary_digests(data, set(master_display))
            ctx["settings_digest"] = _settings_digest(client, ctx["master"])
            found = {"new_images": ctx.get("new_images", 0),
                     "settings": int(ctx["settings_digest"] != before.get("settings")),
                     "posts": int(ctx.get("posts_digest") != before.get("posts")),
                     "decisions": int(ctx.get("decisions_digest") != before.get("decisions")),
                     "dictionary": sum(1 for k, v in ctx["dictionary_digest"].items()
                                       if (before.get("dictionary") or {}).get(k) != v)}
            ctx["changed"] = {k: v for k, v in found.items() if v}
            return {"changed": len(ctx["changed"])}
        changes_ok = step("変更確認", changes)
        skipped = (not force and bool(before) and not before.get("incomplete") and intake_ok and posts_ok and decided_ok and changes_ok
                   and not ctx.get("changed"))
        if skipped:
            report["skipped"] = SKIP_REASON
        else:
            report["changes"] = ctx.get("changed", {}) if before else {"first_run": 1}

        def ocr():
            from .run import run  # noqa: PLC0415
            _, results = run(inbox, data, ctx["master"], meta_by_shop=ctx.get("posts"), time_limit=480,
                             sources=_read_json(sources_path))
            ctx["observations"] = [o for r in results for o in r["observations"]]
            counts: dict = {}
            for o in ctx["observations"]:
                counts[str(o.review)] = counts.get(str(o.review), 0) + 1
            images = [i for r in results for i in r["images"]]
            ctx["unfinished"] = sum(1 for i in images if str(i["status"]).startswith("未処理"))
            return {"unfinished": ctx["unfinished"],"rows": len(ctx["observations"]), **counts,
                    "images": len(images), "ocr": sum(1 for i in images if i["status"] == "ok" and not i["cached"]),
                    "failed_images": sum(1 for i in images if i["status"].startswith("失敗"))}
        if not skipped:
            step("読み取り", ocr)

        if not skipped and decided_ok and "observations" in ctx:
            def queue():
                decided, applied = _decided_ids(data), _applied(data)
                links = {}
                if drive is not None:
                    links = _crop_links(drive, crops_folder, data,
                                        sheet_review.queue_targets(ctx["observations"], decided_ids=decided,
                                                                   applied=applied, include_auto=True, now=now))
                return sheet_review.write_queue(client, ctx["observations"], master=master_display,
                                                decided_ids=decided, crop_links=links,
                                                applied=applied, now=now, include_auto=True)
            step("確認待ち表示", queue)

    def publish():
        from .publish import publish_sns  # noqa: PLC0415
        current, history, skipped = to_price_records(load_approved(data), now=now, master_names=names)
        out = publish_sns(client, current, history, now=now, update_store_rows=update_store_rows)
        return {"current": len(current), "history": len(history), "not_compared": len(skipped),
                **({k: v for k, v in out.items() if isinstance(v, int)} if isinstance(out, dict) else {})}
    if skipped:
        report["steps"]["価格反映"] = {"seconds": 0.0, "skipped": True}
    else:
        step("価格反映", publish)

    if mode == "full" and not skipped:
        # 全工程が成功した回だけ「処理済みの状態」を記録する。失敗した回は incomplete を付け、
        # 次回は変更が無くても省略しない（確認待ち表示・価格反映の失敗を次回やり直す）
        done = ({"posts": ctx.get("posts_digest"), "decisions": ctx.get("decisions_digest"),
                 "dictionary": ctx.get("dictionary_digest"), "settings": ctx.get("settings_digest"),
                 "completed_at": now.isoformat(timespec="seconds")}
                if not report["errors"] and not ctx.get("unfinished") else {**before, "incomplete": True})
        (data / JOB_STATE_FILE).write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8")
    if state is not None:
        if skipped and _file_digest(data / SOURCES_FILE) == manifest_before:
            report["steps"]["保存"] = {"seconds": 0.0, "skipped": True}     # 何も変わっていない
        else:
            step("保存", lambda: state.save(data) or {})
    return report


def _ocr_check(*, client, source, work, master_path, drive, report, step) -> dict:
    """実行環境（GitHub の Tesseract）での認識結果を確かめる：保存データを使わず、まっさらな作業フォルダで
    全画像を読み、観測を非公開の Drive フォルダへ置く。シート・保存データ・承認には書かない。"""
    import platform  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    from .run import run  # noqa: PLC0415
    from .source import sync  # noqa: PLC0415
    work = Path(work)
    inbox, data = work / "inbox", work / "data"
    ctx: dict = {}
    if not step("商品マスタ", lambda: ctx.update(master=master_path or master_from_sheet(client, work)) or {}):
        return report
    step("画像取込", lambda: {"new": len(sync(source, inbox))})

    def ocr():
        _, results = run(inbox, data, ctx["master"], time_limit=1500)
        ctx["results"] = results
        obs = [o for r in results for o in r["observations"]]
        counts: dict = {}
        for o in obs:
            counts[str(o.review)] = counts.get(str(o.review), 0) + 1
        return {"rows": len(obs), **counts, "images": sum(len(r["images"]) for r in results)}
    if not step("読み取り", ocr):
        return report
    tess = os.environ.get("SNS_OCR_TESSERACT", "tesseract")
    try:
        version = subprocess.run([tess, "--version"], capture_output=True, text=True, timeout=30).stdout.split("\n")[0]
    except Exception:  # noqa: BLE001
        version = "unknown"
    payload = {"tesseract": version, "platform": platform.platform(), "steps": report["steps"],
               "observations": [{k: str(v) for k, v in asdict(o).items()}
                                for r in ctx["results"] for o in r["observations"]]}
    report["tesseract"] = version
    if drive is not None and os.environ.get("SNS_DRIVE_FOLDER_ID"):
        def upload():
            # 事前に用意した（利用者が所有する）ファイルを上書きする。サービスアカウントは Drive の容量が
            # 無く、新しいファイルを作れないことがあるため。無ければ作成を試す。
            folder = drive.folder(os.environ["SNS_DRIVE_FOLDER_ID"], OCR_CHECK_FOLDER)
            found = drive.find(folder, OCR_CHECK_NAME)
            drive.upload(folder, OCR_CHECK_NAME, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                         "application/json", file_id=found["id"] if found else None)
            return {"uploaded": 1, "replaced": int(found is not None)}
        step("結果保存", upload)
    else:
        (work / "ocr_check.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.job")
    ap.add_argument("--mode", default=os.environ.get("SNS_MODE", "full"), choices=MODES)
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--force", action="store_true",
                    default=os.environ.get("SNS_FORCE", "").strip().lower() in ("1", "true", "yes"),
                    help="変更が無くても読み取り・確認待ち・価格反映を行う（手動実行用）")
    ap.add_argument("--update-store-rows", action="store_true",
                    default=os.environ.get("SNS_UPDATE_STORE_ROWS", "").strip().lower() in ("1", "true", "yes"),
                    help="設定・ログの SNS 店舗行の最終更新日時・取得状態も書く（基準ショップの鮮度判定用）")
    ap.add_argument("--quiet-log", action="store_true", help="件数だけを出す（公開ログ用。既定でも価格は出さない）")
    a = ap.parse_args(argv)
    from ..sheets import SheetsClient  # noqa: PLC0415
    from .source import DriveSource  # noqa: PLC0415
    from .state import Drive, DriveState  # noqa: PLC0415
    token, sheet_id, folder = (os.environ.get(k, "") for k in ("ACCESS_TOKEN", "SPREADSHEET_ID",
                                                              "SNS_DRIVE_FOLDER_ID"))
    if not (token and sheet_id and folder):
        print("::error::ACCESS_TOKEN・SPREADSHEET_ID・SNS_DRIVE_FOLDER_ID が必要です")
        return 2
    drive = Drive(token)
    work = a.work or Path(tempfile.mkdtemp(prefix="sns-job-"))
    report = run_job(client=SheetsClient(sheet_id, token),
                     source=DriveSource(drive.folder(folder, IMAGES_FOLDER), token),
                     work=work, mode=a.mode, state=DriveState(drive, drive.folder(folder, STATE_FOLDER)),
                     drive=drive, crops_folder=drive.folder(folder, CROPS_FOLDER), force=a.force,
                     update_store_rows=a.update_store_rows)
    print(json.dumps(report, ensure_ascii=False))
    for err in report["errors"]:
        print(f"::warning title=SNS::{err}")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
