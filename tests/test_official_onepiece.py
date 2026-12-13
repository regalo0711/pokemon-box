import unittest
import urllib.error
from datetime import date
from pathlib import Path

from pokemon_box.official_onepiece import (
    RECORD_FIELDS, build_record, daily_check, canonical_url, classify, classify_with_basis, detect_new_products,
    MAX_AUTO_PER_RUN, RECENT_DAYS, fetch_official_products, merge_seen, release_window, run_date_of, parse_detail_page, parse_list_page, parse_release,
    parse_series_codes, short_name_of, summarize, url_slug)

FIXTURES = Path(__file__).parent / "fixtures" / "official_onepiece"
NOW = "2026-12-13T14:30:00+09:00"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def pages_opener(pages, calls=None):
    """Fake opener: page number -> fixture html."""
    def opener(url, timeout):
        if calls is not None:
            calls.append(url)
        page = int(url.rsplit("page=", 1)[1])
        return fixture(pages[page])
    return opener


MASTER = [  # rows shaped like 商品マスタ (sheet labels); products are invented
    {"商品名": "銀の羅針盤【OP-38】", "正規化名": "op-38", "ゲーム種別（内部）": "one_piece",
     "商品区分（内部）": "box", "発売日出典URL": "https://www.onepiece-cardgame.com/products/boosters/op38.php",
     "公式正式名称": "ブースターパック 銀の羅針盤【OP-38】", "別名・表記揺れ": "銀の羅針盤\nOP38"},
    {"商品名": "砂時計の塔【OP-40】", "正規化名": "op-40", "ゲーム種別（内部）": "one_piece",
     "商品区分（内部）": "box", "発売日出典URL": "https://www.onepiece-cardgame.com/products/boosters/op40/",
     "公式正式名称": "ブースターパック 砂時計の塔【OP-40】"},
    {"商品名": "雲の上の庭【OP-33】", "正規化名": "op-33", "ゲーム種別（内部）": "one_piece",
     "商品区分（内部）": "box", "発売日出典URL": "", "公式正式名称": ""},
    {"商品名": "Festival collection【EB-17】", "正規化名": "eb-17", "ゲーム種別（内部）": "one_piece",
     "商品区分（内部）": "box"},
    {"商品名": "選抜コレクション vol.4【PRB-09】", "正規化名": "prb-09", "ゲーム種別（内部）": "one_piece",
     "商品区分（内部）": "box"},
    # A Pokémon row must never match a One Piece record.
    {"商品名": "霧の灯台", "正規化名": "霧の灯台", "ゲーム種別（内部）": "pokemon",
     "商品区分（内部）": "box"},
]


class ParseTests(unittest.TestCase):
    def test_list_page_fields_and_pager(self):
        items, max_page = parse_list_page(fixture("list_boosters_p1.html"))
        self.assertEqual(max_page, 2)
        self.assertEqual([i["title"] for i in items], [
            "プレミアムエクストラブースター 星の欠片【PEB-07】",
            "ブースターパック 霧の灯台【OP-41】",
            "エクストラブースター 北の港【EB-22】",
            "ブースターパック 砂時計の塔【OP-40】",
            "ブースターパック 銀の羅針盤【OP-38】"])
        op41 = items[1]  # its 収録カード button link must not replace the product URL
        self.assertEqual(op41["url"], "https://www.onepiece-cardgame.com/products/op41.html")
        self.assertEqual(op41["data_cat"], "boosters")
        self.assertEqual(op41["category_label"], "ブースター")
        self.assertEqual(op41["datetime_attr"], "2031-02-15")
        self.assertEqual(op41["date_text"], "2031.02.15(土)")

    def test_series_codes(self):
        self.assertEqual(parse_series_codes("ブースターパック 霧の灯台【OP-41】"), ["OP-41"])
        self.assertEqual(parse_series_codes("x [eb6]"), ["EB-06"])
        self.assertEqual(parse_series_codes("【PRB-02】【OP-01】"), ["PRB-02", "OP-01"])
        self.assertEqual(parse_series_codes("オフィシャルカードスリーブ 17"), [])

    def test_short_name(self):
        self.assertEqual(short_name_of("プレミアムエクストラブースター 星の欠片【PEB-07】"), "星の欠片【PEB-07】")
        self.assertEqual(short_name_of("エクストラブースター  Festival collection【EB-17】"),
                         "Festival collection【EB-17】")
        self.assertEqual(short_name_of("スタートデッキ 霧の島【ST-90】"), "スタートデッキ 霧の島【ST-90】")
        self.assertIsNone(short_name_of(None))

    def test_release_date_is_never_guessed(self):
        self.assertEqual(parse_release("2031.02.15(土)", "2031-02-15"), ("2031-02-15", "確定", "2031.02.15(土)"))
        self.assertEqual(parse_release("2026年2月28日(土)")[:2], ("2026-02-28", "確定"))
        self.assertEqual(parse_release("2027年春発売予定"), (None, "未定", "2027年春発売予定"))
        self.assertEqual(parse_release("2027年2月"), (None, "未定", "2027年2月"))
        self.assertEqual(parse_release("未定"), (None, "未定", "未定"))
        # a full date still marked 予定 is not a confirmed date (review F)
        for raw in ("2026年12月1日発売予定", "2026年12月1日（予定）", "2026年12月1日以降順次発売"):
            self.assertEqual(parse_release(raw)[:2], (None, "未定"), raw)
            self.assertEqual(parse_release(raw, "2026-12-01")[:2], (None, "未定"), raw)
        self.assertEqual(parse_release(None), (None, "不明", None))
        self.assertEqual(parse_release("2027.02.30"), (None, "未定", "2027.02.30"))

    def test_reservation_dates_are_kept_apart(self):
        html = """<li class="linkListColBox" data-cat="boosters"><a href="/products/op99.html" class="linkListColItem">
          <span class="linkListColCat">ブースター</span>
          <h4 class="linkListColTitle">ブースターパック テスト【OP-99】</h4>
          <p class="linkListColDate"><span class="head">予約開始日</span><time datetime="2027-01-10">2027.01.10(日)</time></p>
          <p class="linkListColDate"><span class="head">発売日</span>2027年夏 発売予定</p>
          </a></li>"""
        items, _ = parse_list_page(html)
        record = build_record(items[0], NOW)
        self.assertEqual(record["official_url"], "https://www.onepiece-cardgame.com/products/op99.html")
        self.assertIsNone(record["release_date"])
        self.assertEqual(record["release_date_status"], "未定")
        self.assertEqual(record["other_dates"], {"予約開始日": "2027.01.10(日)"})

    def test_reservation_and_shipping_dates_in_list_fixture(self):
        items, _ = parse_list_page(fixture("list_all_mixed.html"))
        record = build_record(items[-1], NOW)
        self.assertEqual(record["series_code"], "OP-42")
        self.assertEqual((record["release_date"], record["release_date_status"]), (None, "未定"))
        self.assertEqual(record["release_date_raw"], "2031年夏 発売予定")
        self.assertEqual(record["other_dates"], {"予約開始日": "2031.03.01(土)", "発送予定日": "2031.06.20(金)"})

    def test_detail_pages_new_and_old_layout(self):
        new = parse_detail_page(fixture("detail_new.html"))
        self.assertEqual(new["official_name"], "ブースターパック 霧の灯台【OP-41】")
        self.assertEqual((new["release_date"], new["release_date_status"]), ("2031-02-15", "確定"))
        self.assertEqual(new["other_dates"], {"予約受付開始日": "2030年12月20日(金)"})
        self.assertIsNone(new["jan_code"])
        self.assertEqual(new["contents_raw"], "1パック：カード6枚（全90種）")
        self.assertEqual(new["price_raw"], "300円(税込)")
        self.assertTrue(new["sold_as_packs"])
        old = parse_detail_page(fixture("detail_old.html"))
        self.assertEqual(old["official_name"], "ブースターパック 銀の羅針盤【OP-38】")
        self.assertEqual((old["release_date"], old["release_date_status"]), ("2030-05-25", "確定"))
        self.assertEqual(old["other_dates"], {})
        self.assertIsNone(old["contents_raw"])
        self.assertFalse(old["sold_as_packs"])

    def test_detail_other_dates_and_jan(self):
        html = ("<title>ブースターパック テスト【OP-99】 | 公式</title><dl><dt>予約受付開始日</dt><dd>2027年1月10日</dd></dl>"
                "<dl><dt>発売日</dt><dd>未定</dd></dl><p>JANコード：4549660000000</p>")
        d = parse_detail_page(html)
        self.assertEqual((d["release_date"], d["release_date_status"]), (None, "未定"))
        self.assertEqual(d["other_dates"], {"予約受付開始日": "2027年1月10日"})
        self.assertEqual(d["jan_code"], "4549660000000")


class ClassifyTests(unittest.TestCase):
    def test_record_schema(self):
        items, _ = parse_list_page(fixture("list_boosters_p1.html"))
        record = build_record(items[1], NOW)
        for field in RECORD_FIELDS:
            self.assertIn(field, record)
        self.assertEqual(record["game"], "one_piece")
        self.assertEqual(record["product_type"], "box")
        self.assertEqual(record["series_code"], "OP-41")
        self.assertEqual(record["short_name"], "霧の灯台【OP-41】")
        self.assertEqual(record["raw_category_label"], "ブースター")
        self.assertIsNone(record["jan_code"])
        self.assertEqual((record["first_seen"], record["last_checked"]), (NOW, NOW))

    def test_scope_rules(self):
        items, _ = parse_list_page(fixture("list_all_mixed.html"))
        scopes = {i["title"]: classify(i["title"], i["data_cat"], i["category_label"]) for i in items}
        self.assertEqual(scopes["スタートデッキ 霧の島【ST-90】"][0], "excluded")
        self.assertEqual(scopes["オフィシャルカードスリーブ 99"][0], "excluded")
        self.assertTrue(scopes["オフィシャルカードスリーブ 99"][1].startswith("サプライ"))
        self.assertEqual(scopes["ONE PIECE カードゲーム English 9th ANNIVERSARY SET"][0], "excluded")
        self.assertIn("英語版", scopes["ONE PIECE カードゲーム English 9th ANNIVERSARY SET"][1])
        self.assertEqual(scopes["プレミアムカードコレクション -架空セレクション vol.9-"][0], "excluded")
        self.assertEqual(scopes["ブースターパック 灯の祭【OP-42】"][0], "in_scope")
        self.assertIn("形態語=ブースターパック", scopes["ブースターパック 灯の祭【OP-42】"][1])
        self.assertEqual(classify("ブースターパック 霧の灯台【OP-41】 カートン", "boosters")[0], "excluded")
        self.assertEqual(classify("ブースターパック 名前だけ", "boosters")[0], "ambiguous")
        self.assertEqual(classify("ブースター【OP-01】【OP-02】", "boosters")[0], "ambiguous")
        self.assertEqual(classify("謎の商品", "unknown", "新分類")[0], "ambiguous")

    def test_new_series_prefix_is_not_excluded(self):
        # A booster is classified by official category + form word, not by its prefix.
        scope, reason = classify("プレミアムエクストラブースター 星の欠片【PEB-07】", "boosters", "ブースター")
        self.assertEqual(scope, "in_scope")
        self.assertIn("新しい型番系列 PEB", reason)
        scope, reason, basis = classify_with_basis("ウルトラブースター 架空の夜【UB-01】", "boosters", "ブースター")
        self.assertEqual(scope, "in_scope")
        self.assertIn("新しい型番系列 UB", reason)
        self.assertEqual((basis["form_word"], basis["series_prefix"], basis["known_prefix"]),
                         ("ウルトラブースター", "UB", False))
        self.assertEqual(short_name_of("ウルトラブースター 架空の夜【UB-01】"), "架空の夜【UB-01】")

    def test_unclear_form_is_ambiguous_never_in_scope(self):
        cases = [
            ("架空の宝箱【XB-01】", "boosters", "ブースター"),                # no form word
            ("ブースターパック 霧の灯台 スペシャルセット【OP-41】", "boosters", "ブースター"),  # set word
            ("ブースターパック 霧の灯台【ST-41】", "boosters", "ブースター"),   # deck prefix
            ("ブースターパック 霧の灯台【OP-41】", "boosters", "その他の表示"),  # label disagrees
            ("ブースターパック 霧の灯台【OP-41】", None, "ブースター"),           # data-cat missing
        ]
        for title, cat, label in cases:
            with self.subTest(title=title, cat=cat, label=label):
                self.assertEqual(classify(title, cat, label)[0], "ambiguous")

    def test_decks_supplies_sets_english_stay_excluded(self):
        for title, cat, label in [
                ("スタートデッキ 霧の島【ST-90】", "decks", "デッキ"),
                ("オフィシャルカードスリーブ 99", "others", "その他"),
                ("プレミアムブースター 架空ギフトセット【PRB-90】", "others", "その他"),
                ("ブースターパック 霧の灯台【OP-41】 英語版", "boosters", "ブースター")]:
            with self.subTest(title=title):
                self.assertEqual(classify(title, cat, label)[0], "excluded")

    def test_every_record_has_category_and_scope_reason(self):
        for name in ("list_boosters_p1.html", "list_boosters_p2.html", "list_all_mixed.html"):
            items, _ = parse_list_page(fixture(name))
            for item in items:
                record = build_record(item, NOW)
                self.assertTrue(record["scope_reason"])
                self.assertIn("data_cat", record["scope_basis"])
                expected = "one_piece_box" if record["scope"] == "in_scope" else None
                self.assertEqual(record["category"], expected)
                self.assertEqual(record["official_price_raw"], item["price_raw"])

    def test_products_sharing_a_detail_url_are_kept_apart(self):
        result = fetch_official_products("all", opener=pages_opener({1: "list_all_mixed.html"}),
                                         now=NOW, sleep=lambda s: None)
        names = [r["official_name"] for r in result["records"]]
        self.assertIn("チャンピオンシップセット2030 オレンジ", names)
        self.assertIn("チャンピオンシップセット2030 ミント", names)
        self.assertEqual(result["listed"], 7)


class FetchTests(unittest.TestCase):
    def test_paginates_with_delay_and_saves_nothing_by_default(self):
        calls, sleeps = [], []
        result = fetch_official_products(
            opener=pages_opener({1: "list_boosters_p1.html", 2: "list_boosters_p2.html"}, calls),
            now=NOW, sleep=sleeps.append, delay=0.1)
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["pages_fetched"], 2)
        self.assertEqual(result["listed"], 8)
        self.assertEqual(calls, [
            "https://www.onepiece-cardgame.com/products/?subcategory=boosters&page=1",
            "https://www.onepiece-cardgame.com/products/?subcategory=boosters&page=2"])
        self.assertEqual(sleeps, [2.0])  # delay is never below 2 s

    def test_network_error_is_a_result_not_an_exception(self):
        def failing(url, timeout):
            raise urllib.error.URLError("timed out")
        result = fetch_official_products(opener=failing, now=NOW, sleep=lambda s: None)
        self.assertFalse(result["ok"])
        self.assertIn("取得失敗", result["error"])
        self.assertEqual(result["records"], [])

    def test_failure_on_second_page_is_reported(self):
        def opener(url, timeout):
            if url.endswith("page=2"):
                raise OSError("connection reset")
            return fixture("list_boosters_p1.html")
        result = fetch_official_products(opener=opener, now=NOW, sleep=lambda s: None)
        self.assertFalse(result["ok"])
        self.assertIn("2ページ目", result["error"])
        self.assertEqual(result["listed"], 5)

    def test_unexpected_errors_and_layout_changes_do_not_raise(self):
        def broken(url, timeout):
            raise RuntimeError("boom")
        self.assertFalse(fetch_official_products(opener=broken, sleep=lambda s: None)["ok"])
        empty = fetch_official_products(opener=lambda u, t: "<html></html>", sleep=lambda s: None)
        self.assertFalse(empty["ok"])
        self.assertIn("ページ構造", empty["error"])
        self.assertFalse(fetch_official_products("singles", sleep=lambda s: None)["ok"])

    def test_first_seen_is_carried_over(self):
        opener = pages_opener({1: "list_boosters_p1.html", 2: "list_boosters_p2.html"})
        first = fetch_official_products(opener=opener, now="2026-12-01T09:00:00+09:00", sleep=lambda s: None)
        second = fetch_official_products(opener=opener, now=NOW, sleep=lambda s: None,
                                         previous=first["records"])
        for record in second["records"]:
            self.assertEqual(record["first_seen"], "2026-12-01T09:00:00+09:00")
            self.assertEqual(record["last_checked"], NOW)
        self.assertEqual(merge_seen(second["records"], second["records"]), second["records"])


class DetectionTests(unittest.TestCase):
    def setUp(self):
        opener = pages_opener({1: "list_boosters_p1.html", 2: "list_boosters_p2.html"})
        self.records = fetch_official_products(opener=opener, now=NOW, sleep=lambda s: None)["records"]

    def test_new_known_ambiguous(self):
        result = detect_new_products(self.records, MASTER)
        codes = {k: [e["record"]["series_code"] for e in v] for k, v in result.items()}
        self.assertEqual(codes["new"], ["PEB-07", "OP-41", "EB-22"])
        self.assertEqual(sorted(codes["known"]), ["EB-17", "OP-33", "OP-38", "OP-40", "PRB-09"])
        self.assertEqual(codes["ambiguous"], [])
        self.assertEqual(codes["excluded"], [])
        known = {e["record"]["series_code"]: e["match"] for e in result["known"]}
        self.assertEqual(known["OP-38"], {"by": "series_code", "master": ["銀の羅針盤【OP-38】"]})

    def test_idempotent(self):
        once = detect_new_products(self.records, MASTER)
        twice = detect_new_products(self.records, MASTER)
        self.assertEqual(once, twice)

    def test_name_then_url_fallback_and_conflicts(self):
        record = dict(self.records[3], series_code=None)  # OP-40 without a code
        by_name = detect_new_products([record], MASTER)
        self.assertEqual(by_name["known"][0]["match"]["by"], "name")
        renamed = dict(record, official_name="別名", short_name="別名")
        by_url = detect_new_products([renamed], MASTER)
        self.assertEqual(by_url["known"][0]["match"]["by"], "url")
        wrong_code = dict(self.records[3], series_code="OP-77")
        conflict = detect_new_products([wrong_code], MASTER)
        self.assertEqual(len(conflict["ambiguous"]), 1)
        self.assertIn("型番が違う", conflict["ambiguous"][0]["reason"])

    def test_duplicate_master_code_is_ambiguous(self):
        master = MASTER + [{"商品名": "銀の羅針盤 再録【OP-38】", "ゲーム種別（内部）": "one_piece"}]
        result = detect_new_products(self.records, master)
        self.assertIn("OP-38", [e["record"]["series_code"] for e in result["ambiguous"]])

    def test_master_with_internal_keys_and_series_code_column(self):
        master = [{"display_name": "x", "game_type": "one_piece", "型番": "OP-41"}]
        result = detect_new_products(self.records, master)
        self.assertIn("OP-41", [e["record"]["series_code"] for e in result["known"]])

    def test_excluded_records_are_not_matched(self):
        records = fetch_official_products("all", opener=pages_opener({1: "list_all_mixed.html"}),
                                          sleep=lambda s: None)["records"]
        result = detect_new_products(records, MASTER)
        self.assertEqual(len(result["excluded"]), 6)
        self.assertEqual(result["known"] + result["ambiguous"], [])
        self.assertEqual([e["record"]["series_code"] for e in result["new"]], ["OP-42"])

    def test_summary_counts(self):
        fetched = {"ok": True, "error": None, "records": self.records}
        summary = summarize(fetched, detect_new_products(self.records, MASTER))
        self.assertEqual((summary["listed"], summary["in_scope"], summary["ambiguous_scope"]), (8, 8, 0))
        self.assertEqual((summary["new"], summary["known"], summary["ambiguous"]), (3, 5, 0))

    def test_url_helpers(self):
        self.assertEqual(url_slug("https://www.onepiece-cardgame.com/products/op16.html"), "op16")
        self.assertEqual(url_slug("https://www.onepiece-cardgame.com/products/boosters/op16.php"), "op16")
        self.assertEqual(url_slug("https://www.onepiece-cardgame.com/products/boosters/op17/"), "op17")
        self.assertEqual(url_slug("https://example.com/products/op16.html"), "")
        self.assertEqual(canonical_url("HTTPS://www.onepiece-cardgame.com/products/?page=2"),
                         "onepiece-cardgame.com/products")



def actions(result):
    return {e["record"]["series_code"]: e["registration"]["action"]
            for entries in result.values() for e in entries}


class PastVsNewPolicyTests(unittest.TestCase):
    def setUp(self):
        opener = pages_opener({1: "list_boosters_p1.html", 2: "list_boosters_p2.html"})
        self.records = fetch_official_products(opener=opener, now=NOW, sleep=lambda s: None)["records"]

    def test_release_window_boundaries(self):
        run = date(2031, 3, 1)
        self.assertEqual(release_window("2031-03-01", run), "upcoming")  # release day itself
        self.assertEqual(release_window("2031-02-28", run), "recent")
        self.assertEqual(release_window("2030-11-01", run), "recent")    # exactly RECENT_DAYS before
        self.assertEqual((run - date(2030, 11, 1)).days, RECENT_DAYS)
        self.assertEqual(release_window("2030-10-31", run), "past")
        self.assertEqual(release_window(None, run), "undated")
        self.assertEqual(release_window("2031-02-30", run), "undated")
        self.assertEqual(run_date_of("2026-12-12T23:30:00+00:00"), date(2026, 12, 13))  # JST

    def test_upcoming_auto_new_series_review(self):
        result = detect_new_products(self.records, MASTER, run_date=date(2026, 12, 13))
        acts = actions(result)
        self.assertEqual((acts["OP-41"], acts["EB-22"]), ("auto", "auto"))
        self.assertEqual(acts["PEB-07"], "review")  # no PEB product in 商品マスタ yet
        self.assertIn("新しい型番系列（PEB）", result["new"][0]["registration"]["reason"])
        self.assertEqual(acts["OP-38"], "none")     # already registered

    def test_run_date_defaults_to_last_checked(self):
        self.assertEqual(detect_new_products(self.records, MASTER),
                         detect_new_products(self.records, MASTER, run_date=date(2026, 12, 13)))

    def test_recent_is_review_and_past_is_store_only(self):
        # OP-41 released 14 days before (≤ RECENT_AUTO_DAYS, OP in the master):
        # auto under the recent rule; EB-22 42 days before: review.
        detection = detect_new_products(self.records, MASTER, run_date=date(2031, 3, 1))
        recent = actions(detection)
        self.assertEqual((recent["OP-41"], recent["EB-22"]), ("auto", "review"))
        reasons = {e["record"]["series_code"]: e["registration"]["reason"]
                   for e in detection["new"]}
        self.assertIn("42日前", reasons["EB-22"])
        old = actions(detect_new_products(self.records, MASTER, run_date=date(2032, 1, 1)))
        self.assertEqual((old["OP-41"], old["EB-22"], old["PEB-07"]),
                         ("store_only", "store_only", "store_only"))

    def test_first_seen_ten_days_after_release_is_auto(self):
        # The official fetch failed from release (2031-02-15) for 10 days.
        detection = detect_new_products(self.records, MASTER, run_date=date(2031, 2, 25))
        acts = actions(detection)
        self.assertEqual(acts["OP-41"], "auto")
        self.assertEqual(acts["EB-22"], "review")      # 38 days: > RECENT_AUTO_DAYS
        self.assertEqual(acts["PEB-07"], "review")     # upcoming, new series
        reason = next(e["registration"]["reason"] for e in detection["new"]
                      if e["record"]["series_code"] == "OP-41")
        self.assertIn("発売後に検知", reason)

    def test_recent_first_of_series_planned_near_duplicate_incomplete_are_review(self):
        # PEB-07 released 10 days before, but no PEB product in 商品マスタ yet.
        detection = detect_new_products(self.records, MASTER, run_date=date(2031, 4, 22))
        self.assertEqual(actions(detection)["PEB-07"], "review")
        self.assertIn("新しい型番系列（PEB）", detection["new"][0]["registration"]["reason"])
        # 発売日 only planned (未定) although the run is after it: never auto.
        planned = [dict(r, release_date=None, release_date_status="未定")
                   if r["series_code"] == "OP-41" else r for r in self.records]
        self.assertEqual(actions(detect_new_products(planned, MASTER, run_date=date(2031, 2, 25)))
                         ["OP-41"], "review")
        # A second official record with a near-identical name: both review.
        op41 = next(r for r in self.records if r["series_code"] == "OP-41")
        twin = dict(op41, series_code="OP-42", official_name=op41["official_name"].replace(
            "霧の灯台", "霧の灯台 特装版"), short_name="霧の灯台 特装版【OP-42】",
            official_url=op41["official_url"] + "?v=2")
        acts = actions(detect_new_products(self.records + [twin], MASTER, run_date=date(2031, 2, 25)))
        self.assertEqual((acts["OP-41"], acts["OP-42"]), ("review", "review"))
        # Incomplete fetch.
        acts = actions(detect_new_products(self.records, MASTER, run_date=date(2031, 2, 25),
                                           fetch_ok=False))
        self.assertEqual(acts["OP-41"], "review")

    def test_first_full_fetch_is_never_all_new(self):
        # Empty 商品マスタ: every prefix is new to it -> nothing is auto.
        first = detect_new_products(self.records, [], run_date=date(2026, 12, 13))
        self.assertEqual(len(first["new"]), 8)
        self.assertNotIn("auto", actions(first).values())
        # Master knows every prefix but none of the products: too many at once -> review.
        master = [{"商品名": f"x【{c}】", "ゲーム種別（内部）": "one_piece"}
                  for c in ("OP-01", "EB-01", "PRB-01", "PEB-01")]
        bulk = detect_new_products(self.records, master, run_date=date(2026, 12, 13))
        self.assertGreater(len(bulk["new"]), MAX_AUTO_PER_RUN)
        self.assertNotIn("auto", actions(bulk).values())
        self.assertIn("上限", bulk["new"][0]["registration"]["reason"])

    def test_partial_fetch_never_auto(self):
        result = detect_new_products(self.records, MASTER, run_date=date(2026, 12, 13), fetch_ok=False)
        self.assertNotIn("auto", actions(result).values())

    def test_undated_and_ambiguous_are_review(self):
        records = fetch_official_products("all", opener=pages_opener({1: "list_all_mixed.html"}),
                                          now=NOW, sleep=lambda s: None)["records"]
        result = detect_new_products(records, MASTER)
        self.assertEqual(result["new"][0]["registration"]["action"], "review")  # OP-42 未定
        odd = dict(self.records[0], scope="ambiguous", scope_reason="x", category=None)
        self.assertEqual(detect_new_products([odd], MASTER)["ambiguous"][0]["registration"]["action"],
                         "review")

    def test_summary_counts_actions(self):
        fetched = {"ok": True, "error": None, "records": self.records}
        summary = summarize(fetched, detect_new_products(self.records, MASTER))
        self.assertEqual((summary["auto"], summary["review"], summary["store_only"]), (2, 1, 0))



class DailyCheckTests(unittest.TestCase):
    def test_boosters_only_and_few_requests(self):
        calls = []
        result = daily_check(MASTER, opener=pages_opener(
            {1: "list_boosters_p1.html", 2: "list_boosters_p2.html"}, calls), now=NOW, sleep=lambda s: None)
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["requests"], 2)
        self.assertTrue(all("subcategory=boosters" in url for url in calls))
        self.assertEqual((result["summary"]["auto"], result["summary"]["review"]), (2, 1))

    def test_failure_is_a_result_and_never_auto(self):
        def opener(url, timeout):
            if url.endswith("page=2"):
                raise OSError("reset")
            return fixture("list_boosters_p1.html")
        result = daily_check(MASTER, opener=opener, now=NOW, sleep=lambda s: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["summary"]["auto"], 0)
        down = daily_check(MASTER, opener=lambda u, t: (_ for _ in ()).throw(OSError("down")),
                           now=NOW, sleep=lambda s: None)
        self.assertFalse(down["ok"])
        self.assertEqual(down["requests"], 1)


if __name__ == "__main__":
    unittest.main()
