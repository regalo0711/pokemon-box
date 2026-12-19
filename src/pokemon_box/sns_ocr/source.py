"""POP 画像の取り込み元（ローカルフォルダ・Google ドライブ）と、受け取りフォルダへの同期。

担当者は端末を使わず、指定のドライブフォルダの店舗フォルダに画像を保存するだけ：

  <ルート>/<店舗>/画像.jpg …   店舗フォルダ名は店舗ID（maison など）または店舗名（メゾン など）

sync() はルート以下の画像を受け取りフォルダ <inbox>/<shop_id>/ に1回だけ取り込む。
取り込み済みの記録（取り込み台帳）は既定で <inbox>/.sources.json。定期実行（job.py）では保存データ側の
<data>/sources.json に置き、毎回まっさらな作業フォルダでも前回までの記録を引き継ぐ：
  ファイルID → md5Checksum・更新日時（version）・sha256・受け取りフォルダ内の名前・店舗
同じファイル（version が同じ）は再取得しない。md5 が変わったファイルだけ取り直す（→ sha256 が変わり、
読み取り＝価格の読み直しが行われる）。手元に画像が無くても、sha256 の読み取り結果（parsed/）が使えれば
取得しない（need_file で「画像が必要」と判定されたものだけ取り直す）。画像そのものは保存データに入れない
（元画像は Drive に残す）。Drive から削除されたファイルは台帳に deleted_at を付けて残し、過去の読み取り結果・
承認は消さない（新しい読み取りだけ行わない）。
画像以外・大きすぎるファイル・中身が画像でないファイルは取り込まない（理由を skipped に残す）。

Google ドライブは REST v3 を標準ライブラリ（urllib）で直接呼ぶ。必要な権限は
https://www.googleapis.com/auth/drive.readonly（読み取りのみ）。
"""
import json
import os
import re
import tempfile
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MANIFEST = ".sources.json"
MAX_BYTES = 20 * 1024 * 1024
IMAGE_MIME = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
_EXT_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}

# 店舗フォルダ名・シートの「店舗」欄 → 店舗ID（店舗IDそのものも受け付ける）
SHOP_ALIASES = {
    "maison": "maison", "メゾン": "maison", "トレカメゾン": "maison",
    "bancho": "bancho", "番長": "bancho", "買取番長": "bancho",
    "daruma_nagano": "daruma_nagano", "だるま長野": "daruma_nagano", "だるま買取長野店": "daruma_nagano",
    "だるま買取長野": "daruma_nagano", "だるま": "daruma_nagano",
}


def shop_id_for(label) -> str:
    """店舗名・店舗ID → 店舗ID。分からなければ ""（推測しない）。"""
    key = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(label or ""))).lower()
    return SHOP_ALIASES.get(key, "")


@dataclass(frozen=True)
class ImageEntry:
    shop_id: str
    file_id: str        # 取り込み元での一意な ID（ドライブのファイルID・ローカルは相対パス）
    name: str           # 元のファイル名（未検査）
    mime: str
    size: int | None
    version: str        # 内容が変わると変わる値（md5Checksum／更新日時・サイズ）
    md5: str = ""       # Drive の md5Checksum（記録用）
    modified: str = ""  # Drive の modifiedTime（記録用）


class LocalSource:
    """ローカル（またはドライブのパソコン同期フォルダ）の <root>/<店舗>/画像。"""
    kind = "local"

    def __init__(self, root: Path):
        self.root = Path(root)

    def list_images(self, skipped: list | None = None) -> list[ImageEntry]:
        out = []
        if not self.root.is_dir():
            raise FileNotFoundError(f"取り込み元のフォルダがありません：{self.root}")
        for shop_dir in sorted(p for p in self.root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            shop = shop_id_for(shop_dir.name)
            if not shop:
                _note(skipped, f"{shop_dir.name}/: 店舗が分からないフォルダ（店舗IDか店舗名にしてください）")
                continue
            for f in sorted(shop_dir.iterdir()):
                if not f.is_file() or f.is_symlink() or f.name.startswith("."):
                    continue
                mime = _EXT_MIME.get(f.suffix.lower(), "")
                if not mime:
                    if f.name != "posts.csv":
                        _note(skipped, f"{shop_dir.name}/{f.name}: 画像（jpg・png・webp）ではない")
                    continue
                st = f.stat()
                out.append(ImageEntry(shop, f.relative_to(self.root).as_posix(), f.name, mime, st.st_size,
                                      f"{st.st_size}:{st.st_mtime_ns}"))
        return out

    def fetch(self, entry: ImageEntry, max_bytes: int = MAX_BYTES) -> bytes:
        with (self.root / entry.file_id).open("rb") as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"{max_bytes // (1024 * 1024)}MB を超える")
        return data


class DriveSource:
    """Google ドライブの <フォルダ>/<店舗>/画像（Drive REST v3、読み取りのみ）。

    opener はテスト用の差し替え口（urllib.request.urlopen と同じ呼び出し方）。"""
    kind = "drive"
    API = "https://www.googleapis.com/drive/v3/files"
    _FOLDER = "application/vnd.google-apps.folder"

    def __init__(self, folder_id: str, access_token: str, *, opener=None, timeout: int = 60):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", folder_id or ""):
            raise ValueError("folder_id はフォルダのID（URL ではない）")
        if not access_token:
            raise ValueError("access_token が必要")
        self.folder_id = folder_id
        self.access_token = access_token
        self.opener = opener or urllib.request.urlopen
        self.timeout = timeout

    def _get(self, url: str):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.access_token}"})
        return self.opener(req, timeout=self.timeout)

    def _list(self, query: str, fields: str) -> list[dict]:
        files, token = [], ""
        while True:
            params = {"q": query, "fields": f"nextPageToken,files({fields})", "pageSize": "1000",
                      "supportsAllDrives": "true", "includeItemsFromAllDrives": "true", "orderBy": "name"}
            if token:
                params["pageToken"] = token
            with self._get(self.API + "?" + urllib.parse.urlencode(params)) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            files += body.get("files", [])
            token = body.get("nextPageToken", "")
            if not token:
                return files

    def list_images(self, skipped: list | None = None) -> list[ImageEntry]:
        folders = self._list(f"'{self.folder_id}' in parents and mimeType = '{self._FOLDER}' and trashed = false",
                             "id,name")
        out = []
        for folder in folders:
            shop = shop_id_for(folder.get("name"))
            if not shop or not re.fullmatch(r"[A-Za-z0-9_-]+", folder.get("id", "")):
                _note(skipped, f"{folder.get('name')}/: 店舗が分からないフォルダ（店舗IDか店舗名にしてください）")
                continue
            for f in self._list(f"'{folder['id']}' in parents and mimeType != '{self._FOLDER}' and trashed = false",
                                "id,name,mimeType,size,md5Checksum,modifiedTime"):
                mime = f.get("mimeType", "")
                if mime not in IMAGE_MIME:
                    _note(skipped, f"{folder.get('name')}/{f.get('name')}: 画像（jpg・png・webp）ではない（{mime}）")
                    continue
                size = int(f["size"]) if str(f.get("size", "")).isdigit() else None
                version = f.get("md5Checksum") or f"{f.get('modifiedTime', '')}:{size}"
                out.append(ImageEntry(shop, f["id"], f.get("name", ""), mime, size, version,
                                      f.get("md5Checksum", ""), f.get("modifiedTime", "")))
        return out

    def fetch(self, entry: ImageEntry, max_bytes: int = MAX_BYTES) -> bytes:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", entry.file_id):
            raise ValueError("ファイルIDが不正")
        url = f"{self.API}/{entry.file_id}?alt=media&supportsAllDrives=true"
        with self._get(url) as resp:
            data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"{max_bytes // (1024 * 1024)}MB を超える")
        return data


# ---------------------------------------------------------------- 同期

def _note(skipped: list | None, message: str) -> None:
    if skipped is not None:
        skipped.append(message)


def safe_filename(name: str, mime: str) -> str:
    """フォルダ区切り・制御文字・先頭の「.」を除いたファイル名（拡張子は MIME に合わせる）。"""
    name = unicodedata.normalize("NFC", str(name or ""))
    name = re.sub(r"[\x00-\x1f\x7f/\\:]+", "_", name).strip().lstrip(".").strip()
    name = re.sub(r"\.{2,}", "_", name)
    stem, ext = os.path.splitext(name)
    want = IMAGE_MIME.get(mime, "")
    if ext.lower() not in _EXT_MIME or _EXT_MIME[ext.lower()] != mime:
        stem, ext = name, want
    stem = stem[:100].rstrip(". ") or "image"
    if stem in (".", "..") or stem.lower() == "posts":
        stem = "image"
    return stem + ext


def _looks_like(data: bytes, mime: str) -> bool:
    if mime == "image/jpeg":
        return data[:3] == b"\xff\xd8\xff"
    if mime == "image/png":
        return data[:8] == b"\x89PNG\r\n\x1a\n"
    if mime == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _load_manifest(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return {}


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".sync.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_manifest(path: Path) -> dict:
    """取り込み台帳（壊れていれば空）。"""
    return _load_manifest(Path(path))


def sync(source, inbox: Path, *, max_bytes: int = MAX_BYTES, skipped: list | None = None,
         manifest_path: Path | None = None, need_file=None) -> list[Path]:
    """取り込み元の新しい画像（または内容が変わった画像）を <inbox>/<shop_id>/ に保存し、そのパスを返す。

    manifest_path：取り込み台帳の置き場所（既定 <inbox>/.sources.json）。
    need_file(rec)：version が同じで手元に画像が無いとき、取り直す必要があるか（読み取りの版が変わった・
    失敗の再試行・未処理など）。None なら手元に無ければ取り直す（従来どおり）。
    1ファイルの失敗（大きすぎる・画像でない・取得エラー）はそのファイルだけ飛ばして続ける。"""
    import hashlib  # noqa: PLC0415
    inbox = Path(inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(manifest_path) if manifest_path else inbox / MANIFEST
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = _load_manifest(manifest_path)
    owners = {rec.get("path"): key for key, rec in manifest.items() if isinstance(rec, dict)}
    new_paths = []
    seen = set()

    def write_manifest():
        _atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))

    for entry in source.list_images(skipped):
        key = f"{source.kind}:{entry.file_id}"
        seen.add(key)
        rec = manifest.get(key)
        if isinstance(rec, dict) and rec.pop("deleted_at", None):    # 削除後に戻されたファイル
            write_manifest()
        if isinstance(rec, dict) and rec.get("shop_id") and rec["shop_id"] != entry.shop_id:
            # 別の店舗フォルダへ移された：古い店舗の観測として使い続けない（新しい画像として取り込み直す）
            moved = manifest.pop(key)
            manifest[f"{key}#moved:{moved['shop_id']}"] = {**moved, "deleted_at": datetime.now().isoformat(
                timespec="seconds"), "moved_to": entry.shop_id}
            write_manifest()
            rec = None
        if rec and rec.get("version") == entry.version:
            if (inbox / rec.get("path", "")).is_file():
                continue
            if rec.get("sha256") and need_file is not None and not need_file(rec):
                continue                    # 読み取り結果が使える：画像は取得しない
        where = f"{entry.shop_id}/{entry.name}"
        if entry.size is not None and entry.size > max_bytes:
            _note(skipped, f"{where}: {max_bytes // (1024 * 1024)}MB を超えるため取り込まない")
            continue
        if rec and rec.get("path"):
            rel = rec["path"]
        else:
            name = safe_filename(entry.name, entry.mime)
            rel = f"{entry.shop_id}/{name}"
            if rel in owners or (inbox / rel).exists():
                stem, ext = os.path.splitext(name)
                rel = f"{entry.shop_id}/{stem}_{re.sub(r'[^A-Za-z0-9]', '', entry.file_id)[-8:]}{ext}"
        target = (inbox / rel).resolve()
        if inbox.resolve() not in target.parents:
            _note(skipped, f"{where}: 保存先が受け取りフォルダの外になるため取り込まない")
            continue
        try:
            data = source.fetch(entry, max_bytes)
        except Exception as exc:  # noqa: BLE001 - 1ファイルの失敗で全体を止めない
            _note(skipped, f"{where}: 取得できない（{exc}）")
            continue
        if not _looks_like(data, entry.mime):
            _note(skipped, f"{where}: 中身が {entry.mime} の画像ではない")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(target, data)
        previous = [*((rec or {}).get("previous_sha256") or []),
                    *([rec["sha256"]] if rec and rec.get("sha256") else [])]
        manifest[key] = {"previous_sha256": previous, "version": entry.version, "path": rel, "name": entry.name, "size": len(data),
                         "shop_id": entry.shop_id, "file_id": entry.file_id, "md5": entry.md5,
                         "modified": entry.modified, "sha256": hashlib.sha256(data).hexdigest(),
                         "fetched_at": datetime.now().isoformat(timespec="seconds")}
        owners[rel] = key
        write_manifest()
        new_paths.append(inbox / rel)
    gone = [k for k, rec in manifest.items() if isinstance(rec, dict) and k.startswith(f"{source.kind}:")
            and k not in seen and not rec.get("deleted_at")]
    for k in gone:       # 取り込み元から消えた：記録・読み取り結果・承認は残し、新しい読み取りだけ行わない
        manifest[k]["deleted_at"] = datetime.now().isoformat(timespec="seconds")
    if gone:
        write_manifest()
    return new_paths
