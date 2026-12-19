"""画像の取り込み元（sns_ocr.source）の試験。ドライブは偽の HTTP で、通信しない。"""
import io
import json
import os
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from pokemon_box.sns_ocr import source

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 100
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 100


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeDrive:
    """files.list（q で親フォルダを判定）と files.get?alt=media だけを再現する。"""

    def __init__(self, tree: dict, contents: dict, page_size: int = 2):
        self.tree = tree            # 親ID → [ファイル dict]
        self.contents = contents    # ファイルID → bytes
        self.page_size = page_size
        self.downloads = []
        self.headers = []

    def __call__(self, req, timeout=None):
        self.headers.append(req.get_header("Authorization"))
        url = urllib.parse.urlparse(req.full_url)
        q = urllib.parse.parse_qs(url.query)
        assert url.netloc == "www.googleapis.com", url
        if q.get("alt") == ["media"]:
            fid = url.path.rsplit("/", 1)[-1]
            self.downloads.append(fid)
            if fid not in self.contents:
                raise OSError("HTTP 500")
            return FakeResponse(self.contents[fid])
        query = q["q"][0]
        parent = query.split("'")[1]
        want_folder = "mimeType = 'application/vnd.google-apps.folder'" in query
        files = [f for f in self.tree.get(parent, [])
                 if (f.get("mimeType") == "application/vnd.google-apps.folder") == want_folder]
        start = int(q.get("pageToken", ["0"])[0])
        body = {"files": files[start:start + self.page_size]}
        if start + self.page_size < len(files):
            body["nextPageToken"] = str(start + self.page_size)
        return FakeResponse(json.dumps(body).encode("utf-8"))


FOLDER = "application/vnd.google-apps.folder"


def img(fid, name, mime="image/jpeg", size=None, md5=None):
    return {"id": fid, "name": name, "mimeType": mime, "size": str(size or 104), "md5Checksum": md5 or fid,
            "modifiedTime": "2026-12-19T03:00:00Z"}


class DriveSourceTest(unittest.TestCase):
    def setUp(self):
        self.inbox = Path(tempfile.mkdtemp()) / "inbox"
        self.tree = {
            "ROOT": [{"id": "Fm", "name": "メゾン", "mimeType": FOLDER},
                     {"id": "Fb", "name": "bancho", "mimeType": FOLDER},
                     {"id": "Fx", "name": "ほかの店", "mimeType": FOLDER}],
            "Fm": [img("m1", "pop1.jpg"), img("m2", "pop2.png", "image/png"),
                   img("m3", "../../evil.jpg"), img("m4", "pop1.jpg", md5="other"),
                   {"id": "m5", "name": "memo.pdf", "mimeType": "application/pdf", "size": "10"},
                   img("m6", "big.jpg", size=30 * 1024 * 1024)],
            "Fb": [img("b1", "fake.jpg"), img("b2", "gone.jpg"), img("b3", "ok.jpg")],
            "Fx": [img("x1", "x.jpg")],
        }
        self.contents = {"m1": JPEG, "m2": PNG, "m3": JPEG, "m4": JPEG, "m6": JPEG,
                         "b1": b"<html>not an image</html>", "b3": JPEG, "x1": JPEG}
        self.fake = FakeDrive(self.tree, self.contents)
        self.src = source.DriveSource("ROOT", "token-x", opener=self.fake)

    def test_sync_downloads_once_and_skips_bad_files(self):
        skipped = []
        paths = source.sync(self.src, self.inbox, skipped=skipped)
        rel = sorted(p.relative_to(self.inbox).as_posix() for p in paths)
        self.assertEqual(len(rel), 5)
        self.assertIn("maison/pop1.jpg", rel)
        self.assertIn("maison/pop2.png", rel)
        self.assertIn("bancho/ok.jpg", rel)
        self.assertTrue(any(r.startswith("maison/pop1_") for r in rel))   # 同名の別ファイル
        evil = [r for r in rel if "evil" in r]
        self.assertEqual(len(evil), 1)
        self.assertTrue(evil[0].startswith("maison/") and ".." not in evil[0] and evil[0].count("/") == 1)
        for p in paths:
            self.assertTrue(self.inbox.resolve() in p.resolve().parents)
        self.assertNotIn("m6", self.fake.downloads)          # 大きすぎるものは取得もしない
        self.assertNotIn("m5", self.fake.downloads)
        self.assertNotIn("x1", self.fake.downloads)
        text = "\n".join(skipped)
        for word in ("ほかの店", "memo.pdf", "big.jpg", "fake.jpg", "gone.jpg"):
            self.assertIn(word, text)
        self.assertTrue(all(h == "Bearer token-x" for h in self.fake.headers))
        manifest = json.loads((self.inbox / source.MANIFEST).read_text(encoding="utf-8"))
        self.assertIn("drive:m1", manifest)
        # 2回目は何も取得しない
        n = len(self.fake.downloads)
        self.assertEqual(source.sync(self.src, self.inbox), [])
        self.assertEqual(len(self.fake.downloads), n + 2)    # 前回失敗した b1・b2 だけ再試行
        # 内容が変わったファイル（md5 が変化）だけ取り直し、同じ場所に保存
        self.tree["Fm"][0]["md5Checksum"] = "changed"
        self.contents["m1"] = JPEG + b"2"
        again = source.sync(self.src, self.inbox)
        self.assertEqual([p.relative_to(self.inbox).as_posix() for p in again], ["maison/pop1.jpg"])
        self.assertEqual((self.inbox / "maison/pop1.jpg").read_bytes(), JPEG + b"2")

    def test_rejects_url_as_folder_id(self):
        with self.assertRaises(ValueError):
            source.DriveSource("https://drive.google.com/drive/folders/abc", "t", opener=self.fake)
        with self.assertRaises(ValueError):
            source.DriveSource("abc", "", opener=self.fake)

    def test_download_size_is_checked_even_if_listing_lies(self):
        self.tree["Fb"] = [img("b9", "huge.jpg", size=10)]
        self.contents["b9"] = JPEG + b"x" * 2000
        skipped = []
        self.assertEqual([p.name for p in source.sync(self.src, self.inbox, max_bytes=1000, skipped=skipped)
                          if p.parent.name == "bancho"], [])
        self.assertTrue(any("huge.jpg" in s for s in skipped))


class LocalSourceTest(unittest.TestCase):
    def test_local_folder_by_label_and_change_detection(self):
        root = Path(tempfile.mkdtemp()) / "drive"
        (root / "番長").mkdir(parents=True)
        (root / "maison").mkdir()
        (root / "謎").mkdir()
        (root / "番長" / "a.jpg").write_bytes(JPEG)
        (root / "番長" / "note.txt").write_text("x")
        (root / "maison" / "b.png").write_bytes(PNG)
        (root / "maison" / "c.jpg").write_bytes(PNG)          # 拡張子と中身が違う
        inbox = Path(tempfile.mkdtemp()) / "inbox"
        skipped = []
        paths = source.sync(source.LocalSource(root), inbox, skipped=skipped)
        self.assertEqual(sorted(p.relative_to(inbox).as_posix() for p in paths), ["bancho/a.jpg", "maison/b.png"])
        self.assertTrue(any("謎" in s for s in skipped) and any("note.txt" in s for s in skipped)
                        and any("c.jpg" in s for s in skipped))
        self.assertEqual(source.sync(source.LocalSource(root), inbox), [])
        f = root / "番長" / "a.jpg"
        f.write_bytes(JPEG + b"new")
        os.utime(f, ns=(1, 2_000_000_000_000_000_000))
        self.assertEqual([p.name for p in source.sync(source.LocalSource(root), inbox)], ["a.jpg"])

    def test_safe_filename(self):
        self.assertEqual(source.safe_filename("../../x.jpg", "image/jpeg"), "___x.jpg")
        self.assertEqual(source.safe_filename(".hidden.png", "image/png"), "hidden.png")
        self.assertEqual(source.safe_filename("posts.csv", "image/jpeg"), "posts.csv.jpg")
        self.assertEqual(source.safe_filename("写真.JPG", "image/jpeg"), "写真.JPG")
        self.assertEqual(source.safe_filename("a.png", "image/jpeg"), "a.png.jpg")

    def test_shop_id_for(self):
        self.assertEqual(source.shop_id_for("トレカ メゾン"), "maison")
        self.assertEqual(source.shop_id_for("だるま買取 長野店"), "daruma_nagano")
        self.assertEqual(source.shop_id_for("BANCHO"), "bancho")
        self.assertEqual(source.shop_id_for("北斎"), "")


if __name__ == "__main__":
    unittest.main()
