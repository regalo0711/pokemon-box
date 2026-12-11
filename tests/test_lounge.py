import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from collectors.common import CollectionError, PoliteFetcher
from collectors.lounge import (GRADE, UNWRAPPED, LoungeCollector, list_url,
                               parse_list_page, split_name)
from pokemon_box.models import Condition, PriceGroup, FetchStatus


FIXTURES = Path(__file__).parent / "fixtures" / "lounge"
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


def product(public_id, name, price="10000", *, brand="POKEMON", fmt="BOX", grades=None):
    if grades is None:
        grades = [{"grade": GRADE, "buyPrice": price}]
    return {"productFormat": fmt, "productId": "1", "productName": name,
            "grades": grades, "modelNumber": "", "rarity": "", "seriesCode": "",
            "imageUrl": "https://example.invalid/x.jpg", "publicId": public_id,
            "brand": brand}


def page_html(total, products):
    rows = [["$", "h1", None, {"className": "text-2xl font-bold",
                               "children": "【未開封BOX】ポケモンカード/ポケカ買取一覧 (ボックス)"}],
            ["$", "div", None, {"children": ["全", total, "件"]}],
            ["$", "div", None, {"children": [["$", "$L39", p["publicId"], {"product": p}]
                                             for p in products]}]]
    text = "23:" + json.dumps(rows, ensure_ascii=False, separators=(",", ":")) + "\n"
    # Split the payload across two pushes like the real page.
    half = len(text) // 2
    scripts = "".join(
        f"<script>self.__next_f.push({json.dumps([1, part], ensure_ascii=False)})</script>"
        for part in (text[:half], text[half:]))
    return f"<html><body><script>self.__next_f.push([0])</script>{scripts}</body></html>"


def pid(n):
    return f"ID{n:010d}"


class FakeOpener:
    def __init__(self, pages):
        self.pages = pages  # page number -> html or Exception
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        query = parse_qs(urlparse(url).query)
        assert query["grade"] == [GRADE], url
        value = self.pages[int(query["page"][0])]
        if isinstance(value, Exception):
            raise value
        return value.encode("utf-8")


def collector(pages):
    opener = FakeOpener(pages)
    fetcher = PoliteFetcher(opener=opener, sleep=lambda s: None)
    return LoungeCollector(fetcher, now=lambda: NOW), opener


class ParseRealFixtureTests(unittest.TestCase):
    def test_page1_fixture(self):
        total, products = parse_list_page(
            (FIXTURES / "box_unopened_page1.html").read_text(encoding="utf-8"))
        self.assertEqual(total, 329)
        self.assertEqual(len(products), 100)
        first = products[0]
        self.assertEqual(first["productName"], "バイオレットex")
        self.assertEqual(first["grades"], [{"grade": "未開封", "buyPrice": "8600"}])
        names = [p["productName"] for p in products]
        self.assertIn("バイオレットex ※シュリンクなし", names)
        self.assertIn("ムニキスゼロ※シュリンクなし", names)

    def test_last_page_fixture_has_packs_and_dx(self):
        total, products = parse_list_page(
            (FIXTURES / "box_unopened_page4.html").read_text(encoding="utf-8"))
        self.assertEqual((total, len(products)), (329, 29))
        self.assertTrue(all("未開封パック" in p["productName"] for p in products))

    def test_empty_grade_page_is_not_a_list(self):
        html = (FIXTURES / "box_grade_shrinkless_empty.html").read_text(encoding="utf-8")
        with self.assertRaises(CollectionError):
            parse_list_page(html)

    def test_full_run_on_real_page_shape(self):
        html = (FIXTURES / "box_unopened_page1.html").read_text(encoding="utf-8")
        _, products = parse_list_page(html)
        c, _ = collector({1: page_html(100, products)})
        result = c.collect_with_report()
        self.assertEqual(result.failures, {})
        by_key = {(r.product_name, r.raw_condition): r for r in result.records}
        plain = by_key[("バイオレットex", GRADE)]
        bare = by_key[("バイオレットex", UNWRAPPED)]
        self.assertEqual((plain.price, bare.price), (8600, 8000))
        self.assertEqual(bare.condition, Condition.UNSEALED)
        self.assertNotEqual(plain.condition, Condition.SEALED)
        # Approved Lounge rule: plain 未開封 BOX → first group; the raw label
        # is kept as 「未開封」 and is never relabelled シュリンクあり.
        self.assertEqual(plain.price_group, PriceGroup.FIRST)
        self.assertEqual(plain.raw_condition, "未開封")
        self.assertEqual(bare.price_group, PriceGroup.SECOND)
        self.assertEqual(bare.raw_name, "バイオレットex ※シュリンクなし")
        self.assertEqual(by_key[("ムニキスゼロ", UNWRAPPED)].price, 6100)
        self.assertEqual(result.counts, {GRADE: 66, UNWRAPPED: 34})
        self.assertTrue(plain.source_url.startswith("https://kaitori.toreca-lounge.com/product/"))


class ConditionTests(unittest.TestCase):
    def test_only_explicit_suffix_maps_to_unwrapped(self):
        self.assertEqual(split_name("スカーレットex ※シュリンクなし"), ("スカーレットex", UNWRAPPED))
        self.assertEqual(split_name("アビスアイ※シュリンク無し"), ("アビスアイ", UNWRAPPED))
        self.assertEqual(split_name("スカーレットex"), ("スカーレットex", GRADE))
        # A shrink mention that is not the explicit suffix is not guessed.
        self.assertEqual(split_name("シュリンク付き 謎BOX"), ("シュリンク付き 謎box", GRADE))


class CollectorTests(unittest.TestCase):
    def test_pagination_and_exclusions(self):
        page1 = [product(pid(i), f"商品{i}", str(1000 + i)) for i in range(100)]
        page2 = [product(pid(100), "ブラックボルト"),
                 product(pid(101), "【拡張パックデラックス】 ブラックボルト", "22100"),
                 product(pid(102), "ブラックボルト（未開封パック）"),
                 product(pid(103), "ブラックボルト 1カートン"),
                 product(pid(104), "遊戯王BOX", brand="YUGIOH"),
                 product(pid(105), "ブラックボルト ※シュリンクなし", "16300")]
        c, opener = collector({1: page_html(106, page1), 2: page_html(106, page2)})
        result = c.collect_with_report()
        self.assertEqual(result.failures, {})
        self.assertEqual(opener.urls, [list_url(1), list_url(2)])
        self.assertEqual(result.counts, {GRADE: 102, UNWRAPPED: 1})
        self.assertEqual(c.excluded, {"パック": 1, "カートン": 1, "その他": 1})
        # Every listing is kept in the raw data, excluded ones with a reason.
        self.assertEqual(len(result.raw), 106)
        by_name = {r.raw_name: r for r in result.raw}
        self.assertEqual(by_name["ブラックボルト（未開封パック）"].category, "パック")
        self.assertEqual(by_name["ブラックボルト 1カートン"].category, "カートン")
        self.assertEqual(by_name["遊戯王BOX"].category, "その他")
        self.assertEqual(by_name["【拡張パックデラックス】 ブラックボルト"].raw_price, "22100")
        self.assertEqual(by_name["ブラックボルト ※シュリンクなし"].price_group, "second")
        names = {(r.product_name, r.raw_condition) for r in result.records}
        self.assertIn(("ブラックボルト", GRADE), names)
        self.assertIn(("【拡張パックデラックス】 ブラックボルト", GRADE), names)
        self.assertIn(("ブラックボルト", UNWRAPPED), names)
        self.assertFalse(any("パック）" in r.raw_name or "カートン" in r.raw_name
                             for r in result.records))

    def test_price_statuses_never_zero(self):
        items = [product(pid(1), "A", "12,000"),
                 product(pid(2), "B", "0"),
                 product(pid(3), "C", ""),
                 product(pid(4), "D", "買取停止"),
                 product(pid(5), "E", "abc"),
                 product(pid(6), "F", grades=[]),
                 product(pid(7), "G", "-5"),
                 product(pid(8), "H", "13000000"),
                 product(pid(9), "I", grades=[{"grade": "PSA10", "buyPrice": "100"}])]
        c, _ = collector({1: page_html(len(items), items)})
        result = c.collect_with_report()
        got = {r.product_name: (r.status, r.price) for r in result.records}
        self.assertEqual(got, {
            "a": (FetchStatus.SUCCESS, 12000),
            "b": (FetchStatus.UNAVAILABLE, None),
            "c": (FetchStatus.UNAVAILABLE, None),
            "d": (FetchStatus.SUSPENDED, None),
            "e": (FetchStatus.ERROR, None),
            "f": (FetchStatus.UNAVAILABLE, None),
            "g": (FetchStatus.ERROR, None),
            "h": (FetchStatus.OVER_LIMIT, None),  # safety cap, not a failure
            "i": (FetchStatus.ERROR, None),
        })
        self.assertFalse(any(r.price == 0 for r in result.records))

    def test_duplicate_name_clears_scope(self):
        items = [product(pid(1), "A ※シュリンクなし"), product(pid(2), "A※シュリンクなし")]
        c, _ = collector({1: page_html(2, items)})
        result = c.collect_with_report()
        self.assertEqual(result.records, [])
        self.assertEqual(set(result.failures), {GRADE, UNWRAPPED})
        self.assertIn("duplicate", result.failures[UNWRAPPED])

    def test_duplicate_id_across_pages_clears_scope(self):
        page1 = [product(pid(i), f"商品{i}") for i in range(100)]
        c, _ = collector({1: page_html(101, page1),
                          2: page_html(101, [product(pid(5), "別商品")])})
        result = c.collect_with_report()
        self.assertEqual(result.records, [])
        self.assertIn("duplicate product id", result.failures[GRADE])

    def test_reference_name_is_integrity_error(self):
        c, _ = collector({1: page_html(1, [product(pid(1), "$4f")])})
        result = c.collect_with_report()
        self.assertEqual(result.records, [])
        self.assertTrue(result.failures)

    def test_fetch_failure_keeps_validated_records(self):
        page1 = [product(pid(i), f"商品{i}") for i in range(100)]
        error = HTTPError("u", 404, "nf", {}, None)
        c, _ = collector({1: page_html(150, page1), 2: error})
        result = c.collect_with_report()
        self.assertEqual(len(result.records), 100)
        self.assertIn("HTTP 404", result.failures[GRADE])
        with self.assertRaises(CollectionError):
            c.collect()

    def test_short_page_and_total_change_fail(self):
        page1 = [product(pid(i), f"商品{i}") for i in range(99)]
        c, _ = collector({1: page_html(150, page1)})
        self.assertIn("expected 100", c.collect_with_report().failures[GRADE])
        full = [product(pid(i), f"商品{i}") for i in range(100)]
        c, _ = collector({1: page_html(150, full),
                          2: page_html(151, [product(pid(200), "X")])})
        self.assertIn("total count changed", c.collect_with_report().failures[GRADE])

    def test_missing_heading_or_empty_list_fails(self):
        c, _ = collector({1: "<html>no data</html>"})
        self.assertTrue(c.collect_with_report().failures)
        c, _ = collector({1: page_html(0, [])})
        self.assertIn("empty", c.collect_with_report().failures[GRADE])


if __name__ == "__main__":
    unittest.main()
