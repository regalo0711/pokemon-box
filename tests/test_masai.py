import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from collectors.common import CollectionError, PoliteFetcher
from collectors.masai import LIST_URL, MasaiCollector
from pokemon_box.models import Condition, FetchStatus, PriceGroup

FIXTURE = Path(__file__).parent / "fixtures" / "masai" / "products_pokemon-card_20261210.html"
NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


def product(slug, name, variants, badge=None, category="ポケモンカード"):
    return {"slug": slug, "name": name, "variants": variants,
            "badge": badge, "category": category}


def page(products, *, html_options=None, headline=None):
    """Build a page shaped like the live one: rendered cards + RSC payload."""
    cards, rows, refs = [], [], []
    for index, item in enumerate(products):
        variants = [{"id": f"v{index}-{n}", "label": label, "buybackPrice": price}
                    for n, (label, price) in enumerate(item["variants"])]
        first = item["variants"][0][1] if item["variants"] else None
        shown = (headline or {}).get(item["slug"], f"￥{first:,}" if type(first) is int else "")
        badge = (f'<span class="absolute left-3 top-3">{item["badge"]}</span>'
                 if item["badge"] else "")
        options = (html_options or {}).get(item["slug"])
        if options is None:
            options = [(v["id"], f'{v["label"]}<!-- --> <!-- -->￥{v["buybackPrice"]:,}'
                        if type(v["buybackPrice"]) is int else v["label"])
                       for v in variants] if len(variants) > 1 else []
        select = ('<select aria-label="状態を選択">' + "".join(
            f'<option value="{value}">{text}</option>' for value, text in options)
            + "</select>") if options else ""
        cards.append(
            f'<li class="flex flex-col"><a class="group" href="/products/{item["slug"]}">'
            f'{badge}<p class="mt-3 text-xs">{item["category"]}</p>'
            f'<h3 class="mt-1 text-sm">{item["name"]}</h3>'
            f'<p class="mt-2 text-[10px]">買取価格</p>'
            f'<p class="mt-1 text-xl font-black">{shown}</p></a>'
            f'<div class="mt-2">{select}<button>🛒</button></div></li>')
        row_id = format(0x100 + index, "x")
        refs.append(f"${row_id}")
        children = [["$", "$L16", None, {"href": f"/products/{item['slug']}", "children": [
            ["$", "h3", None, {"className": "mt-1", "children": item["name"]}]]}]]
        if variants:
            children.append(["$", "$L51", None, {"variants": variants}])
        rows.append(f"{row_id}:" + json.dumps(
            ["$", "li", item["slug"], {"className": "flex flex-col", "children": children}],
            ensure_ascii=False))
    payload = "\n".join(
        ['0:' + json.dumps({"t": ["$", "ul", None, {"children": refs}]}),
         '16:I[52144,["$15"],""]', *rows, ""])
    nav = '<ul><li class="nav"><a href="/">top</a></li></ul>'
    return (f"<html><body>{nav}<ul>{''.join(cards)}</ul>"
            f"<script>self.__next_f.push({json.dumps([1, payload])})</script>"
            "</body></html>")


class StaticFetcher:
    def __init__(self, text):
        self.text = text
        self.urls = []

    def get_text(self, url):
        self.urls.append(url)
        return self.text


def collect(text):
    return MasaiCollector(fetcher=StaticFetcher(text), now=lambda: NOW).collect_with_report()


SHRINK = [("シュリンク付き", 7000), ("シュリンク無し", 6000)]


class MasaiFixtureTests(unittest.TestCase):
    def setUp(self):
        self.fetcher = StaticFetcher(FIXTURE.read_text(encoding="utf-8"))
        self.result = MasaiCollector(fetcher=self.fetcher, now=lambda: NOW).collect_with_report()
        self.by_key = {(r.product_name, r.raw_condition): r for r in self.result.records}

    def test_live_snapshot_counts_and_single_request(self):
        self.assertEqual(self.fetcher.urls, [LIST_URL])
        self.assertEqual(self.result.failures, {})
        self.assertEqual(self.result.counts, {"シュリンクあり": 51, "シュリンクなし": 33})

    def test_explicit_shrink_labels_map_to_conditions(self):
        sealed = self.by_key[("ハドウシーカー", "シュリンクあり")]
        unsealed = self.by_key[("ハドウシーカー", "シュリンクなし")]
        self.assertEqual((sealed.price, sealed.condition, sealed.price_group),
                         (6600, Condition.SEALED, PriceGroup.FIRST))
        self.assertEqual((unsealed.price, unsealed.condition, unsealed.price_group),
                         (6100, Condition.UNSEALED, PriceGroup.SECOND))
        self.assertEqual(sealed.raw_name, "『ハドウシーカー』(M7)")
        self.assertEqual(sealed.source_url, LIST_URL)
        self.assertEqual(sealed.fetched_at, NOW)

    def test_single_variant_label_comes_from_payload(self):
        record = self.by_key[("vstarユニバース", "シュリンクあり")]
        self.assertEqual((record.price, record.status), (25400, FetchStatus.SUCCESS))
        self.assertNotIn(("vstarユニバース", "シュリンクなし"), self.by_key)

    def test_set_and_non_shrink_states_are_excluded(self):
        names = {r.product_name for r in self.result.records}
        self.assertFalse(any("メガシンフォニア&メガブレイブ" in n or "セット" in n for n in names))
        self.assertEqual({r.raw_condition for r in self.result.records},
                         {"シュリンクあり", "シュリンクなし"})
        self.assertTrue(all(r.status == FetchStatus.SUCCESS and r.price > 0
                            for r in self.result.records))


class MasaiParsingTests(unittest.TestCase):
    def test_unknown_labels_are_skipped(self):
        result = collect(page([product("a", "『アビスアイ』(M5)", [
            ("シュリンク付き", 7000), ("ペリペリ無し", 5500), ("統一パック", 5000),
            ("シュリンク無し", 6200)])]))
        self.assertEqual([(r.raw_condition, r.price) for r in result.records],
                         [("シュリンクあり", 7000), ("シュリンクなし", 6200)])

    def test_cartons_packs_sets_and_other_games_are_excluded(self):
        result = collect(page([
            product("a", "『アビスアイ』(M5)", SHRINK),
            product("b", "『アビスアイ カートン』(M5)", SHRINK),
            product("c", "『アビスアイ』(M5)カートン", SHRINK),
            product("d", "『アビスアイ』(M5)セット", SHRINK),
            product("e", "『アビスアイ 1パック』(M5)", SHRINK),
            product("f", "『神の支配』(OP-18)", SHRINK, category="ワンピースカード"),
        ]))
        self.assertEqual(result.failures, {})
        self.assertEqual({r.product_name for r in result.records}, {"アビスアイ"})

    def test_dx_and_regular_stay_distinct(self):
        result = collect(page([
            product("a", "『ブラックボルト』(SV11B)", SHRINK),
            product("b", "『ブラックボルト DX』(SV11B)", [("シュリンク付き", 9000),
                                                         ("シュリンク無し", 8000)]),
        ]))
        self.assertEqual(result.failures, {})
        self.assertEqual({(r.product_name, r.condition): r.price for r in result.records}, {
            ("ブラックボルト", Condition.SEALED): 7000,
            ("ブラックボルト", Condition.UNSEALED): 6000,
            ("ブラックボルト dx", Condition.SEALED): 9000,
            ("ブラックボルト dx", Condition.UNSEALED): 8000,
        })

    def test_suspended_badge(self):
        result = collect(page([product("a", "『アビスアイ』(M5)", SHRINK, badge="買取停止")]))
        self.assertEqual([(r.status, r.price) for r in result.records],
                         [(FetchStatus.SUSPENDED, None)] * 2)

    def test_missing_and_zero_prices_are_unavailable_never_zero(self):
        result = collect(page([
            product("a", "『アビスアイ』(M5)", [("シュリンク付き", None)]),
            product("b", "『ムニキスゼロ』(M3)", [("シュリンク付き", 0)]),
        ]))
        self.assertEqual([(r.status, r.price) for r in result.records],
                         [(FetchStatus.UNAVAILABLE, None)] * 2)

    def test_malformed_price_is_item_error_without_losing_others(self):
        result = collect(page([
            product("a", "『アビスアイ』(M5)", [("シュリンク付き", "7,000")]),
            product("b", "『ムニキスゼロ』(M3)", [("シュリンク付き", -5)]),
            product("c", "『インフェルノX』(M2)", [("シュリンク付き", 13500)]),
        ]))
        self.assertEqual([(r.product_name, r.status, r.price) for r in result.records], [
            ("アビスアイ", FetchStatus.ERROR, None),
            ("ムニキスゼロ", FetchStatus.ERROR, None),
            ("インフェルノx", FetchStatus.SUCCESS, 13500)])
        self.assertEqual(result.failures, {"シュリンクなし": "no products found for シュリンクなし"})

    def test_duplicate_identity_clears_only_affected_scope(self):
        result = collect(page([
            product("a", "『アビスアイ』(M5)", SHRINK),
            product("b", "『ムニキスゼロ』(M3)", SHRINK),
            product("c", "『アビスアイ』(M5)", [("シュリンク付き", 7100)]),
        ]))
        self.assertIn("duplicate", result.failures["シュリンクあり"])
        self.assertNotIn("シュリンクなし", result.failures)
        self.assertEqual(result.counts, {"シュリンクあり": 0, "シュリンクなし": 2})
        with self.assertRaisesRegex(CollectionError, "duplicate"):
            MasaiCollector(fetcher=StaticFetcher(page([
                product("a", "『アビスアイ』(M5)", SHRINK),
                product("c", "『アビスアイ』(M5)", SHRINK)])), now=lambda: NOW).collect()

    def test_rendered_and_payload_disagreement_clears_everything(self):
        html = page([product("a", "『アビスアイ』(M5)", SHRINK),
                     product("b", "『ムニキスゼロ』(M3)", SHRINK)],
                    html_options={"b": [("v1-0", "シュリンク付き ￥7,000"),
                                        ("v1-1", "シュリンク無し ￥5,000")]})
        result = collect(html)
        self.assertEqual(result.records, [])
        self.assertTrue(all("disagree" in m for m in result.failures.values()))
        result = collect(page([product("a", "『アビスアイ』(M5)", [("シュリンク付き", 7000)])],
                              headline={"a": "￥7,500"}))
        self.assertIn("headline", result.failures["シュリンクあり"])

    def test_headline_is_the_highest_condition_price(self):
        # 2026-12-21: サイバージャッジ listed シュリンク付き 8,000 before シュリンク無し 8,500 and
        # showed ￥8,500 as the headline; that page is consistent and must be read.
        lower_first = [("シュリンク付き", 8000), ("シュリンク無し", 8500)]
        result = collect(page([product("a", "『サイバージャッジ』(SV5M)", lower_first)],
                              headline={"a": "￥8,500"}))
        self.assertEqual(result.failures, {})
        self.assertEqual(sorted(r.price for r in result.records), [8000, 8500])
        # A headline equal to neither the highest price nor anything shown still fails closed.
        result = collect(page([product("a", "『サイバージャッジ』(SV5M)", lower_first)],
                              headline={"a": "￥8,000"}))
        self.assertIn("headline", result.failures["シュリンクあり"])

    def test_missing_payload_or_cards_fail_closed(self):
        for text in ("<html><ul></ul></html>",
                     page([product("a", "『アビスアイ』(M5)", SHRINK)]).split("<script>")[0]):
            result = collect(text)
            self.assertEqual(result.records, [])
            self.assertEqual(set(result.failures), {"シュリンクあり", "シュリンクなし"})


class MasaiFetchTests(unittest.TestCase):
    def test_permanent_http_error_reports_both_scopes(self):
        def opener(url):
            raise HTTPError(url, 403, "Forbidden", {}, None)
        sleeps = []
        collector = MasaiCollector(fetcher=PoliteFetcher(opener=opener, sleep=sleeps.append),
                                   now=lambda: NOW)
        result = collector.collect_with_report()
        self.assertEqual(result.records, [])
        self.assertTrue(all("HTTP 403" in m for m in result.failures.values()))
        self.assertEqual(sleeps, [])
        with self.assertRaises(CollectionError):
            collector.collect()

    def test_transient_error_retries_politely(self):
        calls = []

        def opener(url):
            calls.append(url)
            if len(calls) == 1:
                raise HTTPError(url, 503, "Unavailable", {}, None)
            return page([product("a", "『アビスアイ』(M5)", SHRINK)]).encode()
        sleeps = []
        result = MasaiCollector(fetcher=PoliteFetcher(opener=opener, sleep=sleeps.append),
                                now=lambda: NOW).collect_with_report()
        self.assertEqual(len(result.records), 2)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(s >= 1 for s in sleeps))

    def test_invalid_encoding_fails_closed(self):
        result = MasaiCollector(fetcher=PoliteFetcher(opener=lambda url: b"\xff\xfe"),
                                now=lambda: NOW).collect_with_report()
        self.assertEqual(result.records, [])
        self.assertEqual(len(result.failures), 2)


if __name__ == "__main__":
    unittest.main()
