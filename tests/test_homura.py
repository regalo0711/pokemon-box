import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

from collectors.homura import CollectionError, HomuraCollector, _record_dict
from pokemon_box.models import Condition, FetchStatus, PriceGroup


def item(category, ident, name, price):
    prefix = "【BOX】" if category == 128 else "【シュリンク無しBOX】"
    return {"id": ident, "name": prefix + name, "price": price,
            "product_sub_category": {"id": category,
                                     "product_category": {"id": 14}}}


def fixture(pages):
    def fetch(url):
        params = parse_qs(urlparse(url).query)
        category = int(params["product_sub_category_id"][0])
        page = int(params["page"][0])
        items = pages[category][page - 1]
        return {"meta": {"total_count": sum(map(len, pages[category])),
                         "total_pages": len(pages[category]),
                         "current_page": page}, "data": items}
    return fetch


class HomuraTests(unittest.TestCase):
    def setUp(self):
        self.pages = {
            128: [[item(128, 1, "新商品", 12345)],
                  [item(128, 2, "旧商品", 8000)]],
            129: [[item(129, 3, "新商品", 11000)]],
        }
        self.sleeps = []

    def collector(self, fetch=None):
        return HomuraCollector(fetch_json=fetch or fixture(self.pages),
                               sleep=self.sleeps.append,
                               now=lambda: datetime(2026, 12, 5, tzinfo=timezone.utc))

    def test_raw_prices_two_conditions_and_pagination(self):
        result = self.collector().collect_with_report()
        self.assertEqual(result.counts, {"シュリンクあり": 2, "シュリンクなし": 1})
        self.assertEqual([(r.product_name, r.condition, r.price_group, r.price)
                          for r in result.records], [
            ("新商品", Condition.SEALED, PriceGroup.FIRST, 12345),
            ("旧商品", Condition.SEALED, PriceGroup.FIRST, 8000),
            ("新商品", Condition.UNSEALED, PriceGroup.SECOND, 11000),
        ])
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(all(s >= 1 for s in self.sleeps))
        self.assertIn("page=2", result.records[1].source_url)
        self.assertEqual(result.records[0].raw_name, "【BOX】新商品")
        self.assertEqual(_record_dict(result.records[0])["fetched_at"],
                         "2026-12-05T00:00:00+00:00")

    def test_unlisted_price_is_none(self):
        self.pages[129][0][0]["price"] = None
        record = self.collector().collect()[-1]
        self.assertIsNone(record.price)
        self.assertEqual(record.status, FetchStatus.UNAVAILABLE)

    def test_zero_is_unavailable_not_zero_price(self):
        self.pages[129][0][0]["price"] = 0
        record = self.collector().collect()[-1]
        self.assertIsNone(record.price)
        self.assertEqual(record.status, FetchStatus.UNAVAILABLE)

    def test_duplicate_name_stops_incomplete_collection(self):
        self.pages[128][1][0] = item(128, 2, "新商品", 8000)
        with self.assertRaisesRegex(CollectionError, "duplicate"):
            self.collector().collect()

    def test_empty_category_stops_collection(self):
        self.pages[129] = [[]]
        with self.assertRaisesRegex(CollectionError, "empty"):
            self.collector().collect()

    def test_changed_pagination_stops_collection(self):
        base = fixture(self.pages)
        def changed(url):
            data = base(url)
            if "page=2" in url:
                data["meta"]["total_count"] += 1
            return data
        with self.assertRaisesRegex(CollectionError, "pagination changed"):
            self.collector(changed).collect()

    def test_wrong_category_and_unknown_name_stop_collection(self):
        self.pages[128][0][0]["product_sub_category"]["id"] = 129
        with self.assertRaisesRegex(CollectionError, "identity"):
            self.collector().collect()
        self.pages[128][0][0] = item(128, 1, "新商品", 12345)
        self.pages[128][0][0]["name"] = "新商品"
        with self.assertRaisesRegex(CollectionError, "unexpected product name"):
            self.collector().collect()

    def test_invalid_price_is_item_error_without_losing_other_prices(self):
        self.pages[128][0][0]["price"] = 123.5
        result = self.collector().collect_with_report()
        self.assertEqual(result.failures, {})
        self.assertEqual(result.records[0].status, FetchStatus.ERROR)
        self.assertIsNone(result.records[0].price)
        self.assertEqual(result.records[1].price, 8000)
        self.assertEqual(result.records[2].price, 11000)

    def test_transient_error_retries_with_bound(self):
        base = fixture(self.pages)
        calls = 0
        def flaky(url):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise URLError("temporary")
            return base(url)
        self.assertEqual(len(self.collector(flaky).collect()), 3)
        self.assertEqual(calls, 4)
        self.assertTrue(all(s >= 1 for s in self.sleeps))

    def test_permanent_error_and_retry_exhaustion(self):
        def forbidden(url):
            raise HTTPError(url, 403, "Forbidden", {}, None)
        with self.assertRaisesRegex(CollectionError, "HTTP 403"):
            self.collector(forbidden).collect()
        def unavailable(url):
            raise HTTPError(url, 503, "Unavailable", {}, None)
        with self.assertRaisesRegex(CollectionError, "after 3 attempts"):
            self.collector(unavailable).collect()

    def test_invalid_retry_settings(self):
        with self.assertRaises(ValueError):
            HomuraCollector(interval_seconds=0)
        with self.assertRaises(ValueError):
            HomuraCollector(max_attempts=4)


if __name__ == "__main__":
    unittest.main()
