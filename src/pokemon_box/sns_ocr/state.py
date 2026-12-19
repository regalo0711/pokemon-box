"""SNS 処理の非公開データ（認識辞書・処理済み台帳・読み取り結果・承認記録・切り出し画像）を
非公開の Drive フォルダに1つの圧縮ファイルとして保存・復元する。

公開リポジトリの GitHub Actions では artifact・cache・ログが第三者に見える可能性があるため、
これらはリポジトリにも GitHub にも置かない。標準ライブラリだけで Drive REST v3 を呼ぶ。
"""
import io
import json
import tarfile
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
PLACEHOLDERS = (b"", b"empty")   # 利用者が事前に作る空のファイルの中身
STATE_NAME = "sns_state.tar.gz"
# 保存する中身。画像そのもの（inbox）は入れない：元画像は Drive に残し、読み取り結果（parsed）と
# 切り出し画像（crops：画像による商品の特定に使う）だけを保存する。sources.json は取り込み台帳
# （Drive ファイルID → md5・更新日時・sha256）で、毎回まっさらな作業フォルダでも新規・変更分だけを取得する。
# job_state.json は前回の完全実行時の投稿・判定・辞書の要約（変更が無ければ読み取りを省略する）。
KEEP = ("dictionary", "ledger.json", "parsed", "crops", "approved", "approved.log", "effective_prices.json",
        "runs", "sources.json", "job_state.json")
MAX_RUNS = 20
MAX_UNPACKED = 2 * 1024 ** 3   # 展開後の上限（圧縮爆弾の防止）


class StateError(RuntimeError):
    pass


class Drive:
    def __init__(self, access_token: str, opener=None):
        if not access_token:
            raise ValueError("access_token is required")
        self.token = access_token
        self.opener = opener or urllib.request.urlopen

    def request(self, url: str, *, method="GET", data: bytes | None = None, headers: dict | None = None) -> bytes:
        req = urllib.request.Request(url, method=method, data=data,
                                     headers={"Authorization": f"Bearer {self.token}", **(headers or {})})
        with self.opener(req, timeout=60) as response:
            return response.read()

    def json(self, url: str, **kw) -> dict:
        return json.loads(self.request(url, **kw) or b"{}")

    def find(self, parent: str, name: str, *, folder: bool = False) -> dict | None:
        q = f"'{parent}' in parents and name = '{name.replace(chr(39), '')}' and trashed = false"
        if folder:
            q += " and mimeType = 'application/vnd.google-apps.folder'"
        params = urllib.parse.urlencode({"q": q, "fields": "files(id,name,modifiedTime,md5Checksum)",
                                         "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
        files = self.json(f"{API}/files?{params}").get("files", [])
        return files[0] if files else None

    def folder(self, parent: str, name: str) -> str:
        found = self.find(parent, name, folder=True)
        if found:
            return found["id"]
        body = json.dumps({"name": name, "parents": [parent],
                           "mimeType": "application/vnd.google-apps.folder"}).encode()
        return self.json(f"{API}/files?supportsAllDrives=true", method="POST", data=body,
                         headers={"Content-Type": "application/json"})["id"]

    def download(self, file_id: str) -> bytes:
        return self.request(f"{API}/files/{file_id}?alt=media&supportsAllDrives=true")

    def upload(self, parent: str, name: str, content: bytes, mime: str, file_id: str | None = None) -> dict:
        boundary = uuid.uuid4().hex
        meta = {"name": name} if file_id else {"name": name, "parents": [parent]}
        body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
                f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode() + content + f"\r\n--{boundary}--".encode()
        url = (f"{UPLOAD}/files/{file_id}?uploadType=multipart&supportsAllDrives=true&fields=id,modifiedTime"
               if file_id else
               f"{UPLOAD}/files?uploadType=multipart&supportsAllDrives=true&fields=id,modifiedTime")
        return self.json(url, method="PATCH" if file_id else "POST", data=body,
                         headers={"Content-Type": f"multipart/related; boundary={boundary}"})


def pack(data_dir: Path) -> bytes:
    data_dir = Path(data_dir)
    runs = sorted((data_dir / "runs").glob("*")) if (data_dir / "runs").is_dir() else []
    old_runs = {p.name for p in runs if p.is_dir()}
    old_runs = set(sorted(old_runs)[:-MAX_RUNS]) if len(old_runs) > MAX_RUNS else set()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in KEEP:
            path = data_dir / name
            if not path.exists():
                continue
            tar.add(path, arcname=name,
                    filter=lambda info: None if any(f"runs/{r}" == info.name or info.name.startswith(f"runs/{r}/")
                                                    for r in old_runs) else info)
    return buf.getvalue()


def unpack(blob: bytes, data_dir: Path) -> None:
    """展開先の外へ書くもの・リンク・特殊ファイルは拒否する。"""
    data_dir = Path(data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        members = tar.getmembers()
        if sum(m.size for m in members) > MAX_UNPACKED:
            raise StateError("保存データの展開後の大きさが上限を超えています")
        for m in members:
            target = (data_dir / m.name).resolve()
            if not (m.isfile() or m.isdir()) or not str(target).startswith(str(data_dir) + "/") \
                    or m.name.split("/")[0] not in KEEP:
                raise StateError(f"保存データに不正な項目があります：{m.name!r}")
        tar.extractall(data_dir, members=members, filter="data")


class DriveState:
    """load() で復元、save() で保存。読み込み後に他の実行が保存していたら上書きしない。"""

    def __init__(self, drive: Drive, folder_id: str):
        self.drive, self.folder_id = drive, folder_id
        self.file: dict | None = None

    def load(self, data_dir: Path) -> bool:
        found = self.drive.find(self.folder_id, STATE_NAME)
        if found is None:
            self.file = None
            self.loaded = True
            return False
        blob = self.drive.download(found["id"])
        if blob.strip() in PLACEHOLDERS:        # 中身が壊れたファイルは空扱いにしない（展開で失敗させる）
            # 利用者が事前に作った空のファイル（サービスアカウントは新しいファイルを作れないため、
            # これを上書きして保存する）。保存データはまだ無い。
            self.file, self.loaded = found, True
            return False
        unpack(blob, data_dir)
        self.file, self.loaded = found, True      # 展開に成功してから記録（失敗したら保存させない）
        return True

    def save(self, data_dir: Path) -> None:
        if not getattr(self, "loaded", False):
            raise StateError("保存データを復元できていないため保存しない（空の状態で上書きしない）")
        now = self.drive.find(self.folder_id, STATE_NAME)
        if self.file and now and now.get("modifiedTime") != self.file.get("modifiedTime"):
            raise StateError("保存データが他の実行で更新されたため上書きしない（次回やり直し）")
        if self.file is None and now is not None:
            raise StateError("保存データが他の実行で作成されたため上書きしない（次回やり直し）")
        self.file = self.drive.upload(self.folder_id, STATE_NAME, pack(data_dir), "application/gzip",
                                      file_id=now["id"] if now else None)
