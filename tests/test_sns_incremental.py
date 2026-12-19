"""SNS 一括処理の差分処理：毎回まっさらな作業フォルダ（GitHub Actions）でも、新規・変更された Drive 画像だけを
取得・OCR し、変更が無い回は読み取り以降を省略する。通信なし（偽の Drive・メモリ上のシート・OCR の差し替え）。"""
import json
import shutil
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest import mock

from pokemon_box.models import Condition
from pokemon_box.sns_ocr import job, source
from pokemon_box.sns_ocr.dictionary import Dictionary
from pokemon_box.sns_ocr.ledger import PARSED, Ledger
from pokemon_box.sns_ocr.models import Review
from pokemon_box.sns_ocr.run import need_file_for
from pokemon_box.sns_ocr.state import pack, unpack

from test_sns_export import obs, pid
from test_sns_publish import NOW, workbook
from test_sns_source import JPEG, FOLDER, FakeDrive, img

PRICES = {JPEG + b"1": 5000, JPEG + b"2": 7000, JPEG + b"1-new": 5500, JPEG + b"3": 8000}


class MemoryState:
    """DriveState と同じ load/save（中身は state.pack/unpack。Drive の代わりにメモリ）。"""

    def __init__(self):
        self.blob = None
        self.saves = 0

    def load(self, data_dir):
        if self.blob is None:
            return False
        unpack(self.blob, data_dir)
        return True

    def save(self, data_dir):
        self.blob = pack(data_dir)
        self.saves += 1


class IncrementalJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.tree = {"ROOT": [{"id": "Fm", "name": "メゾン", "mimeType": FOLDER}],
                     "Fm": [img("m1", "pop1.jpg", md5="a1"), img("m2", "pop2.jpg", md5="a2")]}
        self.contents = {"m1": JPEG + b"1", "m2": JPEG + b"2"}
        self.drive = FakeDrive(self.tree, self.contents, page_size=10)
        self.client = workbook()
        self.state = MemoryState()
        self.parsed = []
        self.n = 0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_parse(self, parser, path, sha, data_dir, matcher, ledger, shop_id):
        self.parsed.append(path.name)
        o = obs("maison", "ブラックボルト" if path.name == "pop1.jpg" else "ホワイトフレア", Condition.SEALED,
                PRICES[path.read_bytes()], review=Review.PENDING, slot=path.stem)
        o.raw_name = o.product_name
        cache = {"image": path.name, "image_id": sha[:16], "parser_version": parser.version, "slots": {},
                 "observations": [asdict(o)]}
        target = Path(data_dir) / "parsed" / f"{sha}.{parser.version}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(cache, ensure_ascii=False, default=str), encoding="utf-8")
        ledger.mark(sha, shop_id=shop_id, image_name=path.name, image_id=sha[:16], dhash="", status=PARSED,
                    parser_version=parser.version)
        return cache

    def run_job(self, **kw):
        """毎回新しい作業フォルダ（Actions と同じ）。保存データは MemoryState から復元する。"""
        self.n += 1
        work = self.tmp / f"work{self.n}"
        self.downloads_before = len(self.drive.downloads)
        self.parsed = []
        with mock.patch("pokemon_box.sns_ocr.engine._parse", side_effect=self.fake_parse):
            report = job.run_job(client=self.client, source=source.DriveSource("ROOT", "t", opener=self.drive),
                                 work=work, state=self.state, now=NOW, log=lambda *a: None, **kw)
        self.work = work
        return report

    @property
    def downloaded(self):
        return self.drive.downloads[self.downloads_before:]

    def first_run(self):
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertEqual(sorted(self.downloaded), ["m1", "m2"])
        self.assertEqual(sorted(self.parsed), ["pop1.jpg", "pop2.jpg"])
        self.assertNotIn("skipped", report)
        return report

    def assert_skipped(self, report):
        self.assertEqual(report["errors"], [])
        self.assertEqual(report.get("skipped"), job.SKIP_REASON)
        self.assertEqual(self.downloaded, [])
        self.assertEqual(self.parsed, [])
        for name in ("読み取り", "確認待ち表示"):
            self.assertNotIn(name, report["steps"])
        self.assertTrue(report["steps"]["価格反映"]["skipped"])
        self.assertNotIn("failed", report["steps"]["期限切れ除外"])     # 期限切れの除外は毎回最初に行う

    def test_second_run_on_fresh_work_dir_downloads_and_parses_nothing(self):
        self.first_run()
        saves = self.state.saves
        report = self.run_job()
        self.assert_skipped(report)
        self.assertFalse((self.work / "inbox" / "maison").exists())        # 画像は取得していない
        self.assertEqual(self.state.saves, saves)                            # 何も変わらなければ保存もしない
        names = [m.name for m in tarfile_members(self.state.blob)]
        self.assertIn("sources.json", names)
        self.assertIn("job_state.json", names)
        self.assertFalse(any(n.endswith(".jpg") for n in names))            # 画像そのものは保存データに入れない

    def test_changed_drive_file_is_downloaded_and_read_again(self):
        self.first_run()
        self.tree["Fm"][0]["md5Checksum"] = "b1"
        self.contents["m1"] = JPEG + b"1-new"
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.downloaded, ["m1"])
        self.assertEqual(self.parsed, ["pop1.jpg"])                          # 変更された画像だけ OCR
        self.assertEqual(report["changes"], {"new_images": 1})
        step = report["steps"]["読み取り"]
        self.assertEqual((step["images"], step["ocr"], step["rows"]), (2, 1, 2))   # 変更なしの画像は保存結果
        queue = "\n".join(str(r) for r in self.client.grids["SNS確認"])
        self.assertIn("'5,500'", queue)                                      # 新しい価格を読み直した
        self.assertNotIn("'5,000'", queue)
        manifest = json.loads((self.work / "data" / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["drive:m1"]["md5"], "b1")
        self.assertEqual(len(manifest["drive:m1"]["sha256"]), 64)

    def test_dictionary_change_reruns_identification_only(self):
        self.first_run()
        data = self.tmp / "edit"
        unpack(self.state.blob, data)
        Dictionary(data / "dictionary").add_alias(shop_id="maison", label="ブラボル", reviewer="試験",
                                                  product_id=pid("ブラックボルト"))
        self.state.blob = pack(data)
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertNotIn("skipped", report)
        self.assertEqual(report["changes"], {"dictionary": 1})
        self.assertEqual(self.downloaded, [])
        self.assertEqual(self.parsed, [])                                    # OCR はしない
        self.assertEqual(report["steps"]["読み取り"]["rows"], 2)              # 商品の特定はやり直した
        self.assert_skipped(self.run_job())                                  # 次の回は変更なし

    def test_posts_change_reruns_without_ocr(self):
        self.first_run()
        grid = self.client.grids["SNS投稿"]
        grid.append(["メゾン", "pop1.jpg", "https://x.com/maison/status/123", "2026-12-19 12:40", "本日の買取", ""])
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["changes"], {"posts": 1})
        self.assertEqual((self.downloaded, self.parsed), ([], []))
        self.assertEqual(report["steps"]["読み取り"]["rows"], 2)
        self.assert_skipped(self.run_job())

    def test_staff_decision_triggers_run_and_held_rows_do_not_block_skipping(self):
        self.first_run()
        grid = self.client.grids["SNS確認"]
        header = grid[1]
        row = grid[2]
        row += [""] * (len(header) - len(row))
        row[header.index("判定")], row[header.index("確認者")] = "保留", "試験"
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["changes"], {"decisions": 1})
        self.assertEqual(self.parsed, [])
        settle = self.run_job()            # 反映済みの判定は読まなくなる（判定の要約が変わる1回だけ、OCR なしで実行）
        self.assertEqual(self.parsed, [])
        self.assertEqual(settle["errors"], [])
        self.assert_skipped(self.run_job())                                  # 保留のまま：前回と同じ判定

    def test_force_runs_everything_but_still_does_not_reread_unchanged_images(self):
        self.first_run()
        report = self.run_job(force=True)
        self.assertEqual(report["errors"], [])
        self.assertNotIn("skipped", report)
        self.assertTrue(report["force"])
        self.assertEqual((self.downloaded, self.parsed), ([], []))
        self.assertIn("確認待ち表示", report["steps"])
        self.assertNotIn("skipped", report["steps"]["価格反映"])

    def test_file_deleted_in_drive_keeps_past_results_without_new_reads(self):
        self.first_run()
        del self.tree["Fm"][1]
        report = self.run_job()
        self.assert_skipped(report)
        manifest = json.loads((self.work / "data" / "sources.json").read_text(encoding="utf-8"))
        self.assertIn("deleted_at", manifest["drive:m2"])
        report = self.run_job(force=True)
        self.assertEqual((self.downloaded, self.parsed), ([], []))
        self.assertEqual(report["steps"]["読み取り"]["rows"], 2)              # 過去の読み取り結果は残る

    def test_failed_run_is_not_recorded_so_next_run_does_not_skip(self):
        self.first_run()
        self.tree["Fm"].append(img("m3", "pop3.jpg", md5="a3"))
        self.contents["m3"] = JPEG + b"3"
        with mock.patch("pokemon_box.sns_ocr.run.run", side_effect=RuntimeError("tesseract missing")):
            report = self.run_job()
        self.assertTrue(report["steps"]["読み取り"]["failed"])
        report = self.run_job()
        self.assertNotIn("skipped", report)
        self.assertEqual(self.downloaded, ["m3"])    # 前回取得したが読めていない画像は取り直す
        self.assertEqual(self.parsed, ["pop3.jpg"])
        self.assert_skipped(self.run_job())

    def test_publish_failure_is_retried_next_run_even_without_changes(self):
        self.first_run()
        self.tree["Fm"][0]["md5Checksum"] = "b1"
        self.contents["m1"] = JPEG + b"1-new"
        with mock.patch("pokemon_box.sns_ocr.publish.publish_sns", side_effect=RuntimeError("quota")):
            report = self.run_job()
        self.assertTrue(report["steps"]["価格反映"]["failed"])
        report = self.run_job()                      # 画像・判定・投稿・辞書に変更は無いが、前回が未完了
        self.assertNotIn("skipped", report)
        self.assertEqual((self.downloaded, self.parsed), ([], []))
        self.assertNotIn("failed", report["steps"]["価格反映"])
        self.assert_skipped(self.run_job())

    # --- 第4段階レビュー（担当D）の指摘への対応 ---
    def test_turning_a_store_on_is_not_skipped(self):
        self.first_run()
        settings = self.client.grids["設定・ログ"]
        head = settings[0]
        row = next(r for r in settings if r and r[0] == "メゾン")
        row[head.index("取得ON/OFF")] = "OFF" if row[head.index("取得ON/OFF")] == "ON" else "ON"
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["changes"], {"settings": 1})
        self.assertEqual(self.parsed, [])                                    # OCR はしない
        self.assert_skipped(self.run_job())

    def test_image_moved_to_another_store_folder_is_not_kept_as_the_old_store(self):
        self.first_run()
        self.tree["ROOT"].append({"id": "Fb", "name": "番長", "mimeType": FOLDER})
        self.tree["Fb"] = [self.tree["Fm"].pop(1)]                          # pop2 を番長へ移す（md5 同じ）
        report = self.run_job()
        self.assertEqual(report["errors"], [])
        manifest = json.loads((self.work / "data" / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["drive:m2"]["shop_id"], "bancho")
        self.assertEqual(manifest["drive:m2#moved:maison"]["moved_to"], "bancho")
        self.assertEqual(self.downloaded, ["m2"])
        from pokemon_box.sns_ocr.run import cached_entries
        self.assertEqual([e["name"] for e in cached_entries(manifest, "maison", self.work / "inbox")], ["pop1.jpg"])

    def test_replaced_image_drops_the_approval_of_the_old_image(self):
        from pokemon_box.sns_ocr.export import _superseded_images
        self.first_run()
        self.tree["Fm"][0]["md5Checksum"] = "b1"
        self.contents["m1"] = JPEG + b"1-new"
        self.run_job()
        manifest = json.loads((self.work / "data" / "sources.json").read_text(encoding="utf-8"))
        old = manifest["drive:m1"]["previous_sha256"][0][:16]
        self.assertEqual(_superseded_images(self.work / "data"), {old})

    def test_time_limit_leftovers_mark_the_run_incomplete(self):
        self.first_run()
        self.tree["Fm"][0]["md5Checksum"] = "b1"
        self.contents["m1"] = JPEG + b"1-new"
        from pokemon_box.sns_ocr import engine
        real = engine.run_store

        def limited(*a, **k):
            out = real(*a, **k)
            for i in out["images"]:
                i["status"] = "未処理（時間上限）"
            return out
        with mock.patch("pokemon_box.sns_ocr.run.run_store", side_effect=limited):
            self.run_job()
        state = json.loads((self.work / "data" / "job_state.json").read_text(encoding="utf-8"))
        self.assertTrue(state.get("incomplete"))


class NeedFileTests(unittest.TestCase):
    def test_need_file_only_when_ocr_must_run(self):
        data = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, data, True)
        from pokemon_box.sns_ocr.registry import parser_for
        version = parser_for("maison").version
        ledger = Ledger(data / "ledger.json")
        ledger.mark("s-ok", status=PARSED, parser_version=version)
        ledger.mark("s-old", status=PARSED, parser_version="maison-0")
        ledger.mark("s-nocache", status=PARSED, parser_version=version)
        ledger.fail("s-fail", "x")
        ledger.save()
        (data / "parsed").mkdir()
        (data / "parsed" / f"s-ok.{version}.json").write_text("{}", encoding="utf-8")
        need = need_file_for(data)
        rec = lambda sha: {"shop_id": "maison", "sha256": sha}  # noqa: E731
        self.assertFalse(need(rec("s-ok")))
        self.assertTrue(need(rec("s-old")))          # 読み取りの版が変わった
        self.assertTrue(need(rec("s-nocache")))      # 読み取り結果が無い
        self.assertTrue(need(rec("s-fail")))         # 失敗の再試行
        self.assertTrue(need(rec("s-new")))          # 未処理（時間上限で残った）
        self.assertTrue(need({"shop_id": "maison"}))


def tarfile_members(blob):
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        return tar.getmembers()


if __name__ == "__main__":
    unittest.main()
