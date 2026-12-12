import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from collectors.common import (OTHER, SPECIAL_SET, TARGET_BOX, CollectionError,
                               PoliteFetcher)
from collectors.hokusai import (LIST_URL, HokusaiCollector, classify_other,
                                parse_price_list, split_prices, summarize)
from pokemon_box.models import Condition, FetchStatus, PriceGroup

FIXTURES = Path(__file__).parent / "fixtures" / "hokusai"
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
NOTE = "※上記は美品の買取価格です。状態や在庫状況により価格は変動いたします。"


def cell(name, price, suffix=None):
    suffix_html = f'<span class="name-suffix">{suffix}</span>' if suffix else ""
    return ('<td class="item-cell"><span class="item-name-display">'
            f'<span class="name-main">{name}</span>{suffix_html}</span>'
            f'<span class="item-price-display price">{price}</span></td>')


def page(sections, *, date="(2026/12/11 更新)", note=NOTE, wrapper=True, extra=""):
    body = "".join(
        f'<h4 class="pricelist-category-title">{title}</h4><table class="pricelist-table">'
        "<tbody><tr>" + "".join(cells) + '<td class="item-cell"> </td></tr></tbody></table>'
        for title, cells in sections)
    date_html = f'<h3 class="pricelist-main-title"><span class="date-display">{date}</span></h3>'
    inner = f'{date_html}{body}<p class="text-xs">{note}</p>{extra}'
    if wrapper:
        inner = f'<section id="public-pricelist" class="wash-section"><div>{inner}</div></section>'
    return f"<html><body><header><p>ログイン</p></header>{inner}</body></html>"


class FakeOpener:
    def __init__(self, value):
        self.value = value
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value.encode("utf-8")


def collector(value):
    opener = FakeOpener(value)
    fetcher = PoliteFetcher(opener=opener, sleep=lambda s: None)
    return HokusaiCollector(fetcher, now=lambda: NOW), opener


class RealFixtureTests(unittest.TestCase):
    def collect(self, name):
        c, opener = collector((FIXTURES / name).read_text(encoding="utf-8"))
        return c, c.collect_with_report(), opener

    def test_fixture_20261211_counts_and_records(self):
        c, result, opener = self.collect("index_pricelist_20261211.html")
        self.assertEqual(opener.urls, [LIST_URL])
        self.assertEqual(result.failures, {})
        self.assertEqual(c.updated, "2026-12-11")
        self.assertEqual(summarize(result.raw), {
            "category": {TARGET_BOX: 43, SPECIAL_SET: 8, OTHER: 7},
            "target_box_by_price_count": {"2価格": 18, "1価格": 25}})
        self.assertEqual(c.skipped_sections, {"ワンピースカード": 25, "シングルカード": 10})
        self.assertEqual(result.counts, {"シュリンクあり": 43, "シュリンクなし": 18})
        self.assertEqual(len(result.records), 61)
        self.assertTrue(all(r.status == FetchStatus.SUCCESS for r in result.records))
        # one raw row per price row, plus the 15 rows of 「その他」
        self.assertEqual(len(result.raw), 61 + 15)

    def test_fixture_20261210_still_parses(self):
        c, result, _ = self.collect("index_pricelist_20261210.html")
        self.assertEqual(result.failures, {})
        self.assertEqual(c.updated, "2026-12-10")
        self.assertEqual(summarize(result.raw)["category"][TARGET_BOX], 43)

    def test_left_is_first_right_is_second_single_is_first_only(self):
        _, result, _ = self.collect("index_pricelist_20261211.html")
        rows = {(r.raw_name, r.price_group): r for r in result.records}
        left = rows[("ハドウシーカー [M7]", PriceGroup.FIRST)]
        right = rows[("ハドウシーカー [M7]", PriceGroup.SECOND)]
        self.assertEqual((left.price, left.raw_condition, left.condition),
                         (6800, "2価格掲載の左", Condition.SEALED))
        self.assertEqual((right.price, right.raw_condition, right.condition),
                         (6100, "2価格掲載の右", Condition.UNSEALED))
        single = [r for r in result.records if r.raw_name == "変幻の仮面 [SV6]"]
        self.assertEqual([(r.price_group, r.price, r.raw_condition) for r in single],
                         [(PriceGroup.FIRST, 10300, "1価格掲載")])
        raw = [r for r in result.raw if r.raw_name == "ハドウシーカー [M7]"]
        self.assertEqual([r.raw_price for r in raw], ["6,800円 / 6,100円"] * 2)
        self.assertIn("左の価格「6,800円」", raw[0].note)
        self.assertIn("右の価格「6,100円」", raw[1].note)
        self.assertIn("店舗の明示ではない", raw[0].note)
        self.assertIn("店舗注記: 美品", raw[0].note)

    def test_dx_rows_are_separate_listings(self):
        _, result, _ = self.collect("index_pricelist_20261211.html")
        prices = {(r.product_name, r.price_group): r.price for r in result.records}
        self.assertEqual(prices[("ブラックボルト (通常)", PriceGroup.FIRST)], 19500)
        self.assertEqual(prices[("ブラックボルト (dx)", PriceGroup.FIRST)], 20000)
        self.assertNotEqual(*{n for n, _ in prices if n.startswith("ブラックボルト")})


class ParsingTests(unittest.TestCase):
    def test_split_prices(self):
        self.assertEqual(split_prices("6,800円 / 6,100円"), ["6,800円", "6,100円"])
        self.assertEqual(split_prices("10,300円"), ["10,300円"])
        self.assertEqual(split_prices("１０,３００円"), ["10,300円"])
        self.assertIsNone(split_prices("お問い合わせ"))
        self.assertIsNone(split_prices("6,800円 / 6,100円 / 5,000円"))

    def test_classify_other(self):
        self.assertEqual(classify_other("メガブレイブ セット"), SPECIAL_SET)
        self.assertEqual(classify_other("スタートデッキ"), SPECIAL_SET)
        self.assertEqual(classify_other("遊戯王 ORIGINAL ARTWORK COLLECTION"), OTHER)
        self.assertEqual(classify_other("肉ルフィ 29th プロモパック"), OTHER)
        self.assertEqual(classify_other("ヒロシマ"), OTHER)

    def test_empty_filler_cells_are_skipped(self):
        data = parse_price_list(page([("ポケモンカード", [cell("A", "1,000円", "[X1]")])]))
        self.assertEqual(len(data["cells"]), 1)


class CollectorTests(unittest.TestCase):
    def test_unreadable_over_limit_suspended_and_blank_prices(self):
        c, _ = collector(page([("ポケモンカード", [
            cell("A", "お問い合わせ", "[X1]"), cell("B", "12,000,000円 / 9,000円", "[X2]"),
            cell("C", "買取停止", "[X3]"), cell("D", "-", "[X4]"), cell("E", "1,000円", "[X5]")])]))
        result = c.collect_with_report()
        self.assertEqual(result.failures, {})
        got = {(r.raw_name[0], r.price_group.value): (r.status, r.price) for r in result.records}
        self.assertEqual(got, {
            ("A", "first"): (FetchStatus.UNAVAILABLE, None), ("A", "second"): (FetchStatus.UNAVAILABLE, None),
            ("B", "first"): (FetchStatus.OVER_LIMIT, None), ("B", "second"): (FetchStatus.SUCCESS, 9000),
            ("C", "first"): (FetchStatus.SUSPENDED, None), ("C", "second"): (FetchStatus.SUSPENDED, None),
            ("D", "first"): (FetchStatus.UNAVAILABLE, None), ("D", "second"): (FetchStatus.UNAVAILABLE, None),
            ("E", "first"): (FetchStatus.SUCCESS, 1000)})
        notes = {r.raw_name: r.note for r in result.raw}
        self.assertIn("買取停止", notes["C [X3]"])

    def test_text_that_is_not_a_price_keeps_the_last_prices(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "6,800円 // 6,100円", "[X1]")])]))
        result = c.collect_with_report()
        self.assertEqual({r.status for r in result.records}, {FetchStatus.ERROR})
        self.assertEqual({r.price_group for r in result.records},
                         {PriceGroup.FIRST, PriceGroup.SECOND})
        self.assertIn("前回の価格を保持", result.raw[0].note)

    def test_condition_note_missing_is_not_invented(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円")])], note="価格は変動します"))
        result = c.collect_with_report()
        self.assertNotIn("店舗注記", result.raw[0].note)
        self.assertEqual(result.records[0].raw_condition, "1価格掲載")

    def test_missing_section_fails(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円")])], wrapper=False))
        result = c.collect_with_report()
        self.assertEqual(result.raw, [])
        self.assertIn("found 0 times", result.failures["シュリンクあり"])

    def test_missing_date_fails(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円")])], date="更新"))
        self.assertIn("update date", c.collect_with_report().failures["シュリンクあり"])

    def test_missing_pokemon_section_fails(self):
        c, _ = collector(page([("ワンピースカード", [cell("A", "1,000円")])]))
        self.assertIn("not found", c.collect_with_report().failures["シュリンクあり"])

    def test_empty_pokemon_section_fails(self):
        c, _ = collector(page([("ポケモンカード", [])]))
        self.assertIn("no listings", c.collect_with_report().failures["シュリンクあり"])

    def test_duplicate_listing_drops_all_raw(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円", "[X1]"),
                                                 cell("A", "900円", "[X1]")])]))
        result = c.collect_with_report()
        self.assertEqual((result.raw, result.records), ([], []))
        self.assertIn("duplicate", result.failures["シュリンクあり"])

    def test_cell_without_price_fails(self):
        broken = ('<td class="item-cell"><span class="item-name-display">'
                  '<span class="name-main">A</span></span></td>')
        c, _ = collector(page([("ポケモンカード", [broken])]))
        self.assertIn("without name or price", c.collect_with_report().failures["シュリンクあり"])

    def test_http_error_is_a_failure(self):
        c, _ = collector(HTTPError(LIST_URL, 404, "Not Found", {}, None))
        result = c.collect_with_report()
        self.assertEqual(result.raw, [])
        self.assertIn("HTTP 404", result.failures["シュリンクあり"])
        with self.assertRaises(CollectionError):
            c.collect()


if __name__ == "__main__":
    unittest.main()
