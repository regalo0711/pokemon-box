"""処理済みデータの台帳（画像ごと）。同じ画像を何度も解析しないための記録。

画像の sha256 をキーに、店舗・画像名・知覚ハッシュ・投稿ID・読み取りの版・状態・試行回数・
最後のエラー・処理日時を持つ。失敗は最大 MAX_ATTEMPTS 回まで次回以降に自動で再試行し、
上限に達したら「停止」にして自動では再試行しない（無限ループ防止）。手動で再試行を指示した
ときだけ試行回数を戻す。書き込みは一時ファイル経由の置き換え（途中で止まっても壊れない）。"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
MAX_ATTEMPTS = 3
PARSED, FAILED, DUPLICATE, STOPPED = "parsed", "failed", "duplicate", "stopped"


def now_iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows: dict[str, dict] = {}
        if self.path.exists():
            self.rows = json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, sha: str) -> dict | None:
        return self.rows.get(sha)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rows, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def should_parse(self, sha: str, parser_version: str, *, retry_failed: bool = False) -> tuple[bool, str]:
        """(読み取りを実行するか, 理由)。"""
        row = self.rows.get(sha)
        if row is None:
            return True, "新しい画像"
        if row["status"] == DUPLICATE and row.get("parser_version") == parser_version:
            return False, f"重複画像（{row.get('duplicate_of', '')}）"
        if row["status"] == STOPPED and not retry_failed:
            return False, f"停止（再試行上限 {MAX_ATTEMPTS} 回）"
        if row["status"] in (FAILED, STOPPED):
            if retry_failed:
                row["attempts"] = 0
            return True, "失敗した画像の再処理"
        if row.get("parser_version") != parser_version:
            return True, "読み取りの版が変わった"
        return False, "処理済み"

    def mark(self, sha: str, **fields) -> dict:
        row = self.rows.setdefault(sha, {"attempts": 0})
        row.update(fields)
        row["updated_at"] = now_iso()
        return row

    def fail(self, sha: str, error: str, **fields) -> dict:
        row = self.mark(sha, **fields)
        row["attempts"] = row.get("attempts", 0) + 1
        row["last_error"] = error[:300]
        row["status"] = STOPPED if row["attempts"] >= MAX_ATTEMPTS else FAILED
        return row

    def duplicates_of(self, shop_id: str) -> list[tuple[str, str, str]]:
        """(sha, 画像名, 知覚ハッシュ) … 店舗内で正常に読めた画像。"""
        return [(sha, r.get("image_name", ""), r["dhash"]) for sha, r in self.rows.items()
                if r.get("shop_id") == shop_id and r.get("status") == PARSED and r.get("dhash")]
