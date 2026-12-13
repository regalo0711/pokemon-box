import json
import unittest
from datetime import datetime
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

from pokemon_box import official_pokemon as op

FIXTURES = Path(__file__).parent / "fixtures" / "official_pokemon"
NOW = datetime.fromisoformat("2026-12-13T15:00:00+09:00")


def fixture_opener(calls=None, missing=()):
    def opener(url):
        query = parse_qs(urlparse(url).query)
        name = f"resultAPI_{query['productType'][0]}_p{query.get('page', ['1'])[0]}.json"
        if calls is not None:
            calls.append(url)
        if name in missing:
            raise URLError("connection refused")
        return (FIXTURES / name).read_bytes()
    return opener


def fetch(**kwargs):
    sleeps = []
    kwargs.setdefault("opener", fixture_opener())
    result = op.fetch_official_products(sleep=sleeps.append, now=NOW, **kwargs)
    return result, sleeps


def by_name(records):
    return {r["official_name"]: r for r in records}


MASTER = [
    {"商品名": "テストドラゴン", "別名・表記揺れ": "テストドラゴン", "正規化名": "テストドラゴン",
     "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box", "発売日": ""},
    {"商品名": "アルファフレイム", "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box"},
    {"商品名": "アルファフレイムDX", "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box"},
    {"商品名": "TEST 第1弾拡張パック", "公式正式名称": "ポケモンカードゲームTEST 第1弾拡張パック",
     "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box", "発売日": "2001/03/03"},
    {"商品名": "スペシャルBOX ポケモンセンターサンプル", "ゲーム種別（内部）": "pokemon",
     "商品区分（内部）": "special_set", "発売日": "2029/07/07",
     "公式正式名称": "ポケモンカードゲーム MEGA スペシャルBOX ポケモンセンターサンプル"},
    {"商品名": "スターターセットTEST ダミーex", "ゲーム種別（内部）": "pokemon",
     "商品区分（内部）": "special_set", "発売日出典URL": "https://www.pokemon-card.com/info/900001.html"},
    {"商品名": "99th ANNIVERSARY GOLDEN BOX", "ゲーム種別（内部）": "pokemon",
     "商品区分（内部）": "special_set",
     "発売日出典URL": "https://www.pokemon-card.com/ex/99th/products/ ; https://www.pokemon-card.com/info/900009.html"},
    {"商品名": "OP-99 TEST DAWN", "ゲーム種別（内部）": "one_piece", "商品区分（内部）": "box"},
]


class FetchTest(unittest.TestCase):
    def test_reads_every_page_with_delay(self):
        calls = []
        result, sleeps = fetch(opener=fixture_opener(calls))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["requests"], 4)
        self.assertEqual(len(calls), 4)
        self.assertIn("page=2", calls[1])
        self.assertEqual(sleeps, [op.DEFAULT_DELAY_SECONDS] * 3)
        self.assertEqual(result["hit_counts"], {"expansion": 7, "construction": 2, "others": 8})
        self.assertEqual(len(result["records"]), 17)
        self.assertNotIn("peripheral", "".join(calls))

    def test_delay_never_below_two_seconds(self):
        _, sleeps = fetch(delay=0)
        self.assertTrue(sleeps and all(s >= 2.0 for s in sleeps))

    def test_network_error_returns_result_not_exception(self):
        result, _ = fetch(opener=fixture_opener(missing={"resultAPI_expansion_p2.json"}))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["errors"][0]["product_type"], "expansion")
        self.assertIn("URLError", result["errors"][0]["message"])
        names = by_name(result["records"])
        # A type with a missing page is dropped whole; the others are kept.
        self.assertNotIn("拡張パック「テストドラゴン」", names)
        self.assertIn("スペシャルBOX ポケモンセンターサンプル", names)

    def test_everything_failing_is_error(self):
        def broken(url):
            raise TimeoutError("timed out")
        result, _ = fetch(opener=broken)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["records"], [])
        self.assertEqual(len(result["errors"]), 3)

    def test_bad_json_and_bad_shape_are_errors(self):
        for body in (b"<html>maintenance</html>", b'{"result": 0, "errMsg": "x", "products": []}',
                     b'{"result": 1}'):
            result, _ = fetch(product_types=["construction"], opener=lambda url, b=body: b)
            self.assertEqual(result["status"], "error", body)

    def test_hit_count_mismatch_is_error(self):
        page = json.loads((FIXTURES / "resultAPI_construction_p1.json").read_text("utf-8"))
        page["hitCnt"] = 3
        result, _ = fetch(product_types=["construction"],
                          opener=lambda url: json.dumps(page).encode())
        self.assertEqual(result["status"], "error")
        self.assertIn("件数", result["errors"][0]["message"])

    def test_unexpected_exception_inside_is_caught(self):
        result = op.fetch_official_products(product_types=None, now=NOW)  # not iterable
        self.assertEqual(result["status"], "error")

    def test_run_check_never_raises(self):
        def broken(url):
            raise OSError("down")
        out = op.run_check(MASTER, opener=broken, sleep=lambda s: None, now=NOW)
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["detection"]["new"], [])

    def test_date_lower_parameter(self):
        url = op.api_url("expansion", 2, datetime(2025, 1, 2).date())
        query = parse_qs(urlparse(url).query)
        self.assertEqual(query["dateLowerY"], ["2025"])
        self.assertEqual(query["page"], ["2"])


class ParseTest(unittest.TestCase):
    def setUp(self):
        self.records = by_name(fetch()[0]["records"])

    def test_record_fields(self):
        r = self.records["拡張パック「テストドラゴン」"]
        self.assertEqual(r["short_name"], "テストドラゴン")
        self.assertEqual(r["game"], "pokemon")
        self.assertEqual(r["category"], op.CATEGORY_BOX)
        self.assertEqual(r["product_type"], "拡張パック")
        self.assertEqual(r["release_date"], "2030-01-10")
        self.assertEqual(r["release_date_status"], "確定")
        self.assertEqual(r["official_url"], "https://www.pokemon-card.com/ex/zz7/")
        self.assertEqual(r["series_code"], "ZZ7")
        self.assertIsNone(r["jan_code"])
        self.assertEqual(r["raw_category_label"], "拡張パック")
        self.assertEqual(r["first_seen"], "2026-12-13T15:00:00+09:00")
        self.assertEqual(r["last_checked"], r["first_seen"])

    def test_shared_detail_page_gives_no_series_code(self):
        for name in ("拡張パック「アルファフレイム」", "拡張パック「ベータフロスト」",
                     "拡張パックデラックス「アルファフレイム」"):
            self.assertIsNone(self.records[name]["series_code"], name)
            self.assertEqual(self.records[name]["series_slug"], "ZZ6")
        # /ex/zz3 is shared with a set, but only one booster uses it.
        self.assertEqual(self.records["拡張パック「ミラーゼロ」"]["series_code"], "ZZ3")
        self.assertIsNone(self.records["スペシャルカードセット ダミーex"]["series_code"])

    def test_category_uses_agreed_values(self):
        from pokemon_box.master_registry import CATEGORY_KINDS, official_category
        seen = {r["category"] for r in self.records.values()}
        self.assertEqual(seen, {"box", "pokemon_sets", None})
        for r in self.records.values():
            self.assertIn(official_category(r), set(CATEGORY_KINDS) | {None, "ambiguous"})
            self.assertEqual(r["category_label"], {"box": "BOX", "pokemon_sets": "ポケカセット",
                                                   None: "対象外"}[r["category"]])

    def test_dx_is_box(self):
        r = self.records["拡張パックデラックス「アルファフレイム」"]
        self.assertEqual((r["category"], r["product_type"]), (op.CATEGORY_BOX, "拡張パックデラックス"))

    def test_classification(self):
        cases = {
            "スペシャルBOX ポケモンセンターサンプル": (op.CATEGORY_SET, None),
            "スターターセットTEST ダミーex": (op.CATEGORY_SET, None),
            "対戦スターターパック「ダミーAVSダミーB」": (op.CATEGORY_SET, None),
            "スペシャルカードセット ダミーex": (op.CATEGORY_SET, None),
            "ジャンボカードコレクション ダミー": (op.CATEGORY_EXCLUDED, "ジャンボカード単品"),
            "エネルギーパック 草エネルギー": (op.CATEGORY_EXCLUDED, "単品パック"),
            "コレクションファイルセット ダミー": (op.CATEGORY_EXCLUDED, "サプライ・グッズ"),
            "ポケモンカードゲーム Example": (op.CATEGORY_EXCLUDED, "セット・BOX・デッキの語がない"),
        }
        for name, (category, reason) in cases.items():
            r = self.records[name]
            self.assertEqual((r["category"], r["exclude_reason"]), (category, reason), name)
        self.assertTrue(self.records["ポケモンカードゲーム Example"]["ambiguity"])

    def test_special_pack_is_box_but_flagged(self):
        r = self.records["コンセプトパック「サンプル コレクション」"]
        self.assertEqual(r["category"], op.CATEGORY_BOX)
        self.assertIn("コンセプトパック", r["ambiguity"])
        self.assertIsNone(self.records["拡張パック「テストドラゴン」"]["ambiguity"])

    def test_html_entities_and_no_quotes(self):
        self.assertIn("スペシャルBOX テスト&サンプルピカチュウ", self.records)
        self.assertIsNone(self.records["第1弾拡張パック"]["short_name"])

    def test_short_name_keeps_form_word_for_sets(self):
        cases = {
            ("ポケモンカードゲーム MEGA スペシャルデッキセットMEGA ダミーA・ダミーB", op.CATEGORY_SET):
                "スペシャルデッキセットMEGA ダミーA・ダミーB",
            ("スターターセットex ダミーのテストex", op.CATEGORY_SET): "スターターセットex ダミーのテストex",
            ("スターターデッキ&ビルドセット「テストのダミーex」", op.CATEGORY_SET):
                "スターターデッキ&ビルドセット テストのダミーex",
            ("「99th CELEBRATION カードセット ダミーA・ダミーB」", op.CATEGORY_SET):
                "99th CELEBRATION カードセット ダミーA・ダミーB",
            ("ポケモンカードゲームXY 記念<テスト限定> 「ダミーのアルバムセット」", op.CATEGORY_SET):
                "記念<テスト限定> ダミーのアルバムセット",
            ("拡張パック「テストドラゴン」", op.CATEGORY_BOX): "テストドラゴン",
            ("拡張パックデラックス「テストドラゴン」", op.CATEGORY_BOX): "テストドラゴンDX",
            ("第1弾拡張パック", op.CATEGORY_BOX): None,
            ("拡張パック「A」「B」", op.CATEGORY_BOX): None,
        }
        for (name, category), want in cases.items():
            self.assertEqual(op.short_name(name, category), want, name)
        self.assertEqual(self.records["スターターセットTEST ダミーex"]["short_name"],
                         "スターターセットTEST ダミーex")
        self.assertEqual(self.records["拡張パックデラックス「アルファフレイム」"]["short_name"],
                         "アルファフレイムDX")

    def test_decoded_angle_brackets_survive_and_double_encoding(self):
        item = {"productTitle": "「ダミーセット&amp;lt;テスト&amp;amp;サンプル・ポケモンセンター限定&amp;gt;」<br>",
                "productType": "その他の商品", "releaseDate": "2016年 6月 6日（月）"}
        r = op.parse_product(item, checked_at="x", api_type="others")
        self.assertEqual(r["official_name"],
                         "「ダミーセット<テスト&サンプル・ポケモンセンター限定>」")
        self.assertEqual(op._clean(r["official_name"]), r["official_name"])
        self.assertEqual(r["category"], op.CATEGORY_SET)
        self.assertEqual(op._clean("A<br/>B &lt;br&gt;C"), "A B C")

    def test_classify_rules(self):
        self.assertEqual(op.classify("拡張パック「X」 1カートン", "拡張パック")["exclude_reason"], "カートン")
        self.assertEqual(op.classify("PSA10 鑑定 BOX", "その他の商品")["exclude_reason"], "鑑定品")
        self.assertEqual(op.classify("デッキシールド ピカチュウ", "周辺グッズ")["exclude_reason"],
                         "サプライ・グッズ")
        self.assertEqual(op.classify("ラバープレイマット", "周辺グッズ")["exclude_reason"],
                         "サプライ・グッズ")
        self.assertEqual(op.classify("何か", "周辺グッズ")["exclude_reason"], "周辺グッズ（サプライ）")
        self.assertEqual(op.classify("英語版 BOX", "その他の商品")["exclude_reason"], "海外版")
        self.assertEqual(op.classify("新しいもの", "未知")["category"], op.CATEGORY_EXCLUDED)

    def test_release_date_only_from_release_field(self):
        self.assertEqual(op.parse_release_date("2026年 1月23日（金）"), ("2026-01-23", "確定"))
        self.assertEqual(op.parse_release_date("2027年春発売予定"), (None, "未定"))
        self.assertEqual(op.parse_release_date("2027年1月下旬"), (None, "未定"))
        self.assertEqual(op.parse_release_date("2027年1月23日（金）発売予定"), (None, "未定"))
        self.assertEqual(op.parse_release_date("未定"), (None, "未定"))
        self.assertEqual(op.parse_release_date(""), (None, "不明"))
        self.assertEqual(op.parse_release_date("2026年2月30日"), (None, "不明"))

    def test_other_dates_kept_apart(self):
        text = "予約受付開始：2026年12月1日（月）<br>発送開始：2027年1月20日 ごろ。カード10枚入り"
        dates = op.other_dates(text)
        self.assertEqual(len(dates), 2)
        self.assertTrue(any("予約受付開始" in d for d in dates))

    def test_pokemon_center_url_drops_tracking(self):
        self.assertEqual(
            op.pokemon_center_url("https://www.pokemoncenter-online.com/?p_cd=0000000000001&lp=TRWEB&utm_x=1"),
            "https://www.pokemoncenter-online.com/?p_cd=0000000000001")
        self.assertIsNone(op.pokemon_center_url("https://example.com/a"))


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.records = fetch()[0]["records"]

    def detect(self, master=MASTER):
        return op.detect_new_products(self.records, master)

    def names(self, detection, key):
        return {r["official_name"] for r in detection[key]}

    def test_known_and_new(self):
        d = self.detect()
        known = self.names(d, "known")
        self.assertIn("拡張パック「テストドラゴン」", known)
        self.assertIn("拡張パック「アルファフレイム」", known)
        self.assertIn("拡張パックデラックス「アルファフレイム」", known)  # -> アルファフレイムDX
        self.assertIn("第1弾拡張パック", known)  # generic name: name + 発売日
        self.assertIn("スペシャルBOX ポケモンセンターサンプル", known)
        self.assertIn("スターターセットTEST ダミーex", known)
        dx = {r["official_name"]: r for r in d["known"]}["拡張パックデラックス「アルファフレイム」"]
        self.assertEqual(dx["matched_master"], ["アルファフレイムDX"])
        new = self.names(d, "new")
        self.assertIn("拡張パック「ベータフロスト」", new)
        self.assertIn("拡張パック「ミラーゼロ」", new)
        self.assertIn("スペシャルカードセット ダミーex", new)
        self.assertEqual(len(d["excluded"]), 4)

    def test_shared_official_page_is_not_identity(self):
        d = self.detect()
        # 99th COLLECTION スペシャルセット shares /ex/99th/products/ with GOLDEN BOX
        # in the master, but only one official record uses it -> ambiguous.
        amb = {r["official_name"]: r for r in d["ambiguous"]}
        self.assertIn("99th ANNIVERSARY COLLECTION スペシャルセット", amb)
        self.assertIn("公式URL", amb["99th ANNIVERSARY COLLECTION スペシャルセット"]["ambiguity"])

    def test_set_short_name_never_matches_box(self):
        master = MASTER + [{"商品名": "ダミーAVSダミーB", "ゲーム種別（内部）": "pokemon",
                            "商品区分（内部）": "box"}]
        d = self.detect(master)
        self.assertIn("対戦スターターパック「ダミーAVSダミーB」", self.names(d, "new"))

    def test_other_category_match_is_ambiguous(self):
        master = MASTER + [{"商品名": "ミラーゼロ", "ゲーム種別（内部）": "pokemon",
                            "商品区分（内部）": "special_set"}]
        d = self.detect(master)
        amb = {r["official_name"]: r for r in d["ambiguous"]}
        self.assertIn("別カテゴリ", amb["拡張パック「ミラーゼロ」"]["ambiguity"])

    def test_two_master_products_is_ambiguous(self):
        master = MASTER + [{"商品名": "ベータフロスト", "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box"},
                           {"商品名": "ベータフロスト 復刻", "別名・表記揺れ": "ベータフロスト",
                            "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box"}]
        d = self.detect(master)
        self.assertIn("拡張パック「ベータフロスト」", self.names(d, "ambiguous"))

    def test_series_code_column(self):
        master = MASTER + [{"商品名": "ZZ3 BOX", "型番": "ZZ3", "ゲーム種別（内部）": "pokemon",
                            "商品区分（内部）": "box"}]
        d = self.detect(master)
        hit = {r["official_name"]: r for r in d["known"]}["拡張パック「ミラーゼロ」"]
        self.assertEqual(hit["match_by"], "型番")

    def test_one_piece_rows_ignored(self):
        d = self.detect()
        for bucket in d.values():
            for r in bucket:
                self.assertNotIn("OP-99 TEST DAWN", r.get("matched_master", []))

    def test_idempotent(self):
        first = self.detect()
        second = op.detect_new_products(list(reversed(self.records)), MASTER)
        self.assertEqual(json.dumps(first, ensure_ascii=False, sort_keys=True),
                         json.dumps(second, ensure_ascii=False, sort_keys=True))

    def test_new_product_becomes_known_after_registration(self):
        master = MASTER + [{"商品名": "ベータフロスト", "ゲーム種別（内部）": "pokemon", "商品区分（内部）": "box"}]
        self.assertIn("拡張パック「ベータフロスト」", self.names(self.detect(master), "known"))

    def test_master_serial_release_date(self):
        master = [dict(row) for row in MASTER]
        master[3]["発売日"] = "36953"  # 2001-03-03 as a Sheets serial
        self.assertIn("第1弾拡張パック", self.names(self.detect(master), "known"))

    def test_first_seen_kept_across_runs(self):
        old = [dict(r, first_seen="2026-12-01T09:00:00+09:00") for r in self.records[:2]]
        later = op.fetch_official_products(opener=fixture_opener(), sleep=lambda s: None,
                                           now=datetime.fromisoformat("2026-12-20T09:00:00+09:00"))
        merged = op.merge_history(old, later["records"])
        self.assertEqual(merged[0]["first_seen"], "2026-12-01T09:00:00+09:00")
        self.assertEqual(merged[0]["last_checked"], "2026-12-20T09:00:00+09:00")
        self.assertEqual(merged[5]["first_seen"], "2026-12-20T09:00:00+09:00")
        self.assertEqual(op.merge_history(old, merged), merged)

    def test_master_rows_from_grid(self):
        rows = op.master_rows_from_grid([["商品名", "商品区分（内部）"], ["テストドラゴン"]])
        self.assertEqual(rows, [{"商品名": "テストドラゴン", "商品区分（内部）": ""}])


if __name__ == "__main__":
    unittest.main()
