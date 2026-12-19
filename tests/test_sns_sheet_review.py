"""シートでの確認・承認（sns_ocr.sheet_review）の試験。MemorySheets を使い、通信しない。"""
import csv
import dataclasses
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pokemon_box.memory_sheets import MemorySheets
from pokemon_box.models import Condition
from pokemon_box.sns_ocr import review, sheet_review as sr
from pokemon_box.sns_ocr.models import Availability, Review
from test_sns_review import MASTER, FakeDictionary, obs


class RecordingSheets(MemorySheets):
    """書き込みの valueInputOption を記録する。"""

    def __init__(self, sheets=None):
        super().__init__(sheets or {"BOX価格比較": [["商品名", "価格"], ["A", 1000]]})
        self.input_options = []

    def batch_update_values(self, data, input_option="RAW"):
        self.input_options.append(input_option)
        return super().batch_update_values(data, input_option)


def observations():
    return [
        obs(),
        obs(slot="r1c2", col=2, crop_path="crops/b2.png", condition=Condition.UNSEALED, price=9000,
            price_text="9,000"),
        obs(shop_id="maison", image_id="img0003", image_name="m.jpg", slot="p1-3", row=3, col=1,
            raw_name="=HYPERLINK(\"http://x\")", match_method="name", candidates="P001:name"),
        obs(shop_id="daruma_nagano", image_id="img0002", image_name="d.jpg", slot="r2c1", row=2,
            product_id="P002", condition=Condition.UNKNOWN, match_method="image",
            review_reasons=["商品状態が未確定（unknown）"]),
        obs(image_id="img0005", slot="r9c9", product_id="P001", review=Review.AUTO, review_reasons=[]),
    ]


class SheetBase(unittest.TestCase):
    def setUp(self):
        self.client = RecordingSheets()
        self.obs = observations()
        self.ids = review.assign_ids(self.obs)

    def table(self):
        return sr._read_table(self.client, sr.REVIEW_SHEET, sr.REVIEW_HEADER)

    def rows_by_id(self):
        return {r["確認ID"]: (n, r) for n, r in self.table()}

    def set_cells(self, rid, **cells):
        n, _ = self.rows_by_id()[rid]
        for col, value in cells.items():
            c = sr.column_letter(sr.REVIEW_HEADER.index(col))
            self.client.update_values(f"'{sr.REVIEW_SHEET}'!{c}{n}", [[value]])

    def rid(self, shop, slot):
        return next(r for r, o in self.ids.items() if o.shop_id == shop and o.slot == slot)


class EnsureTabsTest(SheetBase):
    def test_creates_exactly_two_tabs_with_headers_and_dropdowns(self):
        before = [list(r) for r in self.client.grids["BOX価格比較"]]
        self.assertEqual(sr.ensure_tabs(self.client), [sr.REVIEW_SHEET, sr.POSTS_SHEET])
        self.assertEqual(set(self.client.grids), {"BOX価格比較", "SNS確認", "SNS投稿"})
        self.assertEqual(self.client.grids["BOX価格比較"], before)
        self.assertEqual(self.client.grids["SNS確認"][1], sr.REVIEW_HEADER)
        self.assertEqual(self.client.grids["SNS投稿"][1], sr.POSTS_HEADER)
        self.assertTrue(self.client.grids["SNS確認"][0][0].startswith("使い方"))
        self.assertEqual(self.client.meta["SNS確認"]["frozen"], (2, 0))
        col = sr.REVIEW_HEADER.index("判定")
        rule = self.client.meta["SNS確認"]["validation"][(2, col)]
        self.assertEqual([v["userEnteredValue"] for v in rule["condition"]["values"]], list(review.ACTIONS))
        self.assertIn((2, sr.REVIEW_HEADER.index("修正状態")), self.client.meta["SNS確認"]["validation"])
        self.assertIn((2, 0), self.client.meta["SNS投稿"]["validation"])
        self.assertNotIn((1, col), self.client.meta["SNS確認"]["validation"])   # 見出しには付けない
        # 2回目は何も作らない・消さない
        self.client.update_values("'SNS投稿'!A3", [["メゾン", "a.jpg"]])
        self.assertEqual(sr.ensure_tabs(self.client), [])
        self.assertEqual(self.client.grids["SNS投稿"][2][:2], ["メゾン", "a.jpg"])
        self.assertTrue(all(o == "RAW" for o in self.client.input_options))

    def test_existing_tab_with_other_content_is_not_overwritten(self):
        client = RecordingSheets({"SNS確認": [["誰かのメモ"]]})
        with self.assertRaises(ValueError):
            sr.ensure_tabs(client)
        self.assertEqual(client.grids["SNS確認"], [["誰かのメモ"]])

    def test_existing_empty_tab_gets_headers(self):
        client = RecordingSheets({"SNS投稿": []})
        sr.ensure_tabs(client)
        self.assertEqual(client.grids["SNS投稿"][1], sr.POSTS_HEADER)
        self.assertEqual(set(client.grids), {"SNS確認", "SNS投稿"})


class WriteQueueTest(SheetBase):
    def test_pending_only_sorted_same_row_builder_raw(self):
        links = {self.rid("bancho", "r1c1"): "https://drive.google.com/file/d/abc/view"}
        res = sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), crop_links=links)
        self.assertEqual(res["rows"], 4)
        rows = self.table()
        self.assertEqual([(r["店舗"], r["位置"]) for _, r in rows],
                         [("買取番長", "r1c1"), ("買取番長", "r1c2"), ("だるま買取 長野店", "r2c1"),
                          ("トレカメゾン", "p1-3")])
        self.assertEqual([n for n, _ in rows], [3, 4, 5, 6])
        by = {r["確認ID"]: r for _, r in rows}
        self.assertEqual(by[self.rid("bancho", "r1c1")]["切り出し画像"], links[self.rid("bancho", "r1c1")])
        self.assertEqual(by[self.rid("bancho", "r1c2")]["切り出し画像"], "b2.png")
        # CSV と同じ行（切り出し画像の列以外）
        rid = self.rid("daruma_nagano", "r2c1")
        expect = review.queue_row(rid, self.ids[rid], master=MASTER, labels=review.SHOP_LABELS, crop="b1.png")
        for col in review.COLUMNS:
            if col != "切り出し画像":
                self.assertEqual(str(by[rid][col]), str(expect[col]), col)
        # 「=」で始まる文字列は RAW で文字のまま
        self.assertEqual(by[self.rid("maison", "p1-3")]["認識した商品名"], "=HYPERLINK(\"http://x\")")
        self.assertTrue(self.client.input_options and all(o == "RAW" for o in self.client.input_options))
        self.assertEqual(set(self.client.grids), {"BOX価格比較", "SNS確認", "SNS投稿"})

    def test_staff_input_is_kept_and_decided_rows_leave(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a, b = self.rid("bancho", "r1c1"), self.rid("bancho", "r1c2")
        self.set_cells(a, 判定="保留", 確認者="山田", メモ="明日見る")
        self.set_cells(b, 判定="承認", 確認者="山田")
        # 記入欄だけに入力（判定なし）でも消さない
        m = self.rid("maison", "p1-3")
        self.set_cells(m, 修正価格=12000)
        res = sr.write_queue(self.client, self.obs, master=MASTER, decided_ids={b})
        by = self.rows_by_id()
        self.assertNotIn(b, by)
        self.assertEqual((by[a][1]["判定"], by[a][1]["確認者"], by[a][1]["メモ"]), ("保留", "山田", "明日見る"))
        self.assertEqual(by[m][1]["修正価格"], 12000)
        self.assertEqual(res["kept"], 2)
        # 行が減っても古い行は残らない
        self.assertEqual(len(self.table()), 3)

    def test_filled_row_for_unknown_id_is_kept(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a = self.rid("bancho", "r1c1")
        self.set_cells(a, 判定="承認", 確認者="山田")
        sr.write_queue(self.client, self.obs[2:], master=MASTER, decided_ids=set())
        self.assertEqual(self.rows_by_id()[a][1]["判定"], "承認")

    def test_changed_recognition_marks_row_for_recheck(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a = self.rid("bancho", "r1c1")
        self.set_cells(a, 判定="承認", 確認者="山田")
        changed = [dataclasses.replace(o, product_id="P002") if o.slot == "r1c1" else o for o in self.obs]
        res = sr.write_queue(self.client, changed, master=MASTER, decided_ids=set())
        self.assertEqual(res["stale"], 1)
        row = self.rows_by_id()[a][1]
        self.assertEqual((row["判定"], row["商品ID"]), ("承認", "P002"))
        self.assertTrue(row["反映結果"].startswith("要再確認"))
        decisions, _ = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(self.ids))
        self.assertNotIn(a, [d.review_id for d in decisions])
        # 見直して反映結果欄を消すと読む
        self.set_cells(a, 反映結果="")
        decisions, _ = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(self.ids))
        self.assertIn(a, [d.review_id for d in decisions])


class DecisionsTest(SheetBase):
    def test_same_validation_as_csv_with_sheet_line_numbers(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a, b = self.rid("bancho", "r1c1"), self.rid("bancho", "r1c2")
        m, d = self.rid("maison", "p1-3"), self.rid("daruma_nagano", "r2c1")
        self.set_cells(a, 判定="価格修正", 修正価格=12500.0, 確認者="山田")
        self.set_cells(b, 判定="なんとなく", 確認者="山田")
        self.set_cells(m, 判定="商品修正", 修正商品ID="NOPE", 確認者="山田")
        self.set_cells(d, 判定="状態修正", 修正状態="シュリンクなし", 確認者="")
        decisions, errors = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(self.ids))
        self.assertEqual([(x.review_id, x.price) for x in decisions], [(a, 12500)])
        self.assertEqual(decisions[0].line, self.rows_by_id()[a][0])
        self.assertEqual(sorted(e.review_id for e in errors), sorted([b, m, d]))
        self.assertTrue(all("行目" in e for e in errors))
        self.assertIn("確認者が空", next(e for e in errors if e.review_id == d))

    def test_decision_on_changed_recognition_is_not_applied(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a = self.rid("bancho", "r1c1")
        self.set_cells(a, 判定="承認", 確認者="山田")
        self.ids[a].price = 99000                                  # 表示後に認識結果が変わった
        decisions, errors = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(self.ids),
                                              observations_by_id=self.ids, master=MASTER)
        self.assertEqual(decisions, [])
        self.assertTrue(sr.outcomes({}, errors)[a].startswith(sr.STALE_PREFIX))

    def test_price_shown_without_separator_is_not_a_change(self):
        # シートが「6700」（数値）で返し、今の表示が「6,700」でも、同じ価格なら要再確認にしない
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a = self.rid("bancho", "r1c1")
        shown = self.rows_by_id()[a][1]["認識価格"]
        self.set_cells(a, 判定="承認", 確認者="山田", 認識価格=str(shown).replace(",", ""))
        res = sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        self.assertEqual(res["stale"], 0)
        decisions, errors = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(self.ids),
                                              observations_by_id=self.ids, master=MASTER)
        self.assertEqual([d.review_id for d in decisions], [a])
        self.assertEqual(errors, [])
        self.assertEqual(sr._key_fields({"認識価格": "6,700"}), sr._key_fields({"認識価格": 6700.0}))
        self.assertNotEqual(sr._key_fields({"認識価格": "6,700"}), sr._key_fields({"認識価格": "6,200"}))

    def test_posted_time_typed_as_a_sheet_date_is_read(self):
        self.assertEqual(sr._posted_text(46375.5277777778), "2026-12-19 12:40")
        self.assertEqual(sr._posted_text(46375), "2026-12-19")         # 時刻なし → 日時エラーになる
        self.assertEqual(sr._posted_text("2026-12-19 12:40"), "2026-12-19 12:40")

    def test_round_trip_apply_and_mark(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        a, b, d = self.rid("bancho", "r1c1"), self.rid("bancho", "r1c2"), self.rid("daruma_nagano", "r2c1")
        self.set_cells(a, 判定="商品修正", 修正商品ID="P001", 確認者="山田")
        self.set_cells(b, 判定="承認", 確認者="山田")        # 商品ID が無いので承認できない
        self.set_cells(d, 判定="判定X", 確認者="山田")
        decisions, errors = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(self.ids))
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(review, "_compute_reference", lambda p: None):
            summary = review.apply_decisions(decisions, self.ids, dictionary=FakeDictionary(),
                                             approved_path=tmp / "approved", master=MASTER, data_dir=tmp,
                                             now="2026-12-19T10:00:00")
        results = sr.outcomes(summary, errors)
        self.assertEqual(results[a], "商品を修正して反映済み")
        self.assertTrue(results[b].startswith("誤り：承認できない理由"))
        self.assertTrue(results[d].startswith("誤り：判定"))
        before = {rid: list(map(str, r.values())) for rid, (_, r) in self.rows_by_id().items()}
        self.assertEqual(sr.mark_applied(self.client, results), 3)
        after = self.rows_by_id()
        self.assertEqual(after[a][1]["反映結果"], "商品を修正して反映済み")
        # 反映結果の列以外は変えない
        for rid, (_, r) in after.items():
            vals = [str(r[h]) for h in sr.REVIEW_HEADER if h != sr.RESULT_COLUMN]
            self.assertEqual(vals, [v for h, v in zip(sr.REVIEW_HEADER, before[rid]) if h != sr.RESULT_COLUMN])
        self.assertEqual(sr.mark_applied(self.client, results), 0)   # 同じ内容は書かない
        # 次の書き出し：反映済みは消え、誤りの行は記入ごと残る
        decided = {rid for rid, v in summary["results"].items() if v.startswith("approved") or v == "excluded"}
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=decided)
        by = self.rows_by_id()
        self.assertNotIn(a, by)
        self.assertEqual(by[b][1]["判定"], "承認")
        self.assertTrue(by[b][1]["反映結果"].startswith("誤り"))


class StaffOperationsTest(SheetBase):
    """承認取消・要再確認・反映済みの行の表示（第4段階）。"""
    NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone(timedelta(hours=9)))
    INCLUDE_AUTO = False

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "crops").mkdir()
        for name in ("b1.png", "b2.png"):
            (self.tmp / "crops" / name).write_bytes(b"png")
        self.dictionary = FakeDictionary()
        patcher = mock.patch.object(review, "_compute_reference", lambda p: ("IMG", [0.1]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def applied(self):
        return review.applied_state(self.tmp / "approved.log")

    def cycle(self, observations=None, now=None):
        """job.py と同じ順：判定を読む → 反映 → 結果を書く → 確認待ちを書き直す。"""
        observations = observations or self.obs
        by_id = review.assign_ids(observations)
        decisions, errors = sr.read_decisions(self.client, master_ids=set(MASTER), known_ids=set(by_id),
                                              observations_by_id=by_id, master=MASTER, applied=self.applied())
        summary = {}
        if decisions or errors:
            summary = review.apply_decisions(decisions, by_id, dictionary=self.dictionary,
                                             approved_path=self.tmp / "approved", master=MASTER, data_dir=self.tmp,
                                             now=(now or self.NOW).isoformat(timespec="seconds"))
            sr.mark_applied(self.client, sr.outcomes(summary, errors))
        applied = self.applied()
        res = sr.write_queue(self.client, observations, master=MASTER,
                             decided_ids=review.decided_ids(self.tmp / "approved.log"), applied=applied,
                             now=now or self.NOW, include_auto=self.INCLUDE_AUTO)
        return decisions, summary, res

    def test_approved_rows_stay_visible_rerun_is_noop_and_cancel_withdraws(self):
        from pokemon_box.sns_ocr import export
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={}, now=self.NOW)
        a, b = self.rid("bancho", "r1c1"), self.rid("bancho", "r1c2")
        self.set_cells(a, 判定="商品修正", 修正商品ID="P001", 確認者="山田")
        decisions, summary, res = self.cycle()
        self.assertEqual(summary["approved"], 1)
        self.assertEqual(res["applied"], 1)
        rows = self.table()
        self.assertEqual(rows[-1][1]["確認ID"], a)                       # 確認待ちの後に並ぶ
        row = self.rows_by_id()[a][1]
        self.assertEqual((row["区分"], row["判定"], row["修正商品ID"], row["確認者"], row["反映結果"]),
                         ("承認済み", "商品修正", "P001", "山田", "商品を修正して反映済み"))
        self.assertEqual([r["区分"] for _, r in rows[:-1]], ["確認待ち"] * 3)
        self.assertEqual([o.product_id for o in export.load_approved(self.tmp)], ["P001"])
        # 変化なしの再実行：判定を読まない（反映・保存・書き込みをしない）
        log_lines = (self.tmp / "approved.log").read_text(encoding="utf-8").count("\n")
        decisions, summary, _ = self.cycle()
        self.assertEqual((decisions, summary), ([], {}))
        self.assertEqual(self.rows_by_id()[a][1]["区分"], "承認済み")
        self.assertEqual((self.tmp / "approved.log").read_text(encoding="utf-8").count("\n"), log_lines)
        # 承認取消：価格は比較対象から外れ、行は確認待ちに戻る（記入内容は残る）
        self.set_cells(a, 判定="承認取消", 確認者="鈴木")
        decisions, summary, _ = self.cycle()
        self.assertEqual((summary["cancelled"], summary["revoked"]), (1, 1))
        self.assertEqual(export.load_approved(self.tmp), [])
        row = self.rows_by_id()[a][1]
        self.assertEqual((row["区分"], row["判定"]), ("確認待ち", "承認取消"))
        self.assertTrue(row["反映結果"].startswith("承認取消済み"))
        self.assertEqual(self.cycle()[0], [])                             # 取消済みのままなら何もしない
        # 改めて承認
        self.set_cells(a, 判定="承認", 確認者="鈴木", 修正商品ID="P002")
        decisions, summary, _ = self.cycle()
        self.assertEqual(summary["approved"], 1)
        self.assertEqual([o.product_id for o in export.load_approved(self.tmp)], ["P002"])
        self.assertEqual(self.rows_by_id()[a][1]["区分"], "承認済み")
        # 7日を過ぎた反映済みの行は消える（承認済みの記録は残る）
        _, _, res = self.cycle(now=self.NOW + timedelta(days=8))
        self.assertNotIn(a, self.rows_by_id())
        self.assertIn(b, self.rows_by_id())
        self.assertEqual(res["applied"], 0)
        self.assertEqual([o.product_id for o in export.load_approved(self.tmp)], ["P002"])

    def test_approved_row_shows_snapshot_when_recognition_changes_and_cancel_still_works(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={}, now=self.NOW)
        a = self.rid("bancho", "r1c1")
        self.set_cells(a, 判定="商品修正", 修正商品ID="P001", 確認者="山田")
        self.cycle()
        changed = [dataclasses.replace(o, price=99000) if o.slot == "r1c1" else o for o in self.obs]
        _, _, res = self.cycle(changed)
        self.assertEqual(res["stale"], 0)
        self.assertEqual(self.rows_by_id()[a][1]["認識価格"], "12,000")    # 判定したときの表示のまま
        self.set_cells(a, 判定="承認取消")
        _, summary, _ = self.cycle(changed)
        self.assertEqual(summary["cancelled"], 1)

    def test_recheck_stays_pending_and_is_marked(self):
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={}, now=self.NOW)
        a, b = self.rid("bancho", "r1c1"), self.rid("bancho", "r1c2")
        self.set_cells(a, 判定="要再確認", 確認者="山田", メモ="商品名が読めない")
        self.set_cells(b, 判定="保留", 確認者="山田")
        _, summary, _ = self.cycle()
        self.assertEqual((summary["recheck"], summary["held"], summary["approved"]), (1, 1, 0))
        row = self.rows_by_id()[a][1]
        self.assertEqual((row["判定"], row["メモ"]), ("要再確認", "商品名が読めない"))
        self.assertTrue(row["反映結果"].startswith("再確認待ち"))
        self.assertEqual(self.rows_by_id()[b][1]["反映結果"], "保留中")
        self.assertFalse((self.tmp / "bancho.jsonl").exists() or (self.tmp / "approved").exists())
        self.assertEqual(self.cycle()[0], [])                             # 変化が無ければ読まない
        # 別の担当者が承認
        self.set_cells(a, 判定="商品修正", 修正商品ID="P001", 確認者="鈴木")
        _, summary, _ = self.cycle()
        self.assertEqual(summary["approved"], 1)

    def test_dropdown_has_new_actions_and_old_tab_is_refreshed(self):
        sr.ensure_tabs(self.client)
        col = sr.REVIEW_HEADER.index("判定")
        values = lambda: [v["userEnteredValue"] for v in  # noqa: E731
                          self.client.meta["SNS確認"]["validation"][(5, col)]["condition"]["values"]]
        self.assertIn("承認取消", values())
        self.assertIn("要再確認", values())
        # 第3段階で作ったタブ（古い選択肢）も書き出しのときに更新する
        old = sr._list_rule(["承認", "商品修正", "価格修正", "状態修正", "対象外", "保留"], True)
        for r in range(2, 1000):
            self.client.meta["SNS確認"]["validation"][(r, col)] = old
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set())
        self.assertEqual(values(), list(review.ACTIONS))
        self.assertEqual(list(review.ACTIONS)[-2:], ["承認取消", "要再確認"])


class AutoRowsTest(StaffOperationsTest):
    """自動採用の行も「SNS確認」に出し、取消・対象外・要再確認できる（第5段階）。
    StaffOperationsTest の試験も include_auto=True でそのまま通る（従来の動作は変わらない）。"""
    INCLUDE_AUTO = True

    def add_auto(self, slot="r8c8", product_id="P001", price=12000):
        """期限内（3時間前の投稿）の自動採用を加え、処理結果（runs/）にも書く（load_approved が読む）。"""
        self.obs = self.obs + [obs(image_id="a" * 16, slot=slot, product_id=product_id,
                                   product_name=MASTER[product_id], review=Review.AUTO, review_reasons=[],
                                   posted_at="2026-12-19T09:00:00+09:00", price=price)]
        self.ids = review.assign_ids(self.obs)
        run = self.tmp / "runs" / "20261219-100000"
        run.mkdir(parents=True, exist_ok=True)
        (run / "observations.json").write_text(json.dumps([dataclasses.asdict(o) for o in self.obs],
                                                          ensure_ascii=False, default=str), encoding="utf-8")

    def prices(self):
        from pokemon_box.sns_ocr import export
        return [(o.slot, o.price) for o in export.load_approved(self.tmp)]

    def test_current_auto_rows_shown_after_pending_expired_hidden(self):
        self.add_auto()
        res = sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={}, now=self.NOW,
                             include_auto=True)
        rows = self.table()
        self.assertEqual(res["rows"], 5)
        self.assertEqual([r["区分"] for _, r in rows], ["確認待ち"] * 4 + ["自動採用"])
        self.assertEqual(rows[-1][1]["確認ID"], self.rid("bancho", "r8c8"))
        self.assertNotIn(self.rid("bancho", "r9c9"), self.rows_by_id())      # 期限切れの自動採用は出さない
        targets = sr.queue_targets(self.obs, include_auto=True, now=self.NOW)
        self.assertEqual([rid for rid, _ in targets][-1], self.rid("bancho", "r8c8"))
        self.assertEqual(len(sr.queue_targets(self.obs, now=self.NOW)), 4)   # 従来（確認待ちだけ）
        # 25時間後には消える
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={},
                       now=self.NOW + timedelta(hours=22), include_auto=True)
        self.assertNotIn(self.rid("bancho", "r8c8"), self.rows_by_id())

    def test_cancel_auto_from_sheet_stays_cancelled_and_reapprove_restores(self):
        self.add_auto()
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={}, now=self.NOW,
                       include_auto=True)
        a = self.rid("bancho", "r8c8")
        self.assertIn(("r8c8", 12000), self.prices())
        self.set_cells(a, 判定="承認取消", 確認者="鈴木", メモ="価格の読み違い")
        _, summary, _ = self.cycle()
        self.assertEqual((summary["cancelled"], summary["errors"]), (1, []))
        self.assertNotIn(("r8c8", 12000), self.prices())
        row = self.rows_by_id()[a][1]
        self.assertEqual((row["区分"], row["判定"]), ("自動採用（取消済み）", "承認取消"))
        self.assertTrue(row["反映結果"].startswith("承認取消済み"))
        self.assertEqual(self.dictionary.revoked, [])
        self.assertEqual(self.cycle()[0], [])                             # 変化なし：読まない
        self.assertNotIn(("r8c8", 12000), self.prices())                  # 同じ画像の再処理でも復活しない
        # 判定欄を消しても取消は続く（区分で分かる）
        self.set_cells(a, 判定="", 確認者="", メモ="")
        self.cycle()
        self.assertEqual(self.rows_by_id()[a][1]["区分"], "自動採用（取消済み）")
        self.assertNotIn(("r8c8", 12000), self.prices())
        # 改めて承認すると戻る
        self.set_cells(a, 判定="承認", 確認者="鈴木")
        _, summary, _ = self.cycle()
        self.assertEqual(summary["approved"], 1)
        self.assertIn(("r8c8", 12000), self.prices())
        self.assertEqual(self.rows_by_id()[a][1]["区分"], "承認済み")

    def test_recheck_and_exclude_on_auto_rows(self):
        self.add_auto()
        self.add_auto(slot="r8c7", product_id="P002", price=9000)
        sr.write_queue(self.client, self.obs, master=MASTER, decided_ids=set(), applied={}, now=self.NOW,
                       include_auto=True)
        a, b = self.rid("bancho", "r8c8"), self.rid("bancho", "r8c7")
        self.set_cells(a, 判定="要再確認", 確認者="山田")
        self.set_cells(b, 判定="対象外", 確認者="山田", メモ="9種まとめ")
        _, summary, _ = self.cycle()
        self.assertEqual((summary["recheck"], summary["excluded"], summary["errors"]), (1, 1, []))
        self.assertEqual([p for p in self.prices() if p[0] in ("r8c8", "r8c7")], [])
        self.assertEqual(self.rows_by_id()[a][1]["区分"], "要再確認")
        self.assertEqual(self.rows_by_id()[b][1]["区分"], "対象外")
        self.assertEqual(self.cycle()[0], [])


class PostsTest(SheetBase):
    def put_posts(self, rows):
        sr.ensure_tabs(self.client)
        self.client.update_values(f"'{sr.POSTS_SHEET}'!A3:F{2 + len(rows)}", rows)

    def test_read_posts_labels_inherit_errors_and_status_column_only(self):
        url = "https://x.com/shop/status/123"
        rows = [
            ["メゾン", "m1.jpg", url, "2026-12-19 12:40", "シュリンクあり 12/19更新", ""],
            ["maison", "m2.jpg", url, "", "", ""],                         # 同じ投稿から引き継ぐ
            ["だるま長野", "d1.jpg", "https://x.com/d/status/9", "12/19", "未開封", ""],   # 時刻なし
            ["ほかの店", "z.jpg", "", "", "", ""],
            ["番長", "../evil.jpg", "", "", "", ""],
            ["番長", "b1.jpg", "", "", "=1+1", ""],
            ["番長", "b1.jpg", "", "2026-12-19T10:00:00+09:00", "シュリンクなし", ""],
        ]
        self.put_posts(rows)
        out = sr.read_posts(self.client)
        self.assertEqual(set(out), {"maison", "daruma_nagano", "bancho"})
        m1, m2 = out["maison"]["m1.jpg"], out["maison"]["m2.jpg"]
        self.assertEqual(m1["posted_at"], "2026-12-19T12:40:00+09:00")
        self.assertEqual((m1["condition_hint"], m1["post_id"]), ("sealed", "123"))
        self.assertEqual((m2["posted_at"], m2["condition_hint"]), (m1["posted_at"], "sealed"))
        self.assertEqual(out["daruma_nagano"]["d1.jpg"]["posted_at"], "")
        self.assertIn("posted_at_error", out["daruma_nagano"]["d1.jpg"])
        self.assertEqual(out["bancho"]["b1.jpg"]["condition_hint"], "unsealed")
        grid = self.client.grids[sr.POSTS_SHEET]
        status = [grid[n][5] if len(grid[n]) > 5 else "" for n in range(2, 9)]
        self.assertTrue(status[0].startswith("取込済み：状態 シュリンクあり"))
        self.assertIn("掲載日 2026-12-19", status[0])
        self.assertTrue(status[2].startswith("日時エラー："))
        self.assertTrue(status[3].startswith("エラー：店舗"))
        self.assertTrue(status[4].startswith("エラー：画像ファイル名"))
        self.assertEqual(status[5], "重複のため不使用（9行目を使用）")
        for n, original in enumerate(rows, start=2):   # 入力欄（A〜E）は変えない
            self.assertEqual(grid[n][:5], original[:5])
        writes = len(self.client.writes)
        sr.read_posts(self.client)
        self.assertEqual(len(self.client.writes), writes)     # 変化が無ければ書かない
        self.assertTrue(all(o == "RAW" for o in self.client.input_options))

    def test_empty_posts_sheet(self):
        sr.ensure_tabs(self.client)
        self.assertEqual(sr.read_posts(self.client), {})


class CsvStillSharedTest(unittest.TestCase):
    def test_load_decisions_errors_are_structured_strings(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "review.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=review.HEADER)
            w.writeheader()
            w.writerow({"確認ID": "x|y", "判定": "保留X", "確認者": "山田"})
        decisions, errors = review.load_decisions(path, master_ids=set(MASTER))
        self.assertEqual(decisions, [])
        self.assertEqual((errors[0].line, errors[0].review_id), (2, "x|y"))
        self.assertTrue(errors[0].startswith("2行目（x|y）: 判定「保留X」"))

    def test_stopped_symbol_row_price_cell(self):
        o = obs(availability=Availability.STOPPED, price=None, price_text="×")
        row = review.queue_row("id", o, master=MASTER, labels=review.SHOP_LABELS)
        self.assertEqual(row["認識価格"], "（買取停止の記号：×）")


if __name__ == "__main__":
    unittest.main()
