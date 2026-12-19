"""SNS POP の一括処理（スタッフは端末を使わない。GitHub Actions の別ワークフローから毎時実行する想定）。

  1. 非公開データ（認識辞書・処理済み台帳・承認記録）を Drive から復元
  2. Drive の POP 画像フォルダから新しい画像だけを取り込む
  3. 確認シート「SNS投稿」から投稿URL・本文・日時を読む
  4. 確認シート「SNS確認」の判定（承認・修正・対象外・保留）を反映 → 認識辞書へ
  5. 新しい画像の OCR（読み取り済みの画像は読み直さない）
  6. 確認待ちだけを「SNS確認」に表示（記入中の行は残す）
  7. 承認済み・状態確定・24時間以内の価格だけを、比較シートの SNS 3店舗の列に反映
     （期限切れ・未承認・状態不明・店頭限定・カートン・停止・訂正前は比較から外す）
  8. 非公開データを Drive に保存

各段階は独立して失敗を記録し、他の段階は続ける（ただし判定の反映に失敗したら、その判定の
元になった確認待ちを上書きしないよう 6 は行わない）。既存4店舗の更新とは別のジョブで、
SNS 3店舗の列以外は書かない。ログには件数だけを出す（公開リポジトリのため商品名・価格は出さない）。

  python -m pokemon_box.sns_ocr.job [--mode full|expire-only|dry-run] [--work <作業フォルダ>]
環境変数：ACCESS_TOKEN・SPREADSHEET_ID・SNS_DRIVE_FOLDER_ID（Drive の SNS フォルダ。
その中の「POP画像/<店舗>」が入力、「処理データ」に非公開データ、「確認用画像」に切り出し画像）。
"""
import argparse
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

MODES = ("full", "expire-only", "dry-run")
IMAGES_FOLDER, STATE_FOLDER, CROPS_FOLDER = "POP画像", "処理データ", "確認用画像"


def master_from_sheet(client, work: Path) -> Path:
    """商品マスタ（シート）を load_master が読める JSON に保存する（ローカルの作業フォルダだけ）。"""
    rows = client.get_values("商品マスタ!A:L")
    path = Path(work) / "master.json"
    path.write_text(json.dumps({"values": rows}, ensure_ascii=False), encoding="utf-8")
    return path


def _decided_ids(data_dir: Path) -> set:
    from .review import HOLD, _read_log  # noqa: PLC0415
    return {rid for rid, v in _read_log(Path(data_dir) / "approved.log").items() if v.get("action") != HOLD}


def _latest_observations(data_dir: Path):
    from .review import load_observations  # noqa: PLC0415
    runs = Path(data_dir) / "runs"
    dirs = sorted(p for p in runs.iterdir() if (p / "observations.json").is_file()) if runs.is_dir() else []
    return load_observations(dirs[-1] / "observations.json") if dirs else []


def _crop_links(drive, folder_id: str, data_dir: Path, items) -> dict:
    """確認待ちの切り出し画像を Drive の「確認用画像」に置き、確認ID → リンク。同じ名前は再利用。"""
    import hashlib  # noqa: PLC0415
    links = {}
    for rid, o in items:
        src = Path(data_dir) / o.crop_path if o.crop_path else None
        if not src or not src.is_file():
            continue
        name = hashlib.sha256(rid.encode()).hexdigest()[:24] + ".png"
        found = drive.find(folder_id, name)
        fid = found["id"] if found else drive.upload(folder_id, name, src.read_bytes(), "image/png")["id"]
        links[rid] = f"https://drive.google.com/file/d/{fid}/view"
    return links


def run_job(*, client, source, work: Path, master_path: Path | None = None, mode: str = "full",
            state=None, drive=None, crops_folder: str | None = None, now: datetime | None = None,
            log=print) -> dict:
    """戻り値は段階ごとの件数・所要秒・失敗（ログ用。価格・商品名は含めない）。"""
    from . import sheet_review  # noqa: PLC0415
    from .export import load_approved, master_names_from_lookup, to_price_records  # noqa: PLC0415
    from .review import apply_decisions, assign_ids, queue_items  # noqa: PLC0415

    if mode not in MODES:
        raise ValueError(f"mode は {MODES} のいずれか")
    now = now or datetime.now(timezone.utc)
    work = Path(work)
    data, inbox = work / "data", work / "inbox"
    data.mkdir(parents=True, exist_ok=True)
    report: dict = {"mode": mode, "steps": {}, "errors": []}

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
    if mode != "dry-run":
        # 期限切れ（24時間）の除外は最初に、商品マスタ・保存データ・画像に依存せず行う
        def expire():
            from .publish import expire_only  # noqa: PLC0415
            out = expire_only(client, now)
            return {k: v for k, v in out.items() if isinstance(v, int)} if isinstance(out, dict) else {}
        step("期限切れ除外", expire)
        if mode == "expire-only":
            return report
    if state is not None and not step("復元", lambda: {"restored": state.load(data)}):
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

    if mode == "full":
        step("シート準備", lambda: {"created": len(sheet_review.ensure_tabs(client))})
        step("画像取込", lambda: {"new": len(__import__("pokemon_box.sns_ocr.source", fromlist=["sync"])
                                       .sync(source, inbox))})
        step("投稿情報", lambda: ctx.update(posts=sheet_review.read_posts(client)) or
             {"images": sum(len(v) for v in ctx["posts"].values())})

        def decisions():
            from .dictionary import Dictionary  # noqa: PLC0415
            by_id = assign_ids(_latest_observations(data))
            decs, errs = sheet_review.read_decisions(client, master_ids=set(master_display), known_ids=set(by_id),
                                                     observations_by_id=by_id, master=master_display)
            if not decs and not errs:
                return {"decisions": 0}
            summary = apply_decisions(decs, by_id, dictionary=Dictionary(data / "dictionary",
                                                                          master_ids=set(master_display)),
                                      approved_path=data / "approved", master=master_display, data_dir=data)
            if state is not None:        # 判定を確定保存してから、シートの行を「反映済み」にする
                state.save(data)
            sheet_review.mark_applied(client, sheet_review.outcomes(summary, errs))
            return {"decisions": len(decs), "approved": summary.get("approved", 0),
                    "errors": len(errs) + len(summary.get("errors", []))}
        decided_ok = step("判定反映", decisions)

        def ocr():
            from .run import run  # noqa: PLC0415
            _, results = run(inbox, data, ctx["master"], meta_by_shop=ctx.get("posts"), time_limit=480)
            ctx["observations"] = [o for r in results for o in r["observations"]]
            counts: dict = {}
            for o in ctx["observations"]:
                counts[str(o.review)] = counts.get(str(o.review), 0) + 1
            return {"rows": len(ctx["observations"]), **counts,
                    "failed_images": sum(1 for r in results for i in r["images"]
                                         if i["status"].startswith("失敗"))}
        step("読み取り", ocr)

        if decided_ok and "observations" in ctx:
            def queue():
                decided = _decided_ids(data)
                links = {}
                if drive is not None and crops_folder:
                    links = _crop_links(drive, crops_folder, data,
                                        queue_items(ctx["observations"], skip_ids=decided))
                return sheet_review.write_queue(client, ctx["observations"], master=master_display,
                                                decided_ids=decided, crop_links=links)
            step("確認待ち表示", queue)

    def publish():
        from .publish import publish_sns  # noqa: PLC0415
        current, history, skipped = to_price_records(load_approved(data), now=now, master_names=names)
        out = publish_sns(client, current, history, now=now)
        return {"current": len(current), "history": len(history), "not_compared": len(skipped),
                **({k: v for k, v in out.items() if isinstance(v, int)} if isinstance(out, dict) else {})}
    step("価格反映", publish)

    if state is not None:
        step("保存", lambda: state.save(data) or {})
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pokemon_box.sns_ocr.job")
    ap.add_argument("--mode", default=os.environ.get("SNS_MODE", "full"), choices=MODES)
    ap.add_argument("--work", type=Path, default=None)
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
                     drive=drive, crops_folder=drive.folder(folder, CROPS_FOLDER))
    print(json.dumps(report, ensure_ascii=False))
    for err in report["errors"]:
        print(f"::warning title=SNS::{err}")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
