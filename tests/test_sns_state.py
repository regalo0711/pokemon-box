"""非公開データの Drive 保存（通信なし：偽の Drive で試験）。"""
import io
import json
import shutil
import tarfile
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from pokemon_box.sns_ocr.state import STATE_NAME, Drive, DriveState, StateError, pack, unpack


class FakeDrive:
    """files.list / get(alt=media) / multipart create・update だけを再現する。"""

    def __init__(self):
        self.files = {}
        self.n = 0

    def __call__(self, req, timeout=None):
        url = req.full_url
        if "/upload/" in url:
            body = req.data
            content = body.split(b"\r\n\r\n", 2)[2].rsplit(b"\r\n--", 1)[0]
            meta = json.loads(body.split(b"\r\n\r\n", 2)[1].split(b"\r\n", 1)[0])
            if req.get_method() == "PATCH":
                fid = url.split("/files/")[1].split("?")[0]
            else:
                self.n += 1
                fid = f"f{self.n}"
            self.n += 1
            self.files[fid] = {"id": fid, "name": meta["name"], "modifiedTime": f"t{self.n}", "content": content}
            return io.BytesIO(json.dumps({"id": fid, "modifiedTime": f"t{self.n}"}).encode())
        if "alt=media" in url:
            fid = url.split("/files/")[1].split("?")[0]
            return io.BytesIO(self.files[fid]["content"])
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
        name = q.split("name = '")[1].split("'")[0]
        found = [{k: v for k, v in f.items() if k != "content"} for f in self.files.values() if f["name"] == name]
        return io.BytesIO(json.dumps({"files": found}).encode())


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "data"
        (self.data / "dictionary").mkdir(parents=True)
        (self.data / "dictionary" / "dictionary.json").write_text("{}", encoding="utf-8")
        (self.data / "ledger.json").write_text('{"a": 1}', encoding="utf-8")
        (self.data / "inbox").mkdir()
        (self.data / "inbox" / "pop.jpeg").write_bytes(b"img")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_round_trip_keeps_only_state(self):
        fake = FakeDrive()
        state = DriveState(Drive("token", opener=fake), "folder")
        self.assertFalse(state.load(self.tmp / "restored"))
        state.save(self.data)                                                  # 初回：保存データなし→作成
        again = DriveState(Drive("token", opener=fake), "folder")
        self.assertTrue(again.load(self.tmp / "restored"))
        self.assertEqual((self.tmp / "restored" / "ledger.json").read_text(), '{"a": 1}')
        self.assertFalse((self.tmp / "restored" / "inbox").exists())          # 元画像は保存しない
        self.assertEqual([f["name"] for f in fake.files.values()], [STATE_NAME])

    def test_concurrent_update_is_not_overwritten(self):
        fake = FakeDrive()
        first = DriveState(Drive("token", opener=fake), "folder")
        first.load(self.tmp / "first")
        first.save(self.data)
        mine = DriveState(Drive("token", opener=fake), "folder")
        mine.load(self.tmp / "mine")
        other = DriveState(Drive("token", opener=fake), "folder")
        other.load(self.tmp / "other")
        other.save(self.data)
        with self.assertRaises(StateError):
            mine.save(self.data)

    def test_placeholder_made_by_the_user_is_overwritten_in_place(self):
        fake = FakeDrive()
        fake.files["u1"] = {"id": "u1", "name": STATE_NAME, "modifiedTime": "t0", "content": b"empty"}
        state = DriveState(Drive("token", opener=fake), "folder")
        self.assertFalse(state.load(self.tmp / "p"))                         # 保存データはまだ無い
        state.save(self.data)
        self.assertEqual(list(fake.files), ["u1"])                           # 新しいファイルを作らない
        self.assertTrue(fake.files["u1"]["content"].startswith(b"\x1f\x8b"))

    def test_never_saves_without_a_successful_restore(self):
        fake = FakeDrive()
        first = DriveState(Drive("token", opener=fake), "folder")
        first.load(self.tmp / "a")
        first.save(self.data)
        broken = DriveState(Drive("token", opener=fake), "folder")
        with self.assertRaises(StateError):
            broken.save(self.data)                                             # 復元していない
        fake.files[next(iter(fake.files))]["content"] = b"not a tar"
        with self.assertRaises(Exception):
            broken.load(self.tmp / "b")                                        # 展開に失敗
        with self.assertRaises(StateError):
            broken.save(self.data)

    def test_unpack_refuses_path_traversal_and_unknown_entries(self):
        for name in ("../evil.txt", "inbox/x.jpeg"):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                info = tarfile.TarInfo(name)
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
            with self.subTest(name=name), self.assertRaises(StateError):
                unpack(buf.getvalue(), self.tmp / "out")

    def test_pack_keeps_recent_runs_only(self):
        for i in range(25):
            (self.data / "runs" / f"2026121{i:02d}").mkdir(parents=True)
            (self.data / "runs" / f"2026121{i:02d}" / "observations.json").write_text("[]")
        unpack(pack(self.data), self.tmp / "r")
        self.assertEqual(len(list((self.tmp / "r" / "runs").iterdir())), 20)


if __name__ == "__main__":
    unittest.main()
