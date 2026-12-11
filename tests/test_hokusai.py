import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from collectors.common import (OTHER, SPECIAL_SET, TARGET_BOX, CollectionError,
                               PoliteFetcher)
from collectors.hokusai import (LIST_URL, RAW_CONDITION, HokusaiCollector,
                                classify_other, parse_price_list, split_prices, summarize)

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

    def test_fixture_20261211_counts_and_no_records(self):
        c, result, opener = self.collect("index_pricelist_20261211.html")
        self.assertEqual(opener.urls, [LIST_URL])
        self.assertEqual(result.failures, {})
        self.assertEqual(result.records, [])
        self.assertEqual(c.updated, "2026-12-11")
        self.assertEqual(summarize(result.raw), {
            "category": {TARGET_BOX: 43, SPECIAL_SET: 8, OTHER: 7},
            "target_box_by_price_count": {"2価格": 18, "1価格": 25}})
        self.assertEqual(c.skipped_sections, {"ワンピースカード": 25, "シングルカード": 10})

    def test_fixture_20261210_still_parses(self):
        c, result, _ = self.collect("index_pricelist_20261210.html")
        self.assertEqual(result.failures, {})
        self.assertEqual(c.updated, "2026-12-10")
        self.assertEqual(sum(r.category == TARGET_BOX for r in result.raw), 43)

    def test_two_price_row_kept_raw_without_price_group(self):
        _, result, _ = self.collect("index_pricelist_20261211.html")
        first = result.raw[0]
        self.assertEqual(first.raw_name, "ハドウシーカー [M7]")
        self.assertEqual(first.raw_price, "6,800円 / 6,100円")
        self.assertEqual(first.raw_condition, RAW_CONDITION)
        self.assertEqual(first.category, TARGET_BOX)
        self.assertIn("左6,800円／右6,100円", first.note)
        self.assertIn("公表されていない", first.note)
        for item in result.raw:
            self.assertEqual((item.product_name, item.condition, item.price_group, item.status),
                             ("", "", "", ""))
            self.assertNotIn("シュリンクあり", item.raw_condition + item.condition)
            self.assertNotIn("シュリンクなし", item.raw_condition + item.condition)

    def test_dx_rows_are_separate_listings(self):
        _, result, _ = self.collect("index_pricelist_20261211.html")
        names = [r.raw_name for r in result.raw]
        self.assertIn("ブラックボルト (通常) [SV11B]", names)
        self.assertIn("ブラックボルト (DX) [SV11B]", names)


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
    def test_unreadable_and_over_limit_prices_are_noted(self):
        c, _ = collector(page([("ポケモンカード", [
            cell("A", "お問い合わせ", "[X1]"), cell("B", "12,000,000円 / 9,000円", "[X2]")])]))
        result = c.collect_with_report()
        self.assertEqual(result.failures, {})
        notes = {r.raw_name: r.note for r in result.raw}
        self.assertIn("読み取れない", notes["A [X1]"])
        self.assertIn("安全上限", notes["B [X2]"])
        self.assertEqual(summarize(result.raw)["target_box_by_price_count"],
                         {"読取不可": 1, "2価格": 1})

    def test_condition_blank_when_note_missing(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円")])], note="価格は変動します"))
        result = c.collect_with_report()
        self.assertEqual(result.raw[0].raw_condition, "")

    def test_missing_section_fails(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円")])], wrapper=False))
        result = c.collect_with_report()
        self.assertEqual(result.raw, [])
        self.assertIn("found 0 times", result.failures[RAW_CONDITION])

    def test_missing_date_fails(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円")])], date="更新"))
        self.assertIn("update date", c.collect_with_report().failures[RAW_CONDITION])

    def test_missing_pokemon_section_fails(self):
        c, _ = collector(page([("ワンピースカード", [cell("A", "1,000円")])]))
        self.assertIn("not found", c.collect_with_report().failures[RAW_CONDITION])

    def test_empty_pokemon_section_fails(self):
        c, _ = collector(page([("ポケモンカード", [])]))
        self.assertIn("no listings", c.collect_with_report().failures[RAW_CONDITION])

    def test_duplicate_listing_drops_all_raw(self):
        c, _ = collector(page([("ポケモンカード", [cell("A", "1,000円", "[X1]"),
                                                 cell("A", "900円", "[X1]")])]))
        result = c.collect_with_report()
        self.assertEqual(result.raw, [])
        self.assertIn("duplicate", result.failures[RAW_CONDITION])

    def test_cell_without_price_fails(self):
        broken = ('<td class="item-cell"><span class="item-name-display">'
                  '<span class="name-main">A</span></span></td>')
        c, _ = collector(page([("ポケモンカード", [broken])]))
        self.assertIn("without name or price", c.collect_with_report().failures[RAW_CONDITION])

    def test_http_error_is_a_failure(self):
        c, _ = collector(HTTPError(LIST_URL, 404, "Not Found", {}, None))
        result = c.collect_with_report()
        self.assertEqual(result.raw, [])
        self.assertIn("HTTP 404", result.failures[RAW_CONDITION])
        with self.assertRaises(CollectionError):
            c.collect()


if __name__ == "__main__":
    unittest.main()
