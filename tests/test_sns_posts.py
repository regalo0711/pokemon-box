"""SNS 投稿（URL・本文・投稿日時）の手動取り込みと、本文からの状態・買取条件の抽出。

本文はすべて試験用の架空の文面（実際の投稿の転載ではない）。標準ライブラリのみ。"""
import contextlib
import csv
import io
import tempfile
import unittest
from pathlib import Path

from pokemon_box.sns_ocr.posts import (POSTS_FILE, PostError, add_post, extract, load_posts, main,
                                       meta_for_image, meta_map, parse_posted_at, post_id_from_url)

URL = "https://x.com/example_shop/status/1234567890123456789"
URL2 = "https://x.com/example_shop/status/2234567890123456789"


def hint(text, game=""):
    return extract(text, shop_id="daruma_nagano", game_hint=game)


class ShopDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "daruma_nagano"
        self.dir.mkdir()
        for name in ("a.jpg", "b.jpg", "c.png"):
            (self.dir / name).write_bytes(b"\xff\xd8fake")

    def tearDown(self):
        self._tmp.cleanup()


class InputTests(ShopDirMixin, unittest.TestCase):
    def test_add_save_reload(self):
        meta = add_post(self.dir, image="a.jpg", post_url=URL, posted_at="2026-12-19 12:40",
                        post_text="本日の買取価格です！\nシュリンク付き未開封BOXの価格です。")
        self.assertEqual(meta.post_id, "1234567890123456789")
        self.assertEqual(meta.posted_at, "2026-12-19T12:40:00+09:00")
        posts = load_posts(self.dir)
        self.assertEqual(list(posts), ["a.jpg"])
        self.assertEqual(posts["a.jpg"], meta)
        self.assertIn("\n", posts["a.jpg"].post_text)   # 改行入りの本文もそのまま往復する

    def test_header_and_utf8(self):
        add_post(self.dir, image="a.jpg", post_url=URL, posted_at="2026-12-19 12:40", post_text="未開封")
        with (self.dir / POSTS_FILE).open(encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["image", "post_url", "post_id", "posted_at", "post_text"])
        self.assertEqual(rows[1][4], "未開封")

    def test_update_replaces_same_image(self):
        add_post(self.dir, image="a.jpg", post_url=URL, posted_at="2026-12-19 12:40", post_text="旧")
        add_post(self.dir, image="a.jpg", post_url=URL2, posted_at="2026-12-19 18:05", post_text="新")
        posts = load_posts(self.dir)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts["a.jpg"].post_text, "新")
        self.assertEqual(posts["a.jpg"].post_id, "2234567890123456789")
        self.assertFalse(list(self.dir.glob(".posts.*")))   # 一時ファイルが残らない

    def test_shared_post_across_two_images(self):
        add_post(self.dir, image="a.jpg", post_url=URL, posted_at="2026-12-19 12:40",
                 post_text="12/19更新 シュリンクありの価格です")
        b = add_post(self.dir, image="b.jpg", post_url=URL)     # 日時・本文は同じ投稿の行から引き継ぐ
        self.assertEqual(b.posted_at, "2026-12-19T12:40:00+09:00")
        self.assertEqual(b.post_text, "12/19更新 シュリンクありの価格です")
        metas = meta_map(self.dir)
        self.assertEqual(set(metas), {"a.jpg", "b.jpg"})
        for m in metas.values():
            self.assertEqual(m["post_id"], "1234567890123456789")
            self.assertEqual(m["condition_hint"], "sealed")
            self.assertEqual(m["pop_date"], "2026-12-19")

    def test_shared_post_with_different_time_is_rejected(self):
        add_post(self.dir, image="a.jpg", post_url=URL, posted_at="2026-12-19 12:40", post_text="x")
        with self.assertRaises(PostError):
            add_post(self.dir, image="b.jpg", post_url=URL, posted_at="2026-12-19 13:40")

    def test_missing_image_and_path_tricks_rejected(self):
        for bad in ("nope.jpg", "../a.jpg", "sub/a.jpg", POSTS_FILE, ""):
            with self.subTest(bad=bad), self.assertRaises(PostError):
                add_post(self.dir, image=bad, post_url=URL, posted_at="2026-12-19 12:40")
        self.assertEqual(load_posts(self.dir), {})

    def test_missing_time_or_url_rejected(self):
        with self.assertRaises(PostError):
            add_post(self.dir, image="a.jpg", post_url=URL, posted_at="")
        with self.assertRaises(PostError):
            add_post(self.dir, image="a.jpg", post_url="", posted_at="2026-12-19 12:40")

    def test_post_id_mismatch_rejected_and_explicit_id_kept(self):
        with self.assertRaises(PostError):
            add_post(self.dir, image="a.jpg", post_url=URL, posted_at="2026-12-19 12:40", post_id="999")
        m = add_post(self.dir, image="a.jpg", post_url="https://example.com/p", posted_at="2026-12-19 12:40",
                     post_id="manual-1")
        self.assertEqual(m.post_id, "manual-1")

    def test_load_missing_file_is_empty(self):
        self.assertEqual(load_posts(self.dir), {})
        self.assertEqual(meta_for_image(self.dir, "a.jpg"), {})

    def test_meta_for_image_has_engine_keys(self):
        add_post(self.dir, image="c.png", post_url=URL, posted_at="2026-12-19 12:40",
                 post_text="本日の買取表です。テープ付きBOXの価格です。店頭限定。")
        m = meta_for_image(self.dir, "c.png")
        for key in ("condition_hint", "condition_text", "conditions_note", "pop_date",
                    "posted_at", "post_id", "source_url", "post_text", "notes"):
            self.assertIn(key, m)
        self.assertEqual(m["source_url"], URL)
        self.assertEqual(m["condition_hint"], "unopened")
        self.assertIn("テープ付き", m["condition_text"])
        self.assertEqual(m["pop_date"], "2026-12-19")
        self.assertIn("店頭限定", m["conditions_note"])
        self.assertEqual(meta_map(self.dir), {"c.png": m})

    def test_cli_add_and_show(self):
        text = self.dir.parent / "t.txt"
        text.write_text("シュリンクなしの価格です", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["add", "--dir", str(self.dir), "--image", "a.jpg", "--url", URL,
                       "--posted-at", "2026-12-19 12:40", "--text-file", str(text)])
        self.assertEqual(rc, 0)
        self.assertIn("unsealed", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["show", "--dir", str(self.dir)]), 0)
        self.assertIn("a.jpg", out.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = main(["add", "--dir", str(self.dir), "--image", "a.jpg", "--url", URL,
                       "--posted-at", "あした", "--text", "x"])
        self.assertEqual(rc, 2)
        self.assertIn("エラー", err.getvalue())


class UrlAndTimeTests(unittest.TestCase):
    def test_post_id_from_url(self):
        self.assertEqual(post_id_from_url(URL), "1234567890123456789")
        self.assertEqual(post_id_from_url("https://twitter.com/s/status/42?s=20"), "42")
        self.assertEqual(post_id_from_url("https://x.com/s/status/42/photo/1"), "42")
        self.assertEqual(post_id_from_url("https://x.com/example_shop"), "")

    def test_times_without_zone_are_jst(self):
        for raw in ("2026-12-19 12:40", "2026/12/19 12:40", "2026-12-19T12:40", "2026年12月19日 12:40",
                    "2026年12月19日 12時40分", "２０２６/１２/１９ １２:４０", "2026/12/19(土) 12:40",
                    "午後0:40 · 2026年12月19日"):
            with self.subTest(raw=raw):
                self.assertEqual(parse_posted_at(raw), "2026-12-19T12:40:00+09:00")
        self.assertEqual(parse_posted_at("午前0:05 · 2026年12月19日"), "2026-12-19T00:05:00+09:00")
        self.assertEqual(parse_posted_at("2026/1/5 9:07"), "2026-01-05T09:07:00+09:00")

    def test_times_with_zone_kept(self):
        self.assertEqual(parse_posted_at("2026-12-19T03:40:00Z"), "2026-12-19T03:40:00+00:00")
        self.assertEqual(parse_posted_at("2026-12-19 12:40+09:00"), "2026-12-19T12:40:00+09:00")

    def test_invalid_times_rejected(self):
        for raw in ("", "昨日", "12/19 12:40", "2026-12-19", "2026-13-40 12:00", "2026-12-19 25:61",
                    "12:40"):
            with self.subTest(raw=raw), self.assertRaises(PostError):
                parse_posted_at(raw)


class ConditionTests(unittest.TestCase):
    def assertHint(self, text, expected, game=""):
        got = hint(text, game)
        self.assertEqual(got["condition_hint"], expected, msg=f"{text!r} → {got}")
        if expected:
            self.assertTrue(got["condition_text"], msg=text)
        else:
            self.assertEqual(got["condition_text"], "", msg=text)
        return got

    def test_sealed_phrasings(self):
        for text in ("シュリンク付き価格です", "※シュリンクあり未開封BOXの買取価格です",
                     "価格は全てシュリンク有りの場合となります", "シュリ付きBOX高価買取中！",
                     "シュリありの価格です", "ｼｭﾘﾝｸ付き価格", "シュリンク付です",
                     "シュリンク付き未開封のみの価格です"):
            with self.subTest(text=text):
                self.assertHint(text, "sealed")

    def test_unsealed_phrasings(self):
        for text in ("シュリンクなしの価格です", "シュリンク無しBOX買取表", 
                     "ノーシュリBOXの価格です", "シュリンク無の買取価格"):
            with self.subTest(text=text):
                self.assertHint(text, "unsealed")

    def test_unopened_alone_stays_unopened(self):
        for text in ("未開封BOXの買取価格です", "BOX/未開封商品 高価買取中", "未開封品に限ります"):
            with self.subTest(text=text):
                got = self.assertHint(text, "unopened")
                self.assertEqual(got["condition_text"], "未開封")

    def test_tape_on_is_unopened_with_tape_text(self):
        for text in ("テープ付きBOXの価格です", "テープ付の価格です", "テープ未カットBOX買取",
                     "テープ未切断のものに限ります", "未開封（テープ付き）の価格"):
            with self.subTest(text=text):
                got = self.assertHint(text, "unopened")
                self.assertIn("テープ付", got["condition_text"])

    def test_tape_cut(self):
        for text in ("テープカット品の買取価格です", "テープ切れBOXの価格", "テープカット済みの未開封BOX価格"):
            with self.subTest(text=text):
                self.assertHint(text, "tape_cut")

    def test_conflicting_conditions_are_unknown(self):
        for text in ("シュリンクあり\nシュリンクなし\n本日の買取価格です",
                     "シュリンク付き・シュリンク無しの価格を掲載しています",
                     "シュリありBOX／シュリなしBOX 高価買取",
                     "テープ付き、テープカット両方買取中",
                     "シュリンクの有無で価格が変わります"):
            with self.subTest(text=text):
                got = self.assertHint(text, "")
                self.assertTrue(got["notes"], msg=text)

    def test_unsealed_as_buy_condition_does_not_conflict(self):
        got = self.assertHint("シュリンク付き未開封BOXの価格です。シュリンクなしは減額となります。", "sealed")
        self.assertIn("シュリンクなしは減額となります", got["conditions_note"])
        got = self.assertHint("テープ付きBOXの価格です、テープカット品は買取不可", "unopened")
        self.assertIn("テープカット品は買取不可", got["conditions_note"])

    def test_resealed_warning_is_not_a_condition(self):
        self.assertHint("再シュリンク品の持ち込みはお断りします", "")

    def test_shrink_and_tape_resolved_only_by_game(self):
        text = "ポケカはシュリンク付き\nワンピースはテープ付きの価格です"
        self.assertHint(text, "")
        self.assertHint(text, "sealed", game="pokemon")
        self.assertHint(text, "unopened", game="one_piece")

    def test_condition_never_from_prices(self):
        for text in ("¥12,000", "テラスタルフェスex 12,000円\nバトルパートナーズ ¥6,500",
                     "本日の買取価格です！よろしくお願いします", ""):
            with self.subTest(text=text):
                self.assertHint(text, "")

    def test_opened_mention_does_not_pick_a_condition(self):
        self.assertHint("開封済みBOXも買取します", "")
        self.assertHint("開封品は買取不可です。未開封の価格です", "unopened")


class ConditionsNoteAndDateTests(unittest.TestCase):
    def test_conditions_note(self):
        text = ("【店頭買取のみ】期間限定の買取強化中！\n※商品の状態により減額となる場合がございます\n"
                "※上限に達した場合は予告なく買取を終了いたします\n本日限りの価格です")
        got = hint(text)
        note = got["conditions_note"].split("／")
        for word in ("店頭限定", "期間限定", "強化買取", "状態により減額", "数量限定", "予告なく変更あり", "本日限り"):
            self.assertIn(word, note)
        self.assertNotIn("状態により変動", note)

    def test_condition_note_variants(self):
        self.assertEqual(hint("店頭限定価格です")["conditions_note"], "店頭限定")
        self.assertEqual(hint("※状態・在庫状況により価格が変動する場合があります")["conditions_note"], "状態により変動")
        self.assertEqual(hint("郵送買取も受付中")["conditions_note"], "郵送買取可")
        self.assertIn("一部買取停止", hint("一部商品は買取停止中です")["conditions_note"])
        self.assertEqual(hint("シュリンク付き価格")["conditions_note"], "")

    def test_pop_date_forms(self):
        posted = "2026-12-19T12:40:00+09:00"
        for text in ("12/19更新", "12月19日 現在の買取価格", "2026.12.19 時点", "12/19(土)更新",
                     "本日の買取価格です", "今日の価格", "2026年12月19日更新"):
            with self.subTest(text=text):
                got = extract(text, shop_id="x", posted_at=posted)
                self.assertEqual(got["pop_date"], "2026-12-19")

    def test_pop_date_needs_context_and_year(self):
        self.assertEqual(extract("12/21まで期間限定", shop_id="x", posted_at="2026-12-19T12:40:00+09:00")["pop_date"], "")
        got = extract("12/19更新", shop_id="x")
        self.assertEqual(got["pop_date"], "")
        self.assertTrue(got["notes"])
        got = extract("本日の買取価格", shop_id="x")
        self.assertEqual(got["pop_date"], "")

    def test_pop_date_year_end(self):
        got = extract("12/31更新", shop_id="x", posted_at="2027-01-02T10:00:00+09:00")
        self.assertEqual(got["pop_date"], "2026-12-31")

    def test_two_dates_are_unclear(self):
        got = extract("12/18更新\n12/19更新", shop_id="x", posted_at="2026-12-19T12:40:00+09:00")
        self.assertEqual(got["pop_date"], "")
        self.assertTrue(got["notes"])


if __name__ == "__main__":
    unittest.main()
